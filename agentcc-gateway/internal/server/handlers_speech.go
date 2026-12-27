package server

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/gorilla/websocket"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/speech"
	"github.com/futureagi/agentcc-gateway/internal/realtime"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	speechDialTimeout = 10 * time.Second
	// A voice call can run past an hour; this only bounds a session nobody closes.
	speechMaxSession = 2 * time.Hour
	// SDKs keep idle synthesis connections pooled without reading them, so they answer no pings
	// meanwhile; LiveKit's Cartesia pool reuses one for up to five idle minutes.
	speechIdleTimeout = 10 * time.Minute
)

// speechOriginAllowed admits server-side SDKs only. A browser cannot set the headers these
// routes authenticate with, and refusing pages keeps a gateway key from being embedded in one.
func speechOriginAllowed(r *http.Request) bool { return r.Header.Get("Origin") == "" }

// platformSpeechMetadata is the key metadata entry, set only by the platform, that lets a key
// limited to its org's providers use the platform's speech credentials. The auth plugin copies a
// key's metadata entry "auth_platform_speech" here. The control plane reserves the auth_ prefix,
// so callers cannot set it, and sends "true" only for keys the platform marked.
const platformSpeechMetadata = "key_auth_platform_speech"

// platformSpeechKey reports whether rc's key carries the platform's speech marker.
func platformSpeechKey(rc *models.RequestContext) bool {
	return rc.Metadata[platformSpeechMetadata] == "true"
}

var speechUpgrader = websocket.Upgrader{
	ReadBufferSize:  32 << 10,
	WriteBufferSize: 32 << 10,
	CheckOrigin:     speechOriginAllowed,
}

var speechDialer = websocket.Dialer{
	Proxy:            http.ProxyFromEnvironment,
	HandshakeTimeout: speechDialTimeout,
	ReadBufferSize:   32 << 10,
	WriteBufferSize:  32 << 10,
}

// speechDialerFor returns a dialer that honors the session's SSRF-guarded DialContext
// and leaves Proxy nil so env proxies cannot bypass the connect-time check.
func speechDialerFor(session *speech.Session) *websocket.Dialer {
	if session.DialContext == nil {
		return &speechDialer
	}
	return &websocket.Dialer{
		NetDialContext:   session.DialContext,
		Proxy:            nil,
		HandshakeTimeout: speechDialTimeout,
		ReadBufferSize:   32 << 10,
		WriteBufferSize:  32 << 10,
	}
}

// SpeechRelay serves a speech vendor's own streaming API at /{vendor}{path}, for example
// GET /deepgram/v1/listen. The client authenticates with its gateway key wherever the vendor's
// SDK puts its key; the gateway connects upstream with the org's BYOK vendor key for customer
// keys (or the platform key for internal and platform-marked keys), relays frames unchanged,
// and records the session's usage when it ends.
func (h *Handlers) SpeechRelay(vendor, path string) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		h.relaySpeech(w, r, vendor, path)
	}
}

