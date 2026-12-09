package server

import (
	"context"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/gorilla/websocket"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/speech"
	"github.com/futureagi/agentcc-gateway/internal/realtime"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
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

// SpeechRelay serves a speech vendor's own streaming API at /{vendor}{path}, for example
// GET /deepgram/v1/listen. The client authenticates with its gateway key wherever the vendor's
// SDK puts its key; the gateway connects to the vendor with the platform's key, relays frames
// unchanged, and records the session's usage when it ends.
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

	provider, found := h.registry.GetProvider(vendor)
	relayer, isSpeech := provider.(providers.SpeechRelayProvider)
	if !found || !isSpeech || relayer.Vendor() != vendor {
		models.WriteError(w, models.ErrNotFound("provider_not_configured",
			fmt.Sprintf("no %s provider is configured", vendor)))
		return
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
	session, err := relayer.Open(path, r.URL.Query(), r.Header)
	if err != nil {
		models.WriteErrorFromError(w, err)
		return
	}
	rc.Provider = provider.ID()
	rc.Model = session.Model()
	rc.EndpointType = "speech_relay"
	if session.Kind == speech.Transcription {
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

	var upstream *websocket.Conn
	var speechPolicy *guardrails.RealtimePolicy
	dialCtx, cancel := context.WithTimeout(r.Context(), speechDialTimeout)
	defer cancel()
	err = h.engine.Process(dialCtx, rc, func(ctx context.Context, rc *models.RequestContext) error {
		// The vendor is reached on the platform's credential, which customer keys must not use.
		if h.orgProvidersOnly(ctx, rc) {
			return models.ErrForbidden(fmt.Sprintf(
				"%s is relayed with the platform's credentials, which this API key cannot use", vendor))
		}
		if allowed, ok := rc.Metadata["auth_allowed_providers"]; ok && !slices.Contains(splitCSV(allowed), rc.Provider) {
			return models.ErrForbidden("API key does not have access to provider: " + rc.Provider)
		}
		// A session whose requests name the model is checked request by request (AdmitModel).
		if rc.Model != "" || !session.ModelPerMessage() {
			if err := h.speechModelAllowed(rc, vendor, rc.Model); err != nil {
				return err
			}
		}
		plugin, ok := h.engine.Plugin("guardrails").(*guardrails.GuardrailPlugin)
		if !ok {
			// Bind configured speech checks when the pipeline plugin is
			// unavailable. Resolve implementations before opening the upstream
			// session.
			plugin = guardrails.NewPlugin(h.guardrailEngine, nil, nil, h.policyStore, h.tenantStore)
		}
		var policyErr *models.APIError
		speechPolicy, policyErr = plugin.BindRealtime(rc)
		if policyErr != nil {
			return policyErr
		}
		// Audio cannot be inspected as text before transcription or after synthesis.
		// Validate the supported direction before opening the vendor connection.
		if (session.Kind == speech.Transcription && speechPolicy.Blocking(guardrails.StagePre)) ||
			(session.Kind == speech.Synthesis && speechPolicy.Blocking(guardrails.StagePost)) ||
			(path == "/stt/turns/websocket" && speechPolicy.Blocking(guardrails.StagePost)) {
			return &models.APIError{Status: http.StatusForbidden, Type: models.ErrTypeGuardrail,
				Code: "realtime_guardrail_unsupported", Message: "configured blocking guardrails cannot inspect this speech protocol; use a supported text direction"}
		}
		conn, resp, err := speechDialer.DialContext(ctx, session.URL, session.Header)
		if err != nil {
			return speechDialError(resp, err)
		}
		upstream = conn
		return nil
	})
	if err != nil {
		models.WriteErrorFromError(w, err)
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
		if err != nil {
			rc.AddError(err)
		}
		return err
	}
	relaySession := realtime.NewSession("speech-"+rc.RequestID, rc.RequestID, orgID, rc.Model, rc.Provider, client, upstream)
	expire := time.AfterFunc(speechMaxSession, func() { relaySession.Close("max_duration") })
	relayConfig := realtime.RelayConfig{
		PingInterval:   30 * time.Second,
		PongTimeout:    10 * time.Second,
		IdleTimeout:    speechIdleTimeout,
		MaxMessageSize: 16 << 20,
		OnClientMessage: func(messageType int, data []byte) error {
			return session.ClientMessage(messageType == websocket.BinaryMessage, data)
		},
	}
	inspector := realtime.NewSpeechGuardrails(r.Context(), speechPolicy, vendor)
	if session.Kind == speech.Synthesis && speechPolicy.Has(guardrails.StagePre) {
		relayConfig.FilterClient = inspector.Client
	}
	if session.Kind == speech.Transcription && speechPolicy.Has(guardrails.StagePost) {
		relayConfig.FilterProvider = inspector.Provider
	}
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
	rc.SetMetadata("close_reason", relaySession.CloseReason)
	h.engine.RunPostPlugins(context.WithoutCancel(r.Context()), rc)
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

// speechDialError reports a refused upstream handshake with the vendor's own message. A request
// the vendor rejects keeps its status; a rejected platform credential or an unreachable vendor
// is the gateway's failure.
//
// Either can echo the URL the vendor was called with, key and all. The dial error's text is
// redacted by ErrUpstreamProvider. The vendor's body is often JSON, whose strings can write that
// URL with escapes ("wss:\/\/...", "\u0026key=...") that the URL rule set does not see as a URL
// but the client decodes back, so each JSON string is redacted as the text it decodes to
// (streaming.RedactEvent); every other byte stays as the vendor sent it.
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
	if resp == nil {
		return models.ErrUpstreamProvider(http.StatusBadGateway, "connecting to the speech provider: "+err.Error())
	}
	// Redact before the cut: a URL cut inside its userinfo or its query
	// leaves no "@" or name for the redactor to find, and the front of the
	// credential would go out. Past the cut nothing is kept, so reading
	// further than it is only to see where a URL there ends.
	//
	// The body may be cut short before it is read here too: on a refused
	// handshake gorilla/websocket keeps only the first
	// speechHandshakeBodyCap bytes of it. A body that long (or as long as
	// the read limit) may end inside a URL that has lost what marks its
	// credential, so a URL that runs to its end is redacted whole. A body
	// that ends in a space or a line break ended no URL inside it.
	body, _ := io.ReadAll(io.LimitReader(resp.Body, speechErrorReadLimit))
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
		resp.StatusCode != http.StatusUnauthorized && resp.StatusCode != http.StatusForbidden {
		status = resp.StatusCode
	}
	return &models.APIError{
		Status:  status,
		Type:    models.ErrTypeUpstream,
		Code:    fmt.Sprintf("provider_%d", resp.StatusCode),
		Message: message,
	}
}