func (h *Handlers) relaySpeech(w http.ResponseWriter, r *http.Request, vendor, path string) {
	rc := models.AcquireRequestContext()
	defer rc.Release()

	rc.RequestID = models.GetRequestID(r.Context())
	rc.TraceID = w.Header().Get("x-agentcc-trace-id")
	rc.RequestHeaders = cloneRequestHeaders(r)
	// Usage is only known when the session ends, so post-plugins run then, not after the dial.
	rc.IsStream = true
	rc.Metadata["client_ip"] = middleware.ClientIP(r)
	rc.Metadata["x-guardrail-policy"] = r.Header.Get("X-Guardrail-Policy")
	if key := middleware.SpeechRequestAPIKey(r); key != "" {
		rc.Metadata["authorization"] = "Bearer " + key
	}

	if !speechOriginAllowed(r) {
		models.WriteError(w, models.ErrForbidden("speech relay is for server-side clients; browser origins are refused"))
		return
	}
	if !websocket.IsWebSocketUpgrade(r) {
		models.WriteError(w, models.ErrBadRequest("websocket_required",
			fmt.Sprintf("/%s%s is the vendor's WebSocket API; connect with a WebSocket client", vendor, path)))
		return
	}
	kind, _ := speech.EndpointKind(vendor, path)
	rc.Model = speech.RequestModel(vendor, path, r.URL.Query())
	rc.EndpointType = "speech_relay"
	if kind == speech.Transcription {
		rc.EndpointType = "transcription_relay"
	}

	h.peekKeyOrgID(rc)
	orgID, orgCfg := h.resolveOrgConfig(rc)
	if orgID != "" {
		rc.Metadata["org_id"] = orgID
	}
	h.applyOrgRateLimitOverrides(orgCfg, rc)
	// per_model_rpm counts a session by the model its URL names. A session that names none
	// (the vendor's default model, or Cartesia synthesis, whose requests name it) has no model
	// to be counted under, so per_model_rpm does not count it.
	if rc.Model == "" {
		delete(rc.Metadata, "org_rate_limit_per_model_rpm")
	}
	h.applyOrgBudgetOverrides(orgCfg, rc)
	h.applyOrgCostTrackingOverrides(orgCfg, rc)
	h.applyOrgIPACLOverrides(orgCfg, rc)
	h.applyOrgAlertingOverrides(orgCfg, rc)
	h.applyOrgPrivacyOverrides(orgCfg, rc)
	h.applyOrgAuditOverrides(orgCfg, rc)
	h.applyOrgModelDatabaseOverrides(orgCfg, rc)
	if refusal := h.stoppedRunRefusal(r.Context(), r, rc, nil, orgCfg); refusal != nil {
		models.WriteErrorFromError(w, h.routeRefusal(r.Context(), rc, refusal))
		return
	}

	var session *speech.Session
	var upstream *websocket.Conn
	var speechPolicy *guardrails.RealtimePolicy
	// Bound the plugin pipeline (and any shared Redis budget hold) by
	// speechMaxSession rather than the HTTP request timeout middleware or
	// the 10-second vendor dial timeout; apply speechDialTimeout only to the
	// upstream WebSocket dial itself. The session starts after the dial, so its
	// checks get that much longer than it.
	sessionCtx, sessionCancel := context.WithTimeout(context.WithoutCancel(r.Context()), speechDialTimeout+speechMaxSession)
	defer sessionCancel()
	err := h.engine.Process(sessionCtx, rc, func(ctx context.Context, rc *models.RequestContext) error {
		relayer, providerID, isOrgProvider, err := h.resolveSpeechRelayProvider(ctx, rc, orgID, orgCfg, vendor)
		if err != nil {
			return err
		}
		rc.Provider = providerID
		if isOrgProvider {
			rc.Metadata["org_provider"] = "true"
		}
		openedSession, err := relayer.Open(path, r.URL.Query(), r.Header)
		if err != nil {
			return err
		}
		if rc.Model == "" {
			rc.Model = openedSession.Model()
		}
		// A session whose requests name the model is checked request by request (AdmitModel).
		if rc.Model != "" || !openedSession.ModelPerMessage() {
			if err := h.speechModelAllowed(rc, vendor, rc.Model); err != nil {
				return err
			}
		}
		plugin, ok := h.engine.Plugin("guardrails").(*guardrails.GuardrailPlugin)
		if !ok {
			// Bind configured speech checks when the pipeline plugin is
			// unavailable. Resolve implementations before opening the upstream
			// session. The stand-in receives no config changes, so the
			// session follows the tenant store for revision changes.
			plugin = guardrails.NewStandInPlugin(h.guardrailEngine, h.policyStore, h.tenantStore)
		}
		// Key-policy checks bind only where the relay reads text: synthesis input
		// before the vendor, transcripts after it. The turns protocol has no
		// transcript parser yet, so it reads neither.
		readable := guardrails.RealtimeText{
			guardrails.StagePre:  openedSession.Kind == speech.Synthesis,
			guardrails.StagePost: openedSession.Kind == speech.Transcription && path != "/stt/turns/websocket",
		}
		var policyErr *models.APIError
		speechPolicy, policyErr = plugin.BindRealtime(rc, readable)
		if policyErr != nil {
			return policyErr
		}
		// Audio cannot be inspected as text before transcription or after synthesis.
		// Validate the supported direction before opening the vendor connection.
		if (openedSession.Kind == speech.Transcription && speechPolicy.Blocking(guardrails.StagePre)) ||
			(openedSession.Kind == speech.Synthesis && speechPolicy.Blocking(guardrails.StagePost)) ||
			(path == "/stt/turns/websocket" && speechPolicy.Blocking(guardrails.StagePost)) {
			return &models.APIError{Status: http.StatusForbidden, Type: models.ErrTypeGuardrail,
				Code: "realtime_guardrail_unsupported", Message: "configured blocking guardrails cannot inspect this speech protocol; use a supported text direction"}
		}
		dialCtx, dialCancel := context.WithTimeout(r.Context(), speechDialTimeout)
		defer dialCancel()
		conn, resp, err := speechDialerFor(openedSession).DialContext(dialCtx, openedSession.URL, openedSession.Header)
		if err != nil {
			return speechDialErrorFor(rc, resp, err, isOrgProvider)
		}
		recordServedBy(rc, relayer)
		session = openedSession
		upstream = conn
		return nil
	})
	if err != nil {
		models.WriteErrorFromError(w, err)
		return
	}
	if session == nil || upstream == nil {
		models.WriteError(w, models.ErrInternal("speech relay session was not established"))
		return
	}

	client, err := speechUpgrader.Upgrade(w, r, http.Header{"X-Agentcc-Request-Id": {rc.RequestID}})
	if err != nil {
		upstream.Close()
		rc.AddError(models.ErrBadRequest("websocket_upgrade_failed", err.Error()))
		h.engine.RunPostPlugins(context.WithoutCancel(r.Context()), rc)
		return
	}

	// Cartesia synthesis names its model in each request, so it is checked as it arrives.
	session.AdmitModel = func(model string) error {
		err := h.speechModelAllowed(rc, vendor, model)
		if err == nil {
			if admitErr := h.engine.AdmitModel(sessionCtx, rc, model); admitErr != nil {
				err = admitErr
			}
		}
		if err != nil {
			rc.AddError(err)
		}
		return err
	}
	relaySession := realtime.NewSession("speech-"+rc.RequestID, rc.RequestID, orgID, rc.Model, rc.Provider, client, upstream)
	expire := time.AfterFunc(speechMaxSession, func() { relaySession.Close("max_duration") })
	if stop := models.ServerStop(r.Context()); stop != nil {
		defer context.AfterFunc(stop, func() {
			relaySession.Close("server_shutdown")
			sessionCancel()
		})()
	}
	relayConfig := realtime.RelayConfig{
		PingInterval:   30 * time.Second,
		PongTimeout:    10 * time.Second,
		IdleTimeout:    speechIdleTimeout,
		MaxMessageSize: 16 << 20,
		OnClientMessage: func(messageType int, data []byte) error {
			return session.ClientMessage(messageType == websocket.BinaryMessage, data)
		},
	}
	inspector := realtime.NewSpeechGuardrails(sessionCtx, speechPolicy, vendor)
	if session.Kind == speech.Synthesis && speechPolicy.Has(guardrails.StagePre) {
		relayConfig.FilterClient = inspector.Client
	}
	if session.Kind == speech.Transcription && speechPolicy.Has(guardrails.StagePost) {
		relayConfig.FilterProvider = inspector.Provider
	}
	// The session is bound to one revision of the org's guardrail config. Once
	// a newer published revision changes what the session binds from
	// (RealtimePolicy.Current), both directions refuse their next frame,
	// including on a session that bound no checks, and the client reconnects
	// to bind the new revision.
	relayConfig.FilterClient = refuseAfterPolicyChange(speechPolicy, relayConfig.FilterClient)
	relayConfig.FilterProvider = refuseAfterPolicyChange(speechPolicy, relayConfig.FilterProvider)
	realtime.NewRelay(relaySession, relayConfig, slog.Default()).Start()
	expire.Stop()
	relaySession.Close("relay_done")

	if model := session.Model(); model != "" {
		rc.Model = model
	}
	rc.ResolvedModel = rc.Model
	if session.Kind == speech.Transcription {
		rc.SetMetadata("audio_seconds", formatAudioSeconds(session.AudioSeconds()))
	} else {
		rc.SetMetadata("input_characters", strconv.Itoa(session.Characters()))
	}
	if voice := session.Voice(); voice != "" {
		rc.SetMetadata("voice", voice)
	}
	rc.SetMetadata("close_reason", relaySession.Reason())
	h.engine.RunPostPlugins(context.WithoutCancel(r.Context()), rc)
}

// resolveSpeechRelayProvider selects the upstream speech relay provider for a request.
// Internal keys always use the platform's configured provider. Keys marked with
// auth_platform_speech=true prefer the platform's configured provider and fall through
// to org BYOK only when the platform has no provider for vendor. Normal org-scoped keys
// use an enabled org BYOK provider (failing closed if disallowed or unusable, never
// falling back to platform credentials).
func (h *Handlers) resolveSpeechRelayProvider(
	ctx context.Context,
	rc *models.RequestContext,
	orgID string,
	orgCfg *tenant.OrgConfig,
	vendor string,
) (providers.SpeechRelayProvider, string, bool, error) {
	orgOnly := h.orgProvidersOnly(ctx, rc)
	if !orgOnly || platformSpeechKey(rc) {
		if relayer, providerID, ok := h.platformSpeechProvider(vendor); ok {
			rc.Provider = providerID
			if err := h.admitSpeechProvider(ctx, rc, orgCfg, providerID); err != nil {
				return nil, "", false, err
			}
			return relayer, providerID, false, nil
		}
		if !orgOnly {
			return nil, "", false, models.ErrNotFound("provider_not_configured",
				fmt.Sprintf("no %s provider is configured", vendor))
		}
	}

	// The org's own providers are the only ones left to try. While its config
	// is one that could not be built it has none, and the refusal says so.
	if err := h.unbuiltOrgError(rc, orgCfg); err != nil {
		return nil, "", false, err
	}
	if orgID != "" && orgCfg != nil && h.orgProviderCache != nil {
		candidates := h.orgSpeechProviderCandidates(orgCfg, vendor)
		if len(candidates) > 0 {
			selectedID, err := h.selectAllowedOrgSpeechProvider(ctx, rc, orgCfg, candidates)
			if err != nil {
				rc.Provider = candidates[0]
				return nil, "", false, err
			}
			providerCfg := orgCfg.Providers[selectedID]
			orgProvider, err := h.orgProviderCache.GetOrCreateWithTenantConfig(orgID, selectedID, providerCfg.APIKey, providerCfg)
			if err != nil {
				rc.Provider = selectedID
				slog.Warn("failed to create org speech relay provider",
					"org_id", orgID,
					"provider", selectedID,
					"vendor", vendor,
					"request_id", rc.RequestID,
					"error", rc.LoggedError(err),
				)
				subject := fmt.Sprintf("%s speech relay", vendor)
				if rc.Model != "" {
					subject = fmt.Sprintf("model %q", rc.Model)
				}
				return nil, "", false, orgProviderErrorForSubject(subject, selectedID, err)
			}
			relayer, isSpeech := orgProvider.(providers.SpeechRelayProvider)
			if !isSpeech || relayer.Vendor() != vendor {
				rc.Provider = selectedID
				return nil, "", false, models.ErrUpstreamProvider(http.StatusBadGateway,
					fmt.Sprintf("organization provider %q does not support %s streaming relay", selectedID, vendor))
			}
			return relayer, selectedID, true, nil
		}
	}

	if !platformSpeechKey(rc) {
		if _, providerID, ok := h.platformSpeechProvider(vendor); ok {
			rc.Provider = providerID
			return nil, "", false, models.ErrForbidden(fmt.Sprintf(
				"%s is relayed with the platform's credentials, which this API key cannot use", vendor))
		}
	}
	return nil, "", false, models.ErrNotFound("provider_not_configured",
		fmt.Sprintf("no %s provider is configured", vendor))
}

func (h *Handlers) platformSpeechProvider(vendor string) (providers.SpeechRelayProvider, string, bool) {
	provider, found := h.registry.GetProvider(vendor)
	relayer, isSpeech := provider.(providers.SpeechRelayProvider)
	if !found || !isSpeech || relayer.Vendor() != vendor {
		return nil, "", false
	}
	return relayer, provider.ID(), true
}

// admitSpeechProvider holds a session to the key's rules on providerID, then to
// the org's.
func (h *Handlers) admitSpeechProvider(ctx context.Context, rc *models.RequestContext, orgCfg *tenant.OrgConfig, providerID string) error {
	if allowed, ok := rc.Metadata["auth_allowed_providers"]; ok && !authpkg.MatchesPatternCSV(allowed, providerID) {
		return models.ErrForbidden("API key does not have access to provider: " + providerID)
	}
	if err := h.engine.AdmitProvider(ctx, rc, providerID); err != nil {
		return err
	}
	// The org's own provider is not built yet. The rules read the instance only
	// to tell an aggregator, which no speech vendor is.
	if apiErr := h.orgPolicyRefusal(rc, orgCfg, providerID, rc.Model, nil); apiErr != nil {
		return apiErr
	}
	return nil
}

func (h *Handlers) orgSpeechProviderCandidates(orgCfg *tenant.OrgConfig, vendor string) []string {
	servable, _ := orgProviderIDs(orgCfg)
	var exact []string
	var custom []string
	for _, providerID := range servable {
		providerCfg := orgCfg.Providers[providerID]
		if h.orgProviderCache.ConfiguredAPIFormat(providerID, providerCfg) != vendor {
			continue
		}
		if providerID == vendor {
			exact = append(exact, providerID)
		} else {
			custom = append(custom, providerID)
		}
	}
	return append(exact, custom...)
}

func (h *Handlers) unbuiltOrgError(rc *models.RequestContext, orgCfg *tenant.OrgConfig) error {
	if !orgCfg.Unbuilt() {
		if h.tenantStore == nil {
			return nil
		}
		if _, current := h.tenantStore.ResolveOrgConfig(rc.Metadata); !current.Unbuilt() {
			return nil
		}
	}
	return models.ErrProvidersUnavailable("your organization's provider configuration is temporarily unavailable; retry shortly")
}

func orgProviderIDs(orgCfg *tenant.OrgConfig) (servable, unservable []string) {
	for providerID, pcfg := range orgCfg.Providers {
		switch {
		case pcfg == nil || !pcfg.Enabled:
		case pcfg.HasCredentials():
			servable = append(servable, providerID)
		default:
			unservable = append(unservable, providerID)
		}
	}
	slices.Sort(servable)
	slices.Sort(unservable)
	return servable, unservable
}

func (h *Handlers) selectAllowedOrgSpeechProvider(ctx context.Context, rc *models.RequestContext, orgCfg *tenant.OrgConfig, candidates []string) (string, error) {
	var firstRefusal error
	for _, candidateID := range candidates {
		err := h.admitSpeechProvider(ctx, rc, orgCfg, candidateID)
		if err == nil {
			return candidateID, nil
		}
		if firstRefusal == nil {
			firstRefusal = err
		}
	}
	return "", firstRefusal
}

func orgProviderErrorForSubject(subject, providerID string, err error) *models.APIError {
	var urlErr *providers.BaseURLError
	if errors.As(err, &urlErr) {
		status, errType, code := http.StatusForbidden, models.ErrTypePermission, "provider_base_url_blocked"
		if urlErr.Reason == providers.BaseURLInvalid || urlErr.Reason == providers.BaseURLUnresolvable {
			status, errType, code = http.StatusBadGateway, models.ErrTypeServer, "provider_base_url_unusable"
		}
		return &models.APIError{
			Status: status,
			Type:   errType,
			Code:   code,
			Message: fmt.Sprintf("%s is served by your organization's provider %q, but the gateway will not call it: %s.",
				subject, providerID, urlErr.PublicMessage()),
		}
	}
	return &models.APIError{
		Status:  http.StatusBadGateway,
		Type:    models.ErrTypeServer,
		Code:    "provider_unavailable",
		Message: fmt.Sprintf("%s is served by your organization's provider %q, but the gateway could not set that provider up; check its configuration.", subject, providerID),
	}
}

// speechModelAllowed applies the key's model restrictions (its own model list and its access
// groups) to a speech model. The auth plugin checks only a model known when the request
// arrives, which a Cartesia synthesis connection never has.
//
// model "" is a session or request that names no model, which the vendor serves on a default
// model of its own choosing. A key with a model list is refused it, since no list can name a
// model the vendor picks; access groups admit it only when one of the key's groups admits
// every model of the vendor ("*", or a pattern such as "deepgram/*").
func (h *Handlers) speechModelAllowed(rc *models.RequestContext, vendor, model string) error {
	key := h.lookupRequestKey(rc)
	if model == "" {
		if key != nil && len(key.AllowedModels) > 0 {
			return models.ErrForbidden(fmt.Sprintf(
				"API key is limited to named models; name the %s model this request should use", vendor))
		}
	} else if key != nil && !key.CanAccessModel(model) {
		return models.ErrForbidden("API key does not have access to model: " + model)
	}
	groups := splitCSV(rc.Metadata["key_access_groups"])
	if h.accessGroupChecker.IsEnabled() && len(groups) > 0 {
		// "<vendor>/" matches "*" and every prefix pattern that covers all of the vendor's
		// models, and no single model's name.
		checked, shown := model, fmt.Sprintf("Model %q is", model)
		if model == "" {
			checked, shown = vendor+"/", fmt.Sprintf("The %s default model is", vendor)
		}
		if _, allowed := h.accessGroupChecker.Check(checked, groups); !allowed {
			return models.ErrForbidden(fmt.Sprintf("%s not available for this API key. %s",
				shown, h.accessGroupChecker.DescribeAllowed(groups)))
		}
	}
	return nil
}

// keyModelAllowed applies the key's model restrictions (its own model list and
// its access groups) to a model.
func (h *Handlers) keyModelAllowed(rc *models.RequestContext, model string) error {
	if key := h.lookupRequestKey(rc); key != nil && !key.CanAccessModel(model) {
		return models.ErrForbidden("API key does not have access to model: " + model)
	}
	groups := splitCSV(rc.Metadata["key_access_groups"])
	if h.accessGroupChecker.IsEnabled() && len(groups) > 0 {
		if _, allowed := h.accessGroupChecker.Check(model, groups); !allowed {
			return models.ErrForbidden(fmt.Sprintf("Model %q is not available for this API key. %s",
				model, h.accessGroupChecker.DescribeAllowed(groups)))
		}
	}
	return nil
}

// speechClientKey reads the gateway key from wherever the vendor's own SDK puts
// its key: Deepgram's "Authorization: Token", Cartesia's X-API-Key header or
// api_key query parameter, or a Bearer token.
func speechClientKey(r *http.Request) string {
	if auth := r.Header.Get("Authorization"); auth != "" {
		for _, scheme := range []string{"Token ", "Bearer "} {
			if key, ok := strings.CutPrefix(auth, scheme); ok {
				return strings.TrimSpace(key)
			}
		}
	}
	if key := r.Header.Get("X-API-Key"); key != "" {
		return key
	}
	return r.URL.Query().Get("api_key")
}

// refuseAfterPolicyChange wraps a relay filter so that every frame first checks
// that the session's bound guardrail revision is still current; next, if nil,
// passes the frame through unchanged.
func refuseAfterPolicyChange(policy *guardrails.RealtimePolicy, next func(int, []byte) ([]realtime.Frame, error)) func(int, []byte) ([]realtime.Frame, error) {
	return func(messageType int, data []byte) ([]realtime.Frame, error) {
		if err := policy.Current(); err != nil {
			return nil, err
		}
		if next == nil {
			return []realtime.Frame{{MessageType: messageType, Data: data}}, nil
		}
		return next(messageType, data)
	}
}

// speechErrorBodyLimit is how much of a vendor's refusal body the error
// keeps; speechErrorReadLimit is how much is read to redact it first.
const (
	speechErrorBodyLimit = 4096
	speechErrorReadLimit = 64 << 10
	// speechHandshakeBodyCap is how much of a refused handshake's body
	// gorilla/websocket keeps (client.go: the first 1024 bytes).
	speechHandshakeBodyCap = 1024
)

func speechDialError(resp *http.Response, err error) error {
	return speechDialErrorFor(nil, resp, err, false)
}

// speechDialErrorFor reports a refused upstream handshake with the vendor's own message. A 4xx
// request error keeps its status; a rejected platform credential or an unreachable vendor is
// the gateway's failure (502), while a rejected org BYOK credential keeps its 401/403 status.
func speechDialErrorFor(rc *models.RequestContext, resp *http.Response, err error, isOrgProvider bool) error {
	redact := func(s string) string {
		if rc != nil {
			return rc.RedactForLog(s)
		}
		return models.RedactForCaller(s)
	}
	if resp == nil {
		return models.ErrUpstreamProvider(http.StatusBadGateway, redact("connecting to the speech provider: "+err.Error()))
	}
	var body []byte
	if resp.Body != nil {
		defer resp.Body.Close()
		body, _ = io.ReadAll(io.LimitReader(resp.Body, speechErrorReadLimit))
	}
	cut := len(body) >= speechHandshakeBodyCap && !strings.ContainsRune(" \n\r", rune(body[len(body)-1]))
	message := strings.TrimSpace(string(body))
	message = string(streaming.RedactEvent(streaming.Event{Raw: []byte(message)}).Raw)
	message = models.RedactCutText(message, cut)
	if len(message) > speechErrorBodyLimit {
		message = message[:speechErrorBodyLimit]
	}
	if message == "" {
		message = resp.Status
	}
	status := http.StatusBadGateway
	if resp.StatusCode >= 400 && resp.StatusCode < 500 &&
		(isOrgProvider || (resp.StatusCode != http.StatusUnauthorized && resp.StatusCode != http.StatusForbidden)) {
		status = resp.StatusCode
	}
	return &models.APIError{
		Status:  status,
		Type:    models.ErrTypeUpstream,
		Code:    fmt.Sprintf("provider_%d", resp.StatusCode),
		Message: redact(message),
	}
}
