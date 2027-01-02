package server

import (
	"bytes"
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	capbudget "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
	"github.com/futureagi/agentcc-gateway/internal/requestview"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/futureagi/agentcc-gateway/internal/toolview"
	"github.com/futureagi/agentcc-gateway/internal/translation"
	_ "github.com/futureagi/agentcc-gateway/internal/translation/responses"
)

// CreateResponse handles POST /v1/responses.
// Passes through to the OpenAI Responses API via the provider.
func (h *Handlers) CreateResponse(w http.ResponseWriter, r *http.Request) {
	rc := models.AcquireRequestContext()
	r = r.WithContext(models.WithUpstreamHeaderObserver(r.Context(), rc.RecordUpstreamHeaders))
	defer rc.Release()
	defer rc.RunFinalizers()
	defer h.releaseAccountPoolReservation(rc)
	w, finishIdempotency := h.captureIdempotency(w, r, rc)
	defer finishIdempotency()
	w = saysCharge(w, rc)

	rc.RequestID = models.GetRequestID(r.Context())
	rc.TraceID = w.Header().Get("x-agentcc-trace-id")
	rc.EndpointType = "responses"
	rc.RequestHeaders = cloneRequestHeaders(r)
	body, err := io.ReadAll(io.LimitReader(r.Body, h.maxBodySize+1))
	if err != nil {
		models.WriteError(w, bodyReadRefusal(err, "read_error", "Failed to read request body"))
		return
	}
	if int64(len(body)) > h.maxBodySize {
		models.WriteError(w, &models.APIError{
			Status:  http.StatusRequestEntityTooLarge,
			Type:    models.ErrTypeInvalidRequest,
			Code:    "request_too_large",
			Message: fmt.Sprintf("Request body exceeds maximum size of %d bytes", h.maxBodySize),
		})
		return
	}

	// Minimal parse to extract model and stream flag.
	var topKeys map[string]json.RawMessage
	if err := json.Unmarshal(body, &topKeys); err == nil {
		for k := range topKeys {
			if k != "model" && strings.EqualFold(k, "model") {
				models.WriteError(w, models.ErrBadRequest("invalid_request", "ambiguous model field"))
				return
			}
		}
	}
	var req models.ResponsesRequest
	err = json.Unmarshal(body, &req)
	if err == nil { // each value has the right type, also one that is not sent
		if one := requestview.ResponsesOneKey(body); !bytes.Equal(one, body) {
			body, req = one, models.ResponsesRequest{}
			err = json.Unmarshal(body, &req)
		}
	}
	if err != nil {
		models.WriteError(w, models.ErrBadRequest("invalid_json", "Invalid JSON in request body: "+models.DescribeJSONError(err)))
		return
	}

	if req.Model == "" {
		models.WriteError(w, models.ErrBadRequest("missing_model", "model is required"))
		return
	}

	// A stored response belongs to the org of the key KeyAuth authenticated,
	// the same org GetResponse and DeleteResponse check.
	ownerOrgID, ok := h.callerOrgID(w, r)
	if !ok {
		return
	}

	rc.Model = req.Model
	rc.IsStream = req.Stream
	rc.UserID = req.User
	rc.SetSelectedGuardrailRequest(selectedResponsesGuardrailRequest(&req))
	if !completeResponsesInput(&req) {
		rc.GuardrailInputUnsupported = "Responses input contains content without a complete text projection"
	}
	// A background response is answered later, outside this creation
	// pipeline, so no output check here can read it: the guardrail
	// plugin refuses the request when a check on the answer would block.
	background := false
	if (req.Background != nil && *req.Background) || bytes.Equal(bytes.TrimSpace(req.Extra["background"]), []byte("true")) {
		background = true
		rc.MarkAnswerUnavailable(answerOfBackgroundResponse)
	}

	// Extract client IP.
	rc.Metadata["client_ip"] = middleware.ClientIP(r)

	// Pass Authorization header for auth plugin.
	setAuthMetadataFromRequest(rc, r)
	readGuardrailPolicyHeader(rc, r)

	// Caller dimensions, from the x-agentcc-metadata header and the body's metadata field.
	applyCallerMetadata(rc, r, req.Metadata)
	applyCallerExtras(rc, req.Extra)
	if pck := extractPromptCacheKey(r, req.PromptCacheKey); pck != "" {
		rc.Metadata[metaPromptCacheKey] = pck
	}

	// Resolve timeout.
	timeout := h.resolveTimeout(rc, r)
	ctx, cancel := withRequestTimeout(r.Context(), r, timeout, req.Stream)
	defer cancel()
	rc.Metadata["timeout_ms"] = fmt.Sprintf("%d", timeout.Milliseconds())

	// Peek key org_id before resolving org config (same as ChatCompletion).
	if !middleware.ApplyInternalServiceIdentity(r.Context(), rc) {
		if !peekDelegatedKey(r.Context(), rc) {
			h.peekKeyOrgID(rc)
		}
	}

	// Model-bundle admission for /v1/responses (Codex CLI): runs the exact same
	// shared-pool quota, multimodal, ZDR, and dual-mode OSS target selection engine
	// as /v1/chat/completions.
	var bundleOSSTargets []routing.OSSTarget
	if updatedBody, ossTargets, bErr := h.admitBundleResponsesRequest(ctx, r, rc, body); bErr != nil {
		applyBundleResponseHeaders(w.Header(), rc)
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, bErr))
		return
	} else {
		body = updatedBody
		req.Model = rc.Model
		bundleOSSTargets = ossTargets
		if len(bundleOSSTargets) > 0 {
			ctx = withBundleOSSTargets(ctx, bundleOSSTargets)
		}
	}

	// Resolve per-org config.
	orgID, orgCfg := h.resolveOrgConfig(rc)
	if orgID != "" {
		rc.Metadata["org_id"] = orgID
	}
	h.applyOrgRoutingOverrides(orgCfg, rc)
	h.applyOrgCacheOverrides(orgCfg, rc)
	h.applyOrgRateLimitOverrides(orgCfg, rc)
	h.applyOrgBudgetOverrides(orgCfg, rc)
	h.applyOrgCostTrackingOverrides(orgCfg, rc)
	h.applyOrgIPACLOverrides(orgCfg, rc)
	h.applyOrgAlertingOverrides(orgCfg, rc)
	h.applyOrgPrivacyOverrides(orgCfg, rc)
	h.applyOrgToolPolicyOverrides(orgCfg, rc)
	h.applyOrgAuditOverrides(orgCfg, rc)
	h.applyOrgModelDatabaseOverrides(orgCfg, rc)
	h.applyOrgModelMapOverrides(orgCfg, rc)
	bodyModel := req.Model
	if apiErr := h.enforceKeyModelACL(ctx, rc); apiErr != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, apiErr))
		return
	}
	req.Model = rc.Model

	callerModel := rc.Model
	if !h.enforceAccessGroups(w, r, rc) {
		return
	}
	if h.idempotencyBegin(w, r, rc, body) {
		return
	}
	if rc.Model != bodyModel {
		req.Model = rc.Model
		if body, err = rewriteRequestModel(body, rc.Model); err != nil {
			models.WriteError(w, models.ErrBadRequest("invalid_json", "Invalid JSON in request body: "+err.Error()))
			return
		}
		if rc.GuardrailRequest != nil {
			rc.GuardrailRequest.Model = rc.Model
		}
		if rc.SelectedGuardrailRequest() != nil {
			rc.SelectedGuardrailRequest().Model = rc.Model
		}
	}
	// An accepted native-only computer-use restriction binds before selection.
	// Unrestricted Responses requests bind native entry only on the native
	// ResponsesProvider branch below (matching handlers_anthropic.go).
	if h.nativeCaps != nil && rc.Routing.ComputerUse.Required {
		if refusal := h.bindNativeEntry(r, rc, orgCfg, models.NativeResponses); refusal != nil {
			models.WriteError(w, refusal)
			return
		}
	}

	// Resolve provider. A request with previous_response_id is resolved as any
	// other, which also decides the model it is sent, and goes to the provider
	// that created that response when load balancing picked another target.
	var provider providers.Provider
	var orgModelResolved bool
	sentModel := req.Model

	previousID, prevErr := extractPreviousResponseID(body)
	if prevErr != nil {
		models.WriteError(w, prevErr)
		return
	}
	var pinned providers.Provider
	var pinnedID string
	// Defer continuation refusal until after pre-plugins (auth, guardrails,
	// quota) run so policy refusals such as 403 input_guardrail_unsupported
	// take precedence over 404/503 continuation target errors.
	var deferredPinErr *models.APIError
	if previousID != "" {
		pinned, pinnedID, deferredPinErr = h.resolveContinuationTarget(ctx, orgID, orgCfg, ownerOrgID, previousID)
	}
	askedBody := body

	if len(bundleOSSTargets) > 0 {
		probeReq := &models.ChatCompletionRequest{Model: rc.Model}
		rc.Request = probeReq
		provider, err = h.resolveBundleOSSProvider(rc, bundleOSSTargets)
		rc.Request = nil
		if err != nil {
			models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, err))
			return
		}
		if probeReq.Model != "" && probeReq.Model != req.Model {
			if body, err = rewriteRequestModel(body, probeReq.Model); err != nil {
				models.WriteError(w, models.ErrBadRequest("invalid_json", "Invalid JSON in request body: "+models.DescribeJSONError(err)))
				return
			}
		}
		orgModelResolved = true
	}

	if !orgModelResolved && orgCfg != nil && orgID != "" && h.orgProviderCache != nil {
		// A provider the org lists the model under (host != ""): this route does
		// not apply the org's model_map (resolveOrgProvider's rule), as before
		// the map was read. An internal key whose own list leaves that provider
		// out goes on to the gateway's providers, as on chat.
		if orgProvider, providerID, _, host := h.orgRouteForKey(rc, orgID, orgCfg, req.Model); orgProvider != nil && host != "" &&
			(h.orgProvidersOnly(ctx, rc) || providerAllowedByCSV(rc.Metadata[metaKeyAllowedProviders], providerID)) {
			provider = orgProvider
			rc.Provider = providerID
			rc.Metadata["org_provider_model_match"] = req.Model
			rc.Metadata["billing_mode"] = billingBYOK
			noteOrgUpstreamModel(rc, req.Model, host)
			orgModelResolved = true
		}
	}

	if !orgModelResolved {
		rc.PassThrough = toolview.Responses(body)
		var upstreamModel string
		var resting *models.APIError
		var accountSelected bool
		if orgID != "" && !h.ownMapServes(rc, orgID, orgCfg, req.Model) {
			var poolErr error
			if provider, upstreamModel, accountSelected, poolErr = h.resolveResponsesAccount(ctx, rc, orgID, req.Model, previousID, ownerOrgID); poolErr != nil {
				errors.As(poolErr, &resting)
				var mayFallBack *accountsRestingError
				if !errors.As(poolErr, &mayFallBack) {
					if deferredPinErr != nil {
						poolErr = deferredPinErr
					}
					models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, poolErr))
					return
				}
			}
		}
		if !accountSelected {
			provider, upstreamModel, err = h.resolveNonChatProvider(withAccountsResting(ctx, resting), rc, orgID, orgCfg, req.Model, false)
			if err != nil {
				var apiErr *models.APIError
				if resting != nil && errors.As(err, &apiErr) && apiErr.NotServed {
					err = resting
				}
				if deferredPinErr != nil {
					err = deferredPinErr
				}
				models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, err))
				return
			}
		}
		if upstreamModel != "" && upstreamModel != req.Model {
			sentModel = upstreamModel
			if body, err = rewriteRequestModel(body, upstreamModel); err != nil {
				models.WriteError(w, models.ErrBadRequest("invalid_json", "Invalid JSON in request body: "+models.DescribeJSONError(err)))
				return
			}
		}
	}
	// Preserve the pre-passThroughModel routed model for canonical execution
	// and eligibility while keeping passThroughModel + admitRoute unchanged for
	// the native ResponsesProvider branch.
	routedModel := sentModel
	// The body is passed through as written: one the org's own provider took
	// under the id it registered names that id.
	if sent := passThroughModel(rc, req.Model); sent != req.Model {
		sentModel = sent
		if body, err = rewriteRequestModel(body, sent); err != nil {
			models.WriteError(w, models.ErrBadRequest("invalid_json", "Invalid JSON in request body: "+models.DescribeJSONError(err)))
			return
		}
	}

	// Apply per-org provider override.
	if shouldApplyOrgProviderOverride(rc) {
		provider = h.overrideWithOrgKey(rc, orgID, orgCfg, provider)
	}
	if pinned != nil || deferredPinErr != nil {
		rc.ProviderLocked = true // no other target can continue the response
		created, storeErr := h.createdResponse(ctx, provider, previousID, ownerOrgID)
		switch {
		case storeErr != nil:
			deferredPinErr = storeUnavailableAPIError("responses", storeErr)
		case created:
			deferredPinErr = nil
		case pinned != nil:
			if sent, ok := h.moveToCreator(ctx, rc, orgID, orgCfg, pinned, pinnedID); ok {
				provider, sentModel, body = pinned, sent, askedBody
				if sent != req.Model {
					if body, err = rewriteRequestModel(askedBody, sent); err != nil {
						models.WriteError(w, models.ErrBadRequest("invalid_json", "Invalid JSON in request body: "+models.DescribeJSONError(err)))
						return
					}
				}
			}
		}
	}
	// Resolve ownership from the final instance, including early org-model
	// matches and org overrides.
	rc.CredentialSource = credentialSourceOf(provider, orgID)
	if apiErr := h.admitRoute(rc, orgCfg, sentModel, provider); apiErr != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, apiErr))
		return
	}
	if !h.enforceQualifiedModelAccess(w, ctx, rc, orgCfg, callerModel) {
		return
	}

	// Type-assert to ResponsesProvider. Non-native providers (Vertex AI / Gemini,
	// Anthropic, Bedrock, etc.) run through canonical inbound translation instead
	// of returning 501.
	rp, ok := provider.(providers.ResponsesProvider)
	if !ok {
		if rc.Routing.ComputerUse.Required {
			models.WriteError(w, computerUseUnavailable())
			return
		}
		// Refuse gateway routing controls (provider, models, fallbacks,
		// plugins, route, transforms, preset, caching, extra_body) before
		// translation would silently drop them (matching handlers_anthropic.go).
		if apiErr := h.managedResponsesRouting(rc, body); apiErr != nil {
			models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, apiErr))
			return
		}
		// Clear the native Responses guardrail view so canonical input guardrails
		// and key-policy rewrites operate directly on rc.Request.
		rc.SetSelectedGuardrailRequest(nil)
		rc.GuardrailInputUnsupported = ""

		translator, hasTranslator := translation.InboundFor("responses")
		if !hasTranslator {
			models.WriteError(w, models.ErrInternal("responses translator not registered"))
			return
		}
		canonicalReq, drops, transErr := translator.RequestToCanonical(body)
		if transErr != nil {
			var apiErr *models.APIError
			if !errors.As(transErr, &apiErr) {
				apiErr = models.ErrBadRequest("invalid_request", transErr.Error())
			}
			models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, apiErr))
			return
		}
		canonicalReq.TranslatedFrom = "responses"
		canonicalReq.Model = routedModel
		canonicalReq.Stream = req.Stream
		rc.TranslationDrops = drops
		if len(drops) > 0 {
			joined := strings.Join(drops, ",")
			rc.Metadata["translation_drops"] = joined
			w.Header().Set("x-agentcc-translation-drops", joined)
		}
		rc.Request = canonicalReq
		rc.PassThrough = nil

		h.fixFallbackRoute(rc)
		if v := h.checkEligibility(rc, orgCfg, rc.Provider, routedModel, provider); v != nil {
			models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, v.apiError()))
			return
		}
		// Keep callCapGate here: agentbudget.counted does not count canonical
		// "responses" spend in a run, so capGateRoutes["responses"]=false is
		// what stops run budgets from being bypassed.
		if refusal := h.callCapGate(ctx, r, rc, body, orgCfg); refusal != nil {
			models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, refusal))
			return
		}

		wantsStore := req.Store == nil || *req.Store
		if req.Stream {
			if outer := h.resolveOuterTimeoutFor(r, rc, orgCfg, routing.RetryOverrides{}, timeout, true); outer > models.StreamLimitTimeout(ctx) {
				models.StreamSetTimeout(ctx, outer)
			}
			h.handleResponseStreamViaCanonical(ctx, w, rc, provider, translator, canonicalReq, ownerOrgID, wantsStore, orgCfg)
		} else {
			h.handleResponseNonStreamViaCanonical(ctx, w, rc, provider, translator, canonicalReq, ownerOrgID, wantsStore, orgCfg)
		}
		return
	}
	if rc.Metadata["billing_mode"] == billingManaged && sentModel != "" && sentModel != rc.Model {
		rc.Metadata["managed_model"] = sentModel
	}
	rc.ResponsesBodyLen = len(body)
	if req.MaxOutputTokens != nil && *req.MaxOutputTokens > 0 {
		rc.ResponsesMaxOutputTokens = *req.MaxOutputTokens
	}
	if rc.Metadata["billing_mode"] == billingManaged {
		if apiErr := h.managedResponsesRouting(rc, body); apiErr != nil {
			models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, apiErr))
			return
		}
		h.fixFallbackRoute(rc)
		if v := h.checkEligibility(rc, orgCfg, rc.Provider, sentModel, provider); v != nil {
			models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, v.apiError()))
			return
		}
	}
	if !rc.Routing.ComputerUse.Required {
		if refusal := h.bindNativeEntry(r, rc, orgCfg, models.NativeResponses); refusal != nil {
			models.WriteError(w, refusal)
			return
		}
	}
	if refusal := h.callCapGate(ctx, r, rc, body, orgCfg); refusal != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, refusal))
		return
	}

	// The request is passed through to the provider as the client sent it
	// (with the routed model), and rc.Request stays nil, as on the other
	// pass-through routes (see AnthropicMessages). The guardrail checks on
	// the request read the body the provider gets, in the chat shape, from
	// rc.PassThrough: a background request too, whose answer this pipeline
	// never gets but whose request it does. A check's rewrite of it (a
	// remediation) is written into the body sent.
	passThrough := toolview.Responses(body)
	passThrough.ContinuesStored(func(id string) []byte { return h.keptResponse(ctx, rp, id, ownerOrgID) })
	rc.PassThrough = passThrough
	var sent struct {
		Model string `json:"model"`
	}
	if json.Unmarshal(body, &sent) != nil {
		models.WriteError(w, computerUseUnavailable())
		return
	}
	if refusal := h.attachNativeEntry(ctx, rc, orgCfg, passThrough, provider, nil, sent.Model); refusal != nil {
		models.WriteError(w, refusal)
		return
	}

	// Refuse background:true upfront when the routed provider does not support
	// asynchronous background Responses execution (OpenRouter), rather
	// than silently executing synchronously and dropping the flag. Failover
	// picks its own targets and skips such a provider itself.
	allowFailover := !orgModelResolved && rc.Metadata["account_pool_id"] == ""
	if background && responsesBackgroundUnsupported(rc.Provider, provider) && h.responsesFailover(ctx, rc, orgCfg, allowFailover) == nil {
		models.WriteError(w, models.ErrBadRequest(
			"background_not_supported",
			fmt.Sprintf("Provider %q does not support background=true on /v1/responses", publicProviderLabel(rc, rc.Provider)),
		))
		return
	}

	if req.Stream {
		if !isAsyncJobContext(ctx) {
			if outer := h.resolveNativeResponsesOuterTimeout(r, rc, orgCfg, allowFailover, timeout); outer > models.StreamLimitTimeout(ctx) {
				models.StreamSetTimeout(ctx, outer)
			}
		}
		h.handleResponseStream(ctx, w, rc, rp, passThrough, ownerOrgID, background, orgCfg, allowFailover, deferredPinErr)
	} else {
		h.handleResponseNonStream(ctx, w, rc, rp, passThrough, ownerOrgID, background, orgCfg, allowFailover, deferredPinErr)
	}
}

// ownMapServes reports whether the org's model_map sends model, under this name, to
// one of the org's own providers that the key and the org's rules allow. Such a
// provider takes a Responses request before a connected account does, as one that
// lists the model.
func (h *Handlers) ownMapServes(rc *models.RequestContext, orgID string, orgCfg *tenant.OrgConfig, model string) bool {
	own, providerID, upstream, listed, _, _, _ := h.orgRouteForFiltered(rc, orgID, orgCfg, model, nil, rc.Metadata[metaKeyAllowedProviders])
	return own != nil && listed == "" && upstream == model &&
		h.ownKeyPolicyRefusal(rc, orgCfg, providerID, upstream, own) == nil
}

// responsesBackgroundUnsupported reports whether a provider is known to answer
// a background request synchronously and is not asked for one: OpenRouter echoes
// background false after it has run, and charged for, the whole request.
func responsesBackgroundUnsupported(providerID string, provider providers.Provider) bool {
	if strings.EqualFold(providerID, "openrouter") {
		return true
	}
	if hoster, ok := provider.(interface{ BaseURLHost() string }); ok {
		host := strings.ToLower(hoster.BaseURLHost())
		if host == "openrouter.ai" || strings.HasSuffix(host, ".openrouter.ai") {
			return true
		}
	}
	return false
}

// backgroundFallbackHeader says that a background request was answered at once: the
// whole answer is in this response, and there is nothing to wait for.
const backgroundFallbackHeader = "X-AgentCC-Background-Fallback"

// runsBackgroundAtOnce reports whether p is Groq, which has no work in the background
// and answers such a request like any other. A client that polls finds the answer
// completed. A stream has to say so before its first event.
func runsBackgroundAtOnce(p any) bool {
	hoster, ok := p.(interface{ BaseURLHost() string })
	return ok && strings.EqualFold(hoster.BaseURLHost(), "api.groq.com")
}

// ranAtOnce reports whether body, the answer to a background request, is the whole
// answer: it says background false, or says nothing of it and is neither queued nor in
// progress.
func ranAtOnce(body []byte) bool {
	var answer struct {
		Background *bool  `json:"background"`
		Status     string `json:"status"`
	}
	if json.Unmarshal(body, &answer) != nil {
		return false
	}
	if answer.Background != nil {
		return !*answer.Background
	}
	return answer.Status != "" && answer.Status != "queued" && answer.Status != "in_progress"
}

// lacksResponses reports whether p has shown that it has no Responses API for model
// (providers.PartialResponsesProvider).
func lacksResponses(p providers.Provider, model string) bool {
	partial, ok := p.(providers.PartialResponsesProvider)
	return ok && partial.LacksResponses(model)
}

// cannotServeResponses reports whether err, rp's answer, says that it cannot serve the
// request's model over the Responses API at all.
func cannotServeResponses(rp providers.ResponsesProvider, err error) bool {
	partial, ok := rp.(providers.PartialResponsesProvider)
	return ok && err != nil && partial.CannotServeResponses(err)
}

// passOverUnserved is err, a target's answer, as a failover run takes it. A target that
// cannot serve the Responses API at all (unserved) is passed over like one without it,
// also when fo does not move on from its status. Its answer stays the error of a run
// that finds no other target.
func passOverUnserved(fo *routing.Failover, err error, unserved bool) error {
	if err != nil && unserved && !fo.ShouldFailover(err) {
		return routing.SkipHop(err, models.ReasonPolicy)
	}
	return err
}

// responsesSkippedError is the answer to a failover run that skipped targets
// and got no provider's error: 400 when every target of the model is in
// withoutBackground, the providers skipped for a background request, 501 when every
// one is in withoutAPI, those that do not have the Responses API, and 503
// when another one could not be tried. Any other err is returned.
func (h *Handlers) responsesSkippedError(model string, err error, withoutBackground, withoutAPI map[string]bool) error {
	if _, prev, skipped := routing.SkippedHop(err); !skipped || prev != nil {
		return err
	}
	if len(withoutBackground) == 0 {
		tried := true
		_, _ = h.registry.Router().ExcludeTargets(model, func(id string) error {
			tried = tried && withoutAPI[id]
			return nil
		})
		if tried && len(withoutAPI) > 0 {
			return &models.APIError{Status: http.StatusNotImplemented, Type: models.ErrTypeServer, Code: "not_supported",
				Message: fmt.Sprintf("No provider of model %q supports the Responses API", model)}
		}
		return models.ErrServiceUnavailable(fmt.Sprintf("the providers of model %q that serve /v1/responses are unavailable", model))
	}
	others := false
	_, _ = h.registry.Router().ExcludeTargets(model, func(id string) error {
		others = others || !withoutBackground[id]
		return nil
	})
	if others {
		return models.ErrServiceUnavailable(fmt.Sprintf("the providers of model %q that support background=true on /v1/responses are unavailable", model))
	}
	return models.ErrBadRequest("background_not_supported", fmt.Sprintf("No provider of model %q supports background=true on /v1/responses", model))
}

// responsesFailover returns the active Failover handler for a Responses API
// request when multi-target failover is enabled and applicable.
func (h *Handlers) responsesFailover(ctx context.Context, rc *models.RequestContext, orgCfg *tenant.OrgConfig, allowFailover bool) *routing.Failover {
	if ossTargets := bundleOSSTargetsFromContext(ctx); len(ossTargets) > 0 {
		if bfo := h.bundleOSSFailover(rc, ossTargets, h.effectiveFailover(orgCfg)); bfo != nil {
			return bfo
		}
		return nil
	}
	if !allowFailover || rc == nil || rc.ProviderLocked || h.registry == nil {
		return nil
	}
	fo := h.effectiveFailover(orgCfg)
	if !fo.IsEnabled() {
		return nil
	}
	if r := h.registry.Router(); r == nil || r.TargetCount(rc.Model) < 2 {
		return nil
	}
	return fo
}

// resolveNativeResponsesOuterTimeout widens a multi-target streamed native
// /v1/responses request's outer silence ceiling up to server.max_request_timeout
// (or 2*outer when maxTimeout is unset) so a per-attempt timeout on target 1
// leaves the request context alive for failover to target 2. Explicit caller
// timeout headers and single-shot requests are never widened.
func (h *Handlers) resolveNativeResponsesOuterTimeout(r *http.Request, rc *models.RequestContext, orgCfg *tenant.OrgConfig, allowFailover bool, timeout time.Duration) time.Duration {
	outer := timeout
	if _, hasHeader := middleware.RequestTimeoutHeader(r); hasHeader {
		return outer
	}
	fo := h.responsesFailover(r.Context(), rc, orgCfg, allowFailover)
	if fo == nil {
		return outer
	}
	cfg, retryer := fo.Settings()
	if cfg.MaxAttempts <= 1 && (retryer == nil || !retryer.IsEnabled()) {
		return outer
	}
	if def := h.clampTimeout(h.defaultTimeout); def > outer {
		outer = def
	}
	if h.maxTimeout > outer {
		return h.maxTimeout
	}
	if h.maxTimeout == 0 && outer > 0 {
		return 2 * outer
	}
	return outer
}

// inspectedResponsesBodyRejection maps a failed HTTP 200 Responses body to a
// gateway-owned UpstreamRejection so inspected callers get a sanitized refusal
// carrying x-agentcc-upstream-status: 200 without leaking provider diagnostics.
func inspectedResponsesBodyRejection(body []byte) *models.APIError {
	var envelope struct {
		Object string `json:"object"`
		Status string `json:"status"`
		Error  *struct {
			Code string `json:"code"`
			Type string `json:"type"`
		} `json:"error"`
	}
	if err := json.Unmarshal(body, &envelope); err != nil {
		return models.UpstreamRejection(http.StatusOK)
	}
	if envelope.Status != "failed" && envelope.Object != "error" && envelope.Error == nil {
		return nil
	}
	status := http.StatusBadGateway
	if envelope.Error != nil {
		switch strings.ToLower(strings.TrimSpace(envelope.Error.Code)) {
		case "rate_limit_exceeded", "insufficient_quota":
			status = http.StatusTooManyRequests
		case "invalid_request_error", "invalid_value", "invalid_api_key":
			if envelope.Error.Code == "invalid_api_key" {
				status = http.StatusUnauthorized
			} else {
				status = http.StatusBadRequest
			}
		case "not_found":
			status = http.StatusNotFound
		case "timeout", "request_timeout":
			status = http.StatusRequestTimeout
		}
		if status == http.StatusBadGateway {
			switch strings.ToLower(strings.TrimSpace(envelope.Error.Type)) {
			case "rate_limit_error":
				status = http.StatusTooManyRequests
			case "authentication_error":
				status = http.StatusUnauthorized
			case "permission_error":
				status = http.StatusForbidden
			case "not_found_error":
				status = http.StatusNotFound
			case "invalid_request_error":
				status = http.StatusBadRequest
			}
		}
	}
	rej := models.UpstreamRejection(status)
	rej.UpstreamStatus = http.StatusOK
	rej.UpstreamStatusVisible = true
	return rej
}

// refuseUnpricedBackground is the refusal of a background response paid
// from prepaid credit, which never pays for what the gateway cannot price: a
// background response's final usage is known only when its answer is read,
// which may be never (bookBackgroundAnswer). The provider calls run it first, after
// the pre-plugins: the auth plugin has authenticated the key (a key it
// refuses gets its 401 or 403, never this 400), key_type is the
// authenticated key's, and the provider is never called.
func refuseUnpricedBackground(rc *models.RequestContext, background bool) error {
	if background && paidFromPrepaidCredit(rc) {
		return errUsageUnavailable()
	}
	return nil
}

func (h *Handlers) handleResponseNonStream(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, rp providers.ResponsesProvider, req models.NativeBody, ownerOrgID string, background bool, orgCfg *tenant.OrgConfig, allowFailover bool, pinErr ...*models.APIError) {
	// Wrap the provider call so it runs through the pipeline engine
	// (auth, rate limiting, budget, cost, logging, guardrails).
	var respBody []byte
	var continuation responseContinuation
	unserved := false // the latest target cannot serve the Responses API at all
	dispatchSingle := func(callCtx context.Context, callRC *models.RequestContext, kind models.AttemptKind, targetRP providers.ResponsesProvider, targetProviderID string, modelOverride string) error {
		unserved = false
		hopDispatched := false
		defer func() {
			if !hopDispatched && callRC.Billing.LastAddPending {
				h.releaseLastAdd(callRC)
			}
		}()
		dispatchCtx, nativeBody, attempt, refusal := h.beforeNativeDispatch(callCtx, callRC, req, targetRP, nil, "")
		if refusal != nil {
			return refusal
		}
		defer h.endNativeAttempt(attempt, capbudget.NativeAborted)
		if modelOverride != "" && modelOverride != callRC.Model {
			if rewritten, err := rewriteRequestModel(nativeBody, modelOverride); err == nil {
				nativeBody = rewritten
			}
		}
		var contRefusal *models.APIError
		continuation, contRefusal = h.prepareResponseContinuation(dispatchCtx, targetRP, nativeBody, ownerOrgID, models.BundleZDR(callRC))
		if contRefusal != nil {
			return refuseContinuation(contRefusal)
		}
		continuation.providerID = targetProviderID
		continuation.providerSecrets = callRC.ProviderSecrets()
		if background {
			retriever, ok := targetRP.(providers.ResponsesRetriever)
			if !ok || h.responsesStore == nil {
				return models.ErrBadRequest("background_not_supported", "Background responses require provider retrieval and response storage; use background:false")
			}
			continuation.retriever = retriever
		}
		if p, ok := targetRP.(providers.Provider); ok {
			noteAccountPoolAttempt(callRC, p)
		}
		sendBody, pinErr := h.responsesWireBodyForAttempt(callRC, targetProviderID, targetRP, nativeBody)
		if pinErr != nil {
			return models.ErrBadRequest("invalid_json", "Invalid JSON in request body: "+models.DescribeJSONError(pinErr))
		}
		orgOwnedHop := h.isOrgOwnedProvider(callRC, targetProviderID, targetRP)
		hopCred := credentialType(callRC)
		if hopCred == models.CredentialManaged && orgOwnedHop {
			hopCred = models.CredentialBYOK
		}
		var managedAttemptID string
		if credentialType(callRC) == models.CredentialManaged {
			attemptModel := cmp.Or(modelOverride, callRC.Metadata["managed_model"], callRC.RoutedModel, callRC.Model)
			if !callRC.CanRecordAttempt() {
				return models.ErrServiceUnavailable("attempt limit reached")
			}
			a := callRC.AddAttempt(models.Attempt{
				Kind:           kind,
				Provider:       cmp.Or(targetProviderID, callRC.Provider),
				Model:          attemptModel,
				CredentialType: hopCred,
				Outcome:        models.OutcomeError,
				ErrorClass:     models.ErrClassUnknown,
				ErrorOrigin:    models.OriginGateway,
				StartedAt:      time.Now(),
				EndpointID:     callRC.Billing.EndpointID,
				Pricing:        models.NewAttemptPricing(&callRC.Billing),
				InFlight:       true,
			})
			if a.AttemptID == "" {
				return models.ErrServiceUnavailable("attempt limit reached")
			}
			managedAttemptID = a.AttemptID
			models.MarkDispatched(dispatchCtx)
		}
		hopDispatched = true
		callRC.Billing.LastAddPending = false
		if managedAttemptID != "" {
			clearDispatchedWithoutUsage(callRC)
		}
		var sent dispatchTrace
		body, statusCode, err := targetRP.CreateResponse(sent.trace(dispatchCtx), sendBody)
		unserved = cannotServeResponses(targetRP, err)
		stampProvider(callRC, err, targetProviderID)
		if err != nil {
			if models.BundleFunded(callRC) && sent.unanswered(dispatchCtx, err) {
				markBundleDispatchedWithoutUsage(callRC)
			}
			if managedAttemptID != "" {
				var apiErr *models.APIError
				_ = errors.As(err, &apiErr)
				outcome, class, origin := routing.AttemptResult(dispatchCtx, err)
				rejected := isDecisionProviderRejected(apiErr)
				unanswered := sent.isNonChatUnanswered(dispatchCtx, err)
				callRC.UpdateAttempt(managedAttemptID, func(a *models.Attempt) {
					a.InFlight = false
					a.LatencyMs = time.Since(a.StartedAt).Milliseconds()
					a.Outcome = outcome
					a.ErrorClass = class
					a.ErrorOrigin = origin
					if apiErr != nil {
						a.StatusCode = cmp.Or(apiErr.UpstreamStatus, apiErr.Status)
					}
					a.ProviderRejected = rejected
					if unanswered {
						a.Unanswered = true
						if hopCred == models.CredentialManaged {
							a.DispatchedWithoutUsage = true
						}
					}
				})
				if unanswered && hopCred == models.CredentialManaged {
					callRC.SetMetadata(usageUnreadableMetadataKey, creditsplugin.UsageDispatchedWithoutUsage)
				}
			}
			if callRC.Inspection != nil && callRC.Inspection.Required(models.InspectionOutput) {
				var apiErr *models.APIError
				isAPIErr := errors.As(err, &apiErr)
				if (statusCode < 400 || statusCode > 599) && isAPIErr {
					statusCode = apiErr.UpstreamStatus
				}
				if statusCode >= 400 && statusCode <= 599 {
					rej := models.UpstreamRejection(statusCode)
					// The rejection drops the provider's code and text, which
					// failover needs to know a moderation refusal by.
					rej.ContentModerated = isAPIErr && routing.IsContentModerationBlock(apiErr)
					return rej
				}
			}
			return err
		}
		if callRC.Inspection != nil && callRC.Inspection.Required(models.InspectionOutput) {
			var rej *models.APIError
			answerInTurn(callCtx, body, func() { rej = inspectedResponsesBodyRejection(body) })
			if rej != nil {
				return rej
			}
		}
		respBody = body
		if targetProviderID != "" {
			callRC.Provider = targetProviderID
		}
		recordServedBy(callRC, targetRP)
		h.pinPromptCacheProvider(callRC, callRC.Model, callRC.Provider)

		answerInTurn(callCtx, body, func() {
			// The response's usage prices it (the cost plugin).
			model, usage := responsesUsage(body)
			if model != "" {
				callRC.ResolvedModel = model
			}
			callRC.Response = &models.ChatCompletionResponse{Model: callRC.ResolvedModel, Usage: usage}
			if managedAttemptID != "" {
				missingUsage := usage == nil || (usage.NeedsTokenEstimate() && !usage.HasReportedCost())
				callRC.UpdateAttempt(managedAttemptID, func(a *models.Attempt) {
					a.InFlight = false
					a.LatencyMs = time.Since(a.StartedAt).Milliseconds()
					a.Outcome = models.OutcomeSuccess
					a.StatusCode = http.StatusOK
					a.ErrorClass = ""
					a.ErrorOrigin = ""
					a.Usage = usage
					if missingUsage {
						a.Unanswered = true
						if hopCred == models.CredentialManaged {
							a.DispatchedWithoutUsage = true
						}
					}
				})
				if missingUsage && hopCred == models.CredentialManaged {
					callRC.SetMetadata(usageUnreadableMetadataKey, creditsplugin.UsageDispatchedWithoutUsage)
				}
			}
			callRC.GuardrailResponse = assistantText(responsesOutputText(body))
			setNativeOutputProjection(callRC, "responses", body)
		})
		// An output check reads the answer the client gets, not only its
		// usage; one it cannot read is refused when a check would block.
		if callRC.Flags.AnswerReaders != 0 {
			var answer *models.ChatCompletionResponse
			answerInTurn(callCtx, body, func() { answer, err = openai.ResponsesAnswer(body) })
			if err == nil {
				giveChecksTheAnswer(callCtx, callRC, answer)
			} else {
				markAnswerUnreadable(callRC)
			}
		} else {
			inspectOutput(callCtx, callRC)
		}
		if refusal := validateNativeResponse(callCtx, req, callRC.Routing.ComputerUse, body); refusal != nil {
			return refusal
		}
		if refusal := h.endNativeAttempt(attempt, capbudget.NativeCompleted); refusal != nil {
			return refusal
		}
		return nil
	}
	providerCall := func(callCtx context.Context, callRC *models.RequestContext) error {
		if len(pinErr) > 0 && pinErr[0] != nil {
			return refuseContinuation(pinErr[0])
		}
		if err := refuseUnpricedBackground(callRC, background); err != nil {
			return err
		}
		if fo := h.responsesFailover(callCtx, callRC, orgCfg, allowFailover); fo != nil {
			admittedProvider := callRC.Provider
			admittedModel := cmp.Or(callRC.Metadata["managed_model"], callRC.RoutedModel, callRC.Model)
			prevProvider, prevModel := "", ""
			withoutBackground, withoutAPI := map[string]bool{}, map[string]bool{}
			asked, routed := checkedModel(callRC), callRC.RoutedModel
			res, err := h.executeProviderFailover(callCtx, callRC, fo, orgCfg, func(foCtx context.Context, providerID string, p providers.Provider, modelOverride string) error {
				targetRP, ok := p.(providers.ResponsesProvider)
				if background && (!ok || responsesBackgroundUnsupported(providerID, p)) {
					withoutBackground[providerID] = true
					return routing.SkipHop(nil, models.ReasonPolicy)
				}
				if !ok || lacksResponses(p, cmp.Or(modelOverride, callRC.Model)) {
					withoutAPI[providerID] = true
					return routing.SkipHop(nil, models.ReasonPolicy)
				}
				if err := h.uncheckedModelRefusal(foCtx, callRC, p, asked, routed, modelOverride); err != nil {
					return err
				}
				hopModel := cmp.Or(modelOverride, callRC.Metadata["managed_model"], callRC.RoutedModel, callRC.Model)
				// Match chat failoverHops: a first hop on a provider/model other than
				// the admitted one, a failover hop, or a retry after a hold-consuming
				// attempt must reserve additional managed credits before dispatch.
				var kind models.AttemptKind
				needReserveAdd := false
				switch {
				case prevProvider == "":
					kind = models.AttemptPrimary
					needReserveAdd = providerID != admittedProvider || hopModel != admittedModel
				case providerID == prevProvider:
					kind = models.AttemptRetry
					needReserveAdd = hopModel != prevModel || retryConsumesHold(callRC)
				default:
					kind = models.AttemptFailover
					needReserveAdd = true
				}
				if err := h.holdAttemptBudget(foCtx, callRC, kind, providerID, modelOverride); err != nil {
					return err
				}
				if needReserveAdd && credentialType(callRC) == models.CredentialManaged && !h.isOrgOwnedProvider(callRC, providerID, targetRP) {
					if ok, rerr := h.reserveAdd(callRC, providerID, hopModel); !ok || rerr != nil {
						h.recordSkippedHop(callRC, kind, models.ReasonSkippedInsufficientCredits, providerID, hopModel)
						return routing.SkipHop(nil, models.ReasonSkippedInsufficientCredits)
					}
				}
				prevProvider, prevModel = providerID, hopModel
				err := dispatchSingle(foCtx, callRC, kind, targetRP, providerID, modelOverride)
				return passOverUnserved(fo, err, unserved)
			})
			if err != nil {
				err = h.responsesSkippedError(callRC.Model, budgetHopError(callRC, err), withoutBackground, withoutAPI)
				h.recordProviderRateLimitRejection(callRC, err)
				return err
			}
			if res != nil {
				if res.FallbackUsed {
					callRC.Flags.FallbackUsed = true
					callRC.Metadata["original_provider"] = res.OriginalProvider
					callRC.Metadata["fallback_provider"] = res.ProviderID
				}
				if res.StrategyName != "" {
					callRC.Metadata["routing_strategy"] = res.StrategyName
				}
			}
			return nil
		}
		hold, rlErr := h.admitProviderRateLimit(callCtx, callRC, callRC.Provider, h.isOrgOwnedProvider(callRC, callRC.Provider, rp))
		if rlErr != nil {
			h.recordProviderRateLimitRejection(callRC, rlErr)
			return rlErr
		}
		err := dispatchSingle(callCtx, callRC, models.AttemptPrimary, rp, callRC.Provider, "")
		if err != nil {
			hold.Rollback()
			return err
		}
		hold.Attach(callRC)
		return nil
	}

	// The response is stored for retrieval only once the response-side checks
	// have accepted it, and before it is exported to the observers, so what a
	// later GET returns is what this caller was given.
	committed, stored, backgroundFallback := false, false, false
	commit := func(context.Context, *models.RequestContext) *models.APIError {
		committed = true
		// If an unknown upstream silently ignored background=true and ran
		// synchronously (echoing background=false), the upstream call already
		// completed and will be billed: deliver the completed response with a
		// fallback header instead of withholding it behind a 400.
		if background {
			answerInTurn(ctx, respBody, func() { backgroundFallback = ranAtOnce(respBody) })
			continuation.payer = backgroundPayer(rc, orgCfg)
		}
		// A failed response's error is the upstream's text, and a 200 body
		// that is not a response is the upstream's error: it is stored and
		// served with its URL credentials removed.
		answerInTurn(ctx, respBody, func() {
			respBody = h.echoKeptResponse(redactResponsesBodyWithSecrets(respBody, rc.ProviderSecrets()...), continuation)
		})
		stored = h.rememberResponseErr(ctx, respBody, ownerOrgID, continuation, true, false) == nil
		if !stored {
			answerInTurn(ctx, respBody, func() { respBody = setResponseStore(respBody, false) })
		}
		return nil
	}

	// An output check that withheld the answer is refused like a pre-stage
	// block, and respBody is never served.
	prepareTextInspection(ctx, rc, "responses.create")
	processErr := h.engine.ProcessWithResponseCommit(ctx, rc, providerCall, commit)
	h.afterNativeBilling(context.WithoutCancel(ctx), rc)
	if err := pipelineErr(rc, processErr); err != nil {
		h.recordAccountPoolOutcome(context.WithoutCancel(ctx), rc, err)
		models.WriteErrorFromError(w, providerFailure(rc, err))
		return
	}
	h.recordAccountPoolOutcome(context.WithoutCancel(ctx), rc, nil)

	// Short-circuit check (e.g., cache hit).
	if rc.Flags.ShortCircuited && rc.Response != nil {
		h.setAgentccHeaders(w, rc)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		writeAnswer(ctx, w, rc.Response)
		return
	}

	if respBody == nil {
		models.WriteError(w, models.ErrInternal("no response from provider"))
		return
	}

	if !committed {
		// The commit runs only for a response no plugin recorded an error
		// on; one served without it is still redacted, and not stored.
		answerInTurn(ctx, respBody, func() {
			respBody = setResponseStore(redactResponsesBodyWithSecrets(respBody, rc.ProviderSecrets()...), false)
		})
	}
	if !stored {
		w.Header().Set("X-AgentCC-Response-Stored", "false")
	}
	if backgroundFallback {
		w.Header().Set(backgroundFallbackHeader, "synchronous")
	}

	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	sendAnswer(ctx, w, respBody)
}

func (h *Handlers) handleResponseStream(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, rp providers.ResponsesProvider, req models.NativeBody, ownerOrgID string, background bool, orgCfg *tenant.OrgConfig, allowFailover bool, pinErr ...*models.APIError) {
	// Derive an explicit cancellable stream context so client write errors or
	// mid-stream disconnects immediately cancel the upstream HTTP stream before
	// post-plugins run, preventing leaked upstream goroutines and token burn.
	streamRootCtx, cancelUpstream := context.WithCancel(models.WithDispatchTrace(ctx))
	defer cancelUpstream()
	var servingTimeout time.Duration
	var cancelAttemptStream context.CancelFunc
	defer func() {
		if cancelAttemptStream != nil {
			cancelAttemptStream()
		}
	}()

	var nativeAttempt capbudget.NativeAttempt
	var stream io.ReadCloser
	postComplete := false
	defer func() {
		h.endNativeAttempt(nativeAttempt, capbudget.NativeAborted)
		if !postComplete && stream != nil && models.BundleFunded(rc) {
			markBundleDispatchedWithoutUsage(rc)
		}
		if !postComplete && stream != nil && paidFromPrepaidCredit(rc) {
			markDispatchedWithoutUsage(rc, latestAttemptID(rc))
			markBundleDispatchedWithoutUsage(rc)
			h.chargeTheHoldWithReason(context.WithoutCancel(ctx), rc, creditsplugin.UsageDispatchedWithoutUsage)
		}
		if (nativeAttempt != nil || stream != nil) && !postComplete {
			h.engine.RunPostPlugins(context.WithoutCancel(ctx), rc)
		}
		h.afterNativeBilling(context.WithoutCancel(ctx), rc)
	}()
	// Run pre-plugins (auth, rate limit, budget, guardrails) via engine.Process.
	// The provider call starts the stream; post-plugins run after the stream ends.
	var continuation responseContinuation
	// streamCallCtx is the context the upstream call runs on: a deadline
	// that ends it cuts the stream (streamCutError).
	streamCallCtx := streamRootCtx
	// The request's time to first token: from the upstream call to the first
	// event of model output the relay reads.
	ttft := newFirstTokenWatch(rc, responsesFirstToken)
	unserved := false // the latest target cannot serve the Responses API at all
	atOnce := false   // the target that streams has no work in the background
	openSingle := func(callCtx context.Context, callRC *models.RequestContext, kind models.AttemptKind, targetRP providers.ResponsesProvider, targetProviderID string, modelOverride string) error {
		unserved = false
		hopDispatched := false
		defer func() {
			if !hopDispatched && callRC.Billing.LastAddPending {
				h.releaseLastAdd(callRC)
			}
		}()
		models.StreamAgain(streamRootCtx)
		if err := callCtx.Err(); err != nil {
			return wrapAttemptTimeout(streamRootCtx, callCtx, err)
		}
		// The body after the checks on the request, with any rewrite of
		// theirs.
		gate, refusal := prepareNativeStream(callCtx, req, callRC.Routing.ComputerUse)
		if refusal != nil {
			return refusal
		}
		// Keep the opened stream bound to streamRootCtx so a short-lived
		// per-attempt failover context cannot cancel it after opening.
		dispatchCtx, body, attempt, refusal := h.beforeNativeDispatch(streamRootCtx, callRC, req, targetRP, nil, "")
		if refusal != nil {
			return refusal
		}
		askedModel, attemptModel := callRC.Model, callRC.RoutedModel
		if modelOverride != "" {
			askedModel, attemptModel = "", modelOverride
		}
		attemptIdleTimeout := h.streamAttemptIdleTimeout(streamRootCtx, callRC, orgCfg, askedModel, attemptModel)
		dispatchCtx = h.withExplicitStreamModelTimeoutFor(dispatchCtx, callRC, orgCfg, askedModel, attemptModel)
		var openLimit time.Duration
		if attemptIdleTimeout > 0 {
			if outerLimit := models.StreamLimitTimeout(streamRootCtx); outerLimit == 0 || outerLimit > attemptIdleTimeout {
				openLimit = attemptIdleTimeout
			}
		}
		if d, ok := callCtx.Deadline(); ok {
			if rootD, rootOK := streamRootCtx.Deadline(); !rootOK || d.Before(rootD) {
				remaining := time.Until(d)
				if remaining <= 0 {
					h.endNativeAttempt(attempt, capbudget.NativeAborted)
					return wrapAttemptTimeout(streamRootCtx, callCtx, context.DeadlineExceeded)
				}
				if openLimit == 0 || remaining < openLimit {
					openLimit = remaining
				}
			}
		}
		var attemptCancel context.CancelFunc
		if openLimit > 0 {
			// Bound this attempt with a stream limit (not context.WithTimeout) so
			// headers/startup time out cleanly while streamRootCtx stays alive for
			// failover, and an opened stream keeps advancing as events arrive.
			dispatchCtx, attemptCancel = withRequestTimeout(dispatchCtx, nil, openLimit, true)
		}
		if modelOverride != "" && modelOverride != callRC.Model {
			if rewritten, err := rewriteRequestModel(body, modelOverride); err == nil {
				body = rewritten
			}
		}
		nativeAttempt = attempt
		opened := false
		defer func() {
			if !opened {
				if attemptCancel != nil {
					attemptCancel()
				}
				h.endNativeAttempt(attempt, capbudget.NativeAborted)
			}
		}()
		continuation, refusal = h.prepareResponseContinuation(dispatchCtx, targetRP, body, ownerOrgID, models.BundleZDR(callRC))
		if refusal != nil {
			return refuseContinuation(refusal)
		}
		continuation.providerID = targetProviderID
		continuation.providerSecrets = callRC.ProviderSecrets()
		if p, ok := targetRP.(providers.Provider); ok {
			noteAccountPoolAttempt(callRC, p)
		}
		sendBody, pinErr := h.responsesWireBodyForAttempt(callRC, targetProviderID, targetRP, body)
		if pinErr != nil {
			return models.ErrBadRequest("invalid_json", "Invalid JSON in request body: "+models.DescribeJSONError(pinErr))
		}
		orgOwnedHop := h.isOrgOwnedProvider(callRC, targetProviderID, targetRP)
		hopCred := credentialType(callRC)
		if hopCred == models.CredentialManaged && orgOwnedHop {
			hopCred = models.CredentialBYOK
		}
		var managedAttemptID string
		if credentialType(callRC) == models.CredentialManaged {
			attemptModel := cmp.Or(modelOverride, callRC.Metadata["managed_model"], callRC.RoutedModel, callRC.Model)
			if !callRC.CanRecordAttempt() {
				return models.ErrServiceUnavailable("attempt limit reached")
			}
			a := callRC.AddAttempt(models.Attempt{
				Kind:           kind,
				Provider:       cmp.Or(targetProviderID, callRC.Provider),
				Model:          attemptModel,
				CredentialType: hopCred,
				Outcome:        models.OutcomeError,
				ErrorClass:     models.ErrClassUnknown,
				ErrorOrigin:    models.OriginGateway,
				StartedAt:      time.Now(),
				EndpointID:     callRC.Billing.EndpointID,
				Pricing:        models.NewAttemptPricing(&callRC.Billing),
				InFlight:       true,
			})
			if a.AttemptID == "" {
				return models.ErrServiceUnavailable("attempt limit reached")
			}
			managedAttemptID = a.AttemptID
			models.MarkDispatched(dispatchCtx)
		}
		hopDispatched = true
		callRC.Billing.LastAddPending = false
		if managedAttemptID != "" {
			clearDispatchedWithoutUsage(callRC)
		}
		ttft.begin()
		var sent dispatchTrace
		s, _, err := targetRP.StreamResponse(sent.trace(dispatchCtx), sendBody)
		unserved = cannotServeResponses(targetRP, err)
		if err != nil {
			if models.BundleFunded(callRC) && sent.sent() && (callerStoppedStream(ctx, false) || sent.unanswered(dispatchCtx, err)) {
				markBundleDispatchedWithoutUsage(callRC)
			}
			if s != nil {
				s.Close()
			}
			err = wrapAttemptTimeout(streamRootCtx, dispatchCtx, err)
			stampProvider(callRC, err, targetProviderID)
			if managedAttemptID != "" {
				var apiErr *models.APIError
				_ = errors.As(err, &apiErr)
				outcome, class, origin := routing.AttemptResult(dispatchCtx, err)
				rejected := isDecisionProviderRejected(apiErr)
				unanswered := sent.isNonChatUnanswered(dispatchCtx, err) || (!rejected && sent.sent() && callerStoppedStream(ctx, false))
				callRC.UpdateAttempt(managedAttemptID, func(a *models.Attempt) {
					a.InFlight = false
					a.LatencyMs = time.Since(a.StartedAt).Milliseconds()
					a.Outcome = outcome
					a.ErrorClass = class
					a.ErrorOrigin = origin
					if apiErr != nil {
						a.StatusCode = cmp.Or(apiErr.UpstreamStatus, apiErr.Status)
					}
					a.ProviderRejected = rejected
					if unanswered {
						a.Unanswered = true
						if hopCred == models.CredentialManaged {
							a.DispatchedWithoutUsage = true
						}
					}
				})
				if unanswered && hopCred == models.CredentialManaged {
					callRC.SetMetadata(usageUnreadableMetadataKey, creditsplugin.UsageDispatchedWithoutUsage)
				}
			}
			return err
		}
		if managedAttemptID != "" {
			callRC.UpdateAttempt(managedAttemptID, func(a *models.Attempt) {
				a.InFlight = false
				a.LatencyMs = time.Since(a.StartedAt).Milliseconds()
				a.Outcome = models.OutcomeSuccess
				a.StatusCode = http.StatusOK
				a.ErrorClass = ""
				a.ErrorOrigin = ""
			})
		}
		stampProvider(callRC, err, targetProviderID)
		if targetProviderID != "" {
			callRC.Provider = targetProviderID
		}
		recordServedBy(callRC, targetRP)
		h.pinPromptCacheProvider(callRC, callRC.Model, callRC.Provider)
		if attemptCancel != nil {
			models.StreamOpened(dispatchCtx)
			restore := attemptIdleTimeout
			if restore <= 0 {
				restore = models.StreamLimitTimeout(ctx)
			}
			if restore > 0 && models.StreamLimitTimeout(dispatchCtx) != restore {
				models.StreamSetTimeout(dispatchCtx, restore)
			}
		}
		if cancelAttemptStream != nil {
			cancelAttemptStream()
		}
		cancelAttemptStream = attemptCancel
		servingTimeout = attemptIdleTimeout
		streamCallCtx = dispatchCtx
		atOnce = background && runsBackgroundAtOnce(targetRP)
		stream = gate.wrap(dispatchCtx, s)
		opened = true
		callRC.IsStream = true
		return nil
	}
	providerCall := func(callCtx context.Context, callRC *models.RequestContext) error {
		if len(pinErr) > 0 && pinErr[0] != nil {
			return refuseContinuation(pinErr[0])
		}
		if err := refuseUnpricedBackground(callRC, background); err != nil {
			return err
		}
		if fo := h.responsesFailover(callCtx, callRC, orgCfg, allowFailover); fo != nil {
			admittedProvider := callRC.Provider
			admittedModel := cmp.Or(callRC.Metadata["managed_model"], callRC.RoutedModel, callRC.Model)
			prevProvider, prevModel := "", ""
			withoutBackground, withoutAPI := map[string]bool{}, map[string]bool{}
			asked, routed := checkedModel(callRC), callRC.RoutedModel
			res, err := h.executeProviderFailover(callCtx, callRC, fo, orgCfg, func(foCtx context.Context, providerID string, p providers.Provider, modelOverride string) error {
				targetRP, ok := p.(providers.ResponsesProvider)
				if background && (!ok || responsesBackgroundUnsupported(providerID, p)) {
					withoutBackground[providerID] = true
					return routing.SkipHop(nil, models.ReasonPolicy)
				}
				if !ok || lacksResponses(p, cmp.Or(modelOverride, callRC.Model)) {
					withoutAPI[providerID] = true
					return routing.SkipHop(nil, models.ReasonPolicy)
				}
				if err := h.uncheckedModelRefusal(foCtx, callRC, p, asked, routed, modelOverride); err != nil {
					return err
				}
				hopModel := cmp.Or(modelOverride, callRC.Metadata["managed_model"], callRC.RoutedModel, callRC.Model)
				// Match chat failoverHops: a first hop on a provider/model other than
				// the admitted one, a failover hop, or a retry after a hold-consuming
				// attempt must reserve additional managed credits before dispatch.
				var kind models.AttemptKind
				needReserveAdd := false
				switch {
				case prevProvider == "":
					kind = models.AttemptPrimary
					needReserveAdd = providerID != admittedProvider || hopModel != admittedModel
				case providerID == prevProvider:
					kind = models.AttemptRetry
					needReserveAdd = hopModel != prevModel || retryConsumesHold(callRC)
				default:
					kind = models.AttemptFailover
					needReserveAdd = true
				}
				if err := h.holdAttemptBudget(foCtx, callRC, kind, providerID, modelOverride); err != nil {
					return err
				}
				if needReserveAdd && credentialType(callRC) == models.CredentialManaged && !h.isOrgOwnedProvider(callRC, providerID, targetRP) {
					if ok, rerr := h.reserveAdd(callRC, providerID, hopModel); !ok || rerr != nil {
						h.recordSkippedHop(callRC, kind, models.ReasonSkippedInsufficientCredits, providerID, hopModel)
						return routing.SkipHop(nil, models.ReasonSkippedInsufficientCredits)
					}
				}
				prevProvider, prevModel = providerID, hopModel
				err := openSingle(foCtx, callRC, kind, targetRP, providerID, modelOverride)
				return passOverUnserved(fo, err, unserved)
			})
			if err != nil {
				err = h.responsesSkippedError(callRC.Model, budgetHopError(callRC, err), withoutBackground, withoutAPI)
				h.recordProviderRateLimitRejection(callRC, err)
				return err
			}
			if res != nil {
				if res.FallbackUsed {
					callRC.Flags.FallbackUsed = true
					callRC.Metadata["original_provider"] = res.OriginalProvider
					callRC.Metadata["fallback_provider"] = res.ProviderID
				}
				if res.StrategyName != "" {
					callRC.Metadata["routing_strategy"] = res.StrategyName
				}
			}
			return nil
		}
		hold, rlErr := h.admitProviderRateLimit(callCtx, callRC, callRC.Provider, h.isOrgOwnedProvider(callRC, callRC.Provider, rp))
		if rlErr != nil {
			h.recordProviderRateLimitRejection(callRC, rlErr)
			return rlErr
		}
		err := openSingle(callCtx, callRC, models.AttemptPrimary, rp, callRC.Provider, "")
		if err != nil {
			hold.Rollback()
			return err
		}
		hold.Attach(callRC)
		return nil
	}

	// A cache hit an output check withheld is refused like a pre-stage block.
	prepareTextInspection(ctx, rc, "responses.create")
	if err := pipelineErr(rc, h.engine.Process(ctx, rc, providerCall)); err != nil {
		postComplete = true
		h.recordAccountPoolOutcome(context.WithoutCancel(ctx), rc, err)
		models.WriteErrorFromError(w, providerFailure(rc, err))
		return
	}

	// Short-circuit check (e.g., cache hit).
	if rc.Flags.ShortCircuited && rc.Response != nil {
		h.setAgentccHeaders(w, rc)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		writeAnswer(ctx, w, rc.Response)
		return
	}

	if stream == nil {
		models.WriteError(w, models.ErrInternal("no stream from provider"))
		return
	}
	if servingTimeout > 0 && models.StreamLimitTimeout(ctx) > servingTimeout {
		models.StreamSetTimeout(ctx, servingTimeout)
	}
	closeStream := closeNativeStreamOnce(stream)
	defer closeStream()

	// A stream that a blocking check on the answer reads is held until the
	// checks have passed the whole answer (heldStream).
	var held *heldStream
	if holdsTheStream(rc) {
		if held = newHeldStream(rc, w, &h.held); held != nil {
			w = held
		}
	}
	flusher, ok := w.(http.Flusher)
	if !ok {
		models.WriteError(w, models.ErrInternal("streaming not supported by server"))
		return
	}
	if atOnce {
		w.Header().Set(backgroundFallbackHeader, "synchronous")
	}
	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "no-cache")
	w.Header().Set("Connection", "keep-alive")
	w.WriteHeader(http.StatusOK)
	flusher.Flush()

	// The text the stream sends, for an output check that reads the answer,
	// and the usage its last event reports, which prices it.
	answer := newSSEAnswer(rc.Flags.AnswerReaders != 0, newResponsesEvents)
	if held != nil {
		answer.holdAll(rc, &h.held)
	}
	usage := responsesStreamUsage{onResponse: func(body []byte) {
		// Kept or not as the client asked (continuation.store), never on the
		// upstream's store echo: some upstreams echo store false on every
		// response.
		h.rememberResponse(body, ownerOrgID, continuation, false, false)
	}}
	// A budgeted key's stream is priced however it ends (CN22c), and any
	// stream that relayed output is priced when it ends without usage: the
	// text its deltas carry is counted for an estimate.
	budgeted := h.keyBudgeted(rc)
	var output responsesStreamOutput

	// Relay the stream one event at a time, each as it arrived
	// (streaming.EventReader, bounded at streaming.MaxEventBytes). An event a
	// read error cut off is never forwarded: run into the error event, it
	// would hide that event from the client's parser. The upstream is read to
	// its end, so its connection is reused.
	//
	// With x-agentcc-include-metadata the terminal event (response.completed,
	// response.incomplete or response.failed) waits for the post-plugins, so
	// it can carry their cost, and what follows it waits behind it. Without
	// the header nothing is held: the stream goes out as the upstream sent it.
	// The request's own provider credentials, removed exactly from every
	// upstream error text the relay passes on.
	providerSecrets := rc.ProviderSecrets()
	wantsMetadata := wantsStreamMetadata(rc)
	errs := newPassedOnErrors(w, flusher, rc)
	defer errs.ended()
	flushes := streaming.NewFlusher(errs, inLine(streamCallCtx, rc, held))
	w, flusher = errs, flushes
	events := streaming.NewEventReader(flushes.Before(stream)).CutShort()
	var terminal *streaming.Event   // the terminal event the metadata waits on
	terminalFailed := false         // it is response.failed
	var afterTerminal waitingEvents // what the upstream sent after it
	sawTerminal := false
	// streamErr is the error the stream ends with, when it stopped before its
	// terminal event: the deadline, or an upstream that cut it.
	var streamErr *models.APIError
	ended := false // the upstream stream ended, rather than a read or a write failing
relay:
	for {
		ev, readErr := events.Next()
		if !keepsAlive(ev) {
			models.StreamStarted(streamCallCtx)
			models.StreamStarted(ctx)
			if len(ev.Raw) > 0 {
				models.StreamActivity(streamCallCtx)
			}
		}
		if readErr != nil && readErr != io.EOF {
			slog.Warn("error reading response stream",
				"request_id", rc.RequestID,
				"error", readErr,
			)
			if !sawTerminal {
				streamErr = responsesStreamEndError(ctx, streamCallCtx, rc, readErr)
			}
			break relay
		}
		if len(ev.Raw) > 0 {
			isTerminal, isFailure := responsesStreamEvent(ev)
			// Relayed, held and read as the upstream sent it, with the
			// credentials in its failure text removed, the request's own
			// provider credentials and every registered value included.
			ev = redactResponsesStreamEvent(ev, isFailure, providerSecrets...)
			ev = h.echoKeptResponseEvent(ev, continuation)
			answer.read(ev)
			usage.Write(ev.Raw)
			ttft.Write(ev.Raw)
			output.Write(ev.Raw)
			if isFailure {
				// Recorded so the request is logged as failed.
				failure := responsesUpstreamStreamError(ev.Data())
				rc.AddError(failure)
				if isTerminal {
					// response.failed has the output so far, so only its error goes out.
					held.failedWith(responsesStreamErrorEvent(rc.RedactAPIErrorForCaller(failure)))
				} else {
					held.failedWith(ev.Raw)
				}
			}
			failed := isFailure || responsesUntypedErrorFrame(ev)
			var send []byte
			switch {
			case terminal != nil:
				if afterTerminal.add(ev.Raw, failed); afterTerminal.size > maxHeldStreamBytes {
					// More than the gateway keeps of a stream: it goes out as it came,
					// without the metadata.
					errs.passOn()
					send = append(terminal.Raw, afterTerminal.bytes(nil)...)
					terminal, afterTerminal = nil, waitingEvents{}
				}
			case isTerminal && wantsMetadata && !sawTerminal:
				heldEvent := ev
				terminal, terminalFailed = &heldEvent, isFailure
			default:
				if failed {
					errs.failed()
				}
				send = ev.Raw
			}
			if len(send) > 0 {
				if _, writeErr := w.Write(send); writeErr != nil {
					slog.Warn("error writing response stream",
						"request_id", rc.RequestID,
						"error", writeErr,
					)
					markShutdownCut(ctx, rc, sawTerminal || isTerminal)
					cancelUpstream()
					break relay
				}
				flushes.Sent(len(send))
			}
			if isTerminal || failed ||
				(!responsesAPIEvent(ev) && !keepsAlive(ev)) {
				sawTerminal = true
			}
		}
		if readErr == io.EOF {
			if sawTerminal {
				ended = true
			} else {
				streamErr = responsesStreamEndError(ctx, streamCallCtx, rc, incompleteStreamError())
			}
			break relay
		}
		// Check for context cancellation.
		if ctx.Err() != nil {
			if !sawTerminal {
				streamErr = responsesStreamEndError(ctx, streamCallCtx, rc, ctx.Err())
			}
			cancelUpstream()
			break relay
		}
	}
	flushes.End()
	if !ended {
		cancelUpstream()
	}
	if streamErr != nil {
		rc.AddError(streamErr)
	}
	holdTail(held, errs.ended())
	if terminal != nil {
		holdTail(held, len(terminal.Raw)+longestCharge+afterTerminal.size)
	}

	// Run post-plugins (cost, logging, etc.) after stream completes, on the
	// usage the stream reported, as a non-streamed response is priced.
	if usage.applyTo(rc) {
		if id := latestAttemptID(rc); id != "" && rc.Response != nil && rc.Response.Usage != nil {
			rc.UpdateAttempt(id, func(a *models.Attempt) {
				if a.Usage == nil {
					a.Usage = rc.Response.Usage
				}
			})
		}
	} else {
		if models.BundleFunded(rc) {
			markBundleDispatchedWithoutUsage(rc)
		}
		orgBYOKFinal := latestAttemptIsOrgBYOK(rc)
		if usage.finalSkipped && paidFromPrepaidCredit(rc) && !orgBYOKFinal {
			// The last event is over the line limit: prepaid credit is
			// charged the hold, never 0.
			h.chargeTheHold(ctx, rc)
			slog.Warn("responses stream's last event is over the line limit its usage is read within; prepaid credit is charged the hold",
				"request_id", rc.RequestID, "model", rc.Model, "line_limit_bytes", maxResponsesUsageLineBytes,
				"prompt_tokens", rc.Response.Usage.PromptTokens, "completion_tokens", rc.Response.Usage.CompletionTokens)
		} else if paidFromPrepaidCredit(rc) && !orgBYOKFinal && (!ended || output.chars == 0 || output.hasHiddenWork() || credentialType(rc) == models.CredentialManaged) {
			// A dispatched prepaid stream that ended without provider-reported
			// usage (mid-stream abort, prefill/reasoning abort before visible
			// text deltas, hidden reasoning/tool/image work, or org-managed
			// prepaid credit) is flagged dispatched_without_usage and settled
			// at its hold — never voided at $0.00.
			markDispatchedWithoutUsage(rc, latestAttemptID(rc))
			markBundleDispatchedWithoutUsage(rc)
			h.chargeTheHoldWithReason(ctx, rc, creditsplugin.UsageDispatchedWithoutUsage)
			slog.Warn("responses stream dispatched without provider usage on prepaid credit; charged at hold",
				"request_id", rc.RequestID, "model", rc.ResolvedModel, "stream_ended", ended,
				"output_chars", output.chars, "hidden_work", output.hasHiddenWork(),
				"prompt_tokens", rc.Response.Usage.PromptTokens, "completion_tokens", rc.Response.Usage.CompletionTokens)
		} else if budgeted || output.hasAnyOutput() {
			// A key with a spend budget is priced on an estimate (CN22c
			// R-CN22c-1), or dropping each stream before its usage would
			// spend past the budget. Any other stream that relayed output is
			// too: the provider bills the output it generated, though the
			// stream was cut before its last event reported it.
			estimateBudgetedResponsesStream(ctx, rc, &output)
			rc.Response.Usage.ServiceTier = usage.namedTier()
			slog.Warn("responses stream reported no usage the gateway could read; it is priced on an estimate",
				"request_id", rc.RequestID, "model", rc.ResolvedModel, "stream_ended", ended,
				"budgeted", budgeted, "line_over_limit", usage.skipped, "last_event_over_limit", usage.finalSkipped,
				"prompt_tokens", rc.Response.Usage.PromptTokens, "completion_tokens", rc.Response.Usage.CompletionTokens)
		} else {
			slog.Warn("responses stream relayed no output and reported no usage the gateway could read; it is not priced",
				"request_id", rc.RequestID, "model", rc.ResolvedModel, "stream_ended", ended,
				"line_over_limit", usage.skipped, "last_event_over_limit", usage.finalSkipped)
		}
	}
	answer.giveTo(checksContext(ctx, held, false), rc)
	held.beforeChecks(rc, answer.complete())
	// Keep post-plugin settlement alive after a client leaves, including when
	// this answer is not held. Held answers also finish their blocking checks.
	if ctx.Err() != nil {
		if !ended {
			markClientCancelled(ctx, rc)
		}
		ctx = context.WithoutCancel(ctx)
	}
	closeStream()
	nativeReason := capbudget.NativeAborted
	if ended {
		nativeReason = capbudget.NativeCompleted
	}
	h.endNativeAttempt(nativeAttempt, nativeReason)
	postComplete = true
	h.engine.RunPostPlugins(checksContext(ctx, held, false), rc)
	h.afterNativeBilling(context.WithoutCancel(ctx), rc)
	var outcomeErr error
	if len(rc.Errors) > 0 {
		outcomeErr = rc.Errors[len(rc.Errors)-1]
	}
	h.recordAccountPoolOutcome(context.WithoutCancel(ctx), rc, outcomeErr)
	// Only publish a successful terminal response after output checks pass.
	// rememberResponse also enforces the client's storage opt-out (not the
	// upstream's store echo, as for non-streamed responses) and keeps the same
	// tenant and upstream binding as non-streamed responses. The answer is whole
	// with that event: a client that leaves then can still read it.
	if usage.completed && !usage.finalSkipped && pipelineErr(rc, nil) == nil {
		h.rememberResponse(usage.response, ownerOrgID, continuation, true, false)
	}
	errs.settled(rc)
	held.chargeFailure(rc)
	if terminal != nil {
		// The terminal event the metadata waited on, now that the
		// post-plugins have priced the stream, then what followed it.
		last := responsesWithStreamMetadata(*terminal, responsesStreamMetadata(rc))
		if terminalFailed {
			last = settledError(rc, last)
		}
		if _, err := w.Write(append(last, afterTerminal.settled(rc)...)); err != nil {
			slog.Warn("error writing response stream",
				"request_id", rc.RequestID,
				"error", err,
			)
		} else {
			flusher.Flush()
		}
	}
	redactEvent := func(apiErr *models.APIError) []byte {
		return responsesStreamErrorEvent(brokenStream(rc, rc.RedactAPIErrorForCaller(apiErr)))
	}
	switch {
	case ended:
		endStream(w, flusher, held, rc, redactEvent)
	case streamErr != nil:
		// Cut at the deadline or by the upstream: the error event tells the
		// client, never an end that reads as finished.
		endFailedResponsesStream(w, flusher, held, rc, streamErr)
	default:
		settleHeldStream(held, rc, redactEvent)
	}
}

// responsesStreamErrorEvent is apiErr as a Responses API stream's error
// event: event "error", data with the fields of OpenAI's error event
// ({"type":"error","code","message","param"}) plus an error object. The
// object is what makes the OpenAI SDKs raise; without it they hand the event
// to code that may read only text deltas, and the failure goes unseen.
func responsesStreamErrorEvent(apiErr *models.APIError) []byte {
	// The message, type and code can be the provider's text, and lose every
	// registered value and URL credential, as models.WriteError's do; so do
	// the metadata's strings (models.RedactErrorMetadata), as WriteError's do.
	msg := models.RedactForCaller(apiErr.Message)
	errType, code := models.RedactForCaller(apiErr.Type), models.RedactForCaller(apiErr.Code)
	data, _ := json.Marshal(struct {
		Type    string             `json:"type"`
		Code    string             `json:"code"`
		Message string             `json:"message"`
		Param   *string            `json:"param"`
		Error   models.ErrorDetail `json:"error"`
	}{
		Type:    "error",
		Code:    code,
		Message: msg,
		Param:   apiErr.Param,
		Error: models.ErrorDetail{
			Message:  msg,
			Type:     errType,
			Param:    apiErr.Param,
			Code:     code,
			Metadata: models.RedactErrorMetadata(apiErr.Metadata),
		},
	})
	return []byte("event: error\ndata: " + string(data) + "\n\n")
}

// GetResponse handles GET /v1/responses/{id}.
func (h *Handlers) GetResponse(w http.ResponseWriter, r *http.Request) {
	if h.responsesStore == nil {
		models.WriteError(w, &models.APIError{
			Status:  http.StatusNotImplemented,
			Type:    models.ErrTypeServer,
			Code:    "not_configured",
			Message: "Response storage is not configured",
		})
		return
	}

	responseID := r.URL.Query().Get("id")
	if responseID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_id", "response id is required"))
		return
	}

	orgID, ok := h.callerOrgID(w, r)
	if !ok {
		return
	}
	// Another org's response answers 404, the same as a missing one.
	stored, err := h.responsesStore.GetErr(responseID, orgID)
	if errors.Is(err, statedir.ErrDamaged) {
		models.WriteError(w, damagedAPIError("response_damaged", "This stored response is damaged on the gateway's disk", err))
		return
	}
	if err != nil {
		writeStoreUnavailable(w, "responses", err)
		return
	}
	if stored == nil {
		models.WriteError(w, models.ErrNotFound("response_not_found", "Response not found"))
		return
	}

	refresh, refusal := h.storedRefresh(r.Context(), stored)
	if refusal != nil {
		models.WriteError(w, refusal)
		return
	}
	if refresh != nil {
		// Ownership is checked before contacting the origin. Its HTTP client
		// and the incoming request context bound this single poll.
		body, err := refresh(r.Context())
		if err != nil {
			models.WriteErrorFromError(w, err)
			return
		}
		var updated struct {
			ID     string `json:"id"`
			Status string `json:"status"`
		}
		if answer.Unmarshal(r.Context(), body, &updated) != nil || updated.ID != responseID {
			models.WriteError(w, models.ErrUpstreamProvider(http.StatusBadGateway, "Invalid background response from provider"))
			return
		}
		pending := false
		switch updated.Status {
		case "queued", "in_progress":
			pending = true
		case "completed", "failed", "incomplete", "cancelled":
		default:
			models.WriteError(w, models.ErrUpstreamProvider(http.StatusBadGateway, "Invalid background response status from provider"))
			return
		}
		// A terminal answer is stored and served only after the output checks
		// in force for this caller pass it; a refused answer is not stored, so
		// a later GET refreshes and checks it again. The provider charged for a
		// refused answer too, so the cost is booked first.
		if !pending {
			if err := h.bookBackgroundAnswer(r.Context(), stored, body); err != nil {
				writeStoreUnavailable(w, "responses", err)
				return
			}
			if apiErr := h.checkRefreshedAnswer(r, orgID, body); apiErr != nil {
				models.WriteError(w, apiErr)
				return
			}
		}
		stored, err = h.responsesStore.UpdateErr(stored, body, pending)
		if err != nil {
			writeStoreUnavailable(w, "responses", err)
			return
		}
		if stored == nil || len(stored.Body) == 0 {
			models.WriteError(w, models.ErrNotFound("response_not_found", "Response not found"))
			return
		}
	}

	// Redacted as it is read, so a response stored before its error was
	// redacted (or refreshed from the origin) never returns a credential.
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	body := stored.Body
	answerInTurn(r.Context(), body, func() { body = redactResponsesBody(body) })
	w.Write(body)
}

// checkRefreshedAnswer runs the output checks on body, a background
// response's answer that GET refreshed to a terminal status, before it is
// stored or served. The create path cannot run them (the answer arrives
// later, so CreateResponse refuses a background request while a check on
// the answer would block it); the answer first passes the gateway here, and
// the checks in force for this caller now apply. Only the auth plugin's
// request stage, which writes the key whose policy the checks read, and the
// guardrail plugin's response stage run: nothing is priced, logged or
// counted again. A check that blocks the answer returns the create path's
// refusal (403 content_blocked); an answer no check can read is refused
// while a check on the answer would block it (403 answer_unavailable). Nil
// means the answer may be stored and served.
func (h *Handlers) checkRefreshedAnswer(r *http.Request, orgID string, body []byte) *models.APIError {
	rc := models.AcquireRequestContext()
	r = r.WithContext(models.WithUpstreamHeaderObserver(r.Context(), rc.RecordUpstreamHeaders))
	defer rc.Release()
	rc.RequestID = models.GetRequestID(r.Context())
	rc.EndpointType = "responses"
	rc.Metadata["client_ip"] = middleware.ClientIP(r)
	if orgID != "" {
		rc.Metadata["org_id"] = orgID
	}
	setAuthMetadataFromRequest(rc, r)
	readGuardrailPolicyHeader(rc, r)
	prepareOutputOnlyInspection(r.Context(), rc, "responses.get", "stored response retrieval has no prompt input")
	if apiErr := h.engine.RunRequestPlugins(r.Context(), rc, "auth"); apiErr != nil {
		return apiErr
	}
	var answer *models.ChatCompletionResponse
	var err error
	answerInTurn(r.Context(), body, func() { answer, err = openai.ResponsesAnswer(body) })
	if err == nil {
		rc.Response = answer
		inspectOutput(r.Context(), rc)
	} else {
		rc.Response = &models.ChatCompletionResponse{}
		markAnswerUnreadable(rc)
	}
	return h.engine.RunResponsePlugins(r.Context(), rc, "guardrails")
}

// DeleteResponse handles DELETE /v1/responses/{id}.
func (h *Handlers) DeleteResponse(w http.ResponseWriter, r *http.Request) {
	if h.responsesStore == nil {
		models.WriteError(w, &models.APIError{
			Status:  http.StatusNotImplemented,
			Type:    models.ErrTypeServer,
			Code:    "not_configured",
			Message: "Response storage is not configured",
		})
		return
	}

	responseID := r.URL.Query().Get("id")
	if responseID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_id", "response id is required"))
		return
	}

	orgID, ok := h.callerOrgID(w, r)
	if !ok {
		return
	}
	// Another org's response answers 404, the same as a missing one.
	deleted, err := h.responsesStore.DeleteErr(responseID, orgID)
	if err != nil {
		writeStoreUnavailable(w, "responses", err)
		return
	}
	if !deleted {
		models.WriteError(w, models.ErrNotFound("response_not_found", "Response not found"))
		return
	}

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(map[string]interface{}{
		"id":      responseID,
		"deleted": true,
	})
}

func latestAttemptID(rc *models.RequestContext) string {
	if rc == nil {
		return ""
	}
	attempts := rc.AttemptsSnapshot()
	for i := len(attempts) - 1; i >= 0; i-- {
		if attempts[i].AttemptID != "" {
			return attempts[i].AttemptID
		}
	}
	return ""
}

// isManagedResponsesNoTrainingPinTarget reports whether a managed native
// /v1/responses attempt targets a gateway wire contract that honors
// providerOptions.gateway.disallowPromptTraining. It checks the actual hop p
// first and only falls back to targetProviderID/rc.Provider when p is nil.
func (h *Handlers) isManagedResponsesNoTrainingPinTarget(rc *models.RequestContext, targetProviderID string, p providers.Provider) bool {
	var hopID string
	if p != nil {
		if o, ok := p.(interface{ IsOpenRouter() bool }); ok && o.IsOpenRouter() {
			return false
		}
		if v, ok := p.(interface{ IsVercelAPI() bool }); ok && v.IsVercelAPI() {
			return true
		}
		hopID = p.ID()
	}
	if hopID == "" {
		hopID = targetProviderID
	}
	if hopID == "" && rc != nil {
		hopID = rc.Provider
	}
	if hopID == "" {
		return false
	}
	if h.registry != nil {
		for _, mp := range h.registry.ManagedProviders() {
			if config.IsVercel(mp.Type) && mp.ID == hopID {
				return true
			}
		}
	}
	if h.catalog != nil {
		if cat := h.catalog.Load(); cat != nil {
			for _, snap := range cat.Snapshots() {
				if snap.CatalogSource == catalog.SourceVercel && snap.ProviderID == hopID {
					return true
				}
			}
		}
	}
	return false
}

// latestAttemptIsOrgBYOK reports whether a managed request's latest dispatched
// attempt ran on the org's own BYOK provider override. Prevents a BYOK failover
// hop from being charged against managed credits without affecting managed API
// key (prepaid platform key) streams.
func latestAttemptIsOrgBYOK(rc *models.RequestContext) bool {
	if rc == nil || credentialType(rc) != models.CredentialManaged {
		return false
	}
	attempts := rc.AttemptsSnapshot()
	for i := len(attempts) - 1; i >= 0; i-- {
		if attempts[i].NeverSent() {
			continue
		}
		return attempts[i].CredentialType == models.CredentialBYOK
	}
	return false
}

// isManagedResponsesOpenRouterTarget reports whether a managed native
// /v1/responses attempt targets an OpenRouter-compatible managed provider that
// honors OpenRouter's provider routing object (data_collection, zdr, only,
// order, allow_fallbacks) and usage.include=true.
func (h *Handlers) isManagedResponsesOpenRouterTarget(rc *models.RequestContext, targetProviderID string, p providers.Provider) bool {
	var hopID string
	if p != nil {
		if o, ok := p.(interface{ IsOpenRouter() bool }); ok && o.IsOpenRouter() {
			return true
		}
		if v, ok := p.(interface{ IsVercelAPI() bool }); ok && v.IsVercelAPI() {
			return false
		}
		hopID = p.ID()
	}
	if hopID == "" {
		hopID = targetProviderID
	}
	if hopID == "" && rc != nil {
		hopID = rc.Provider
	}
	if hopID == "" {
		return false
	}
	if h.registry != nil {
		for _, mp := range h.registry.ManagedProviders() {
			if mp.Type == openRouterType && mp.ID == hopID {
				return true
			}
		}
	}
	if h.catalog != nil {
		if cat := h.catalog.Load(); cat != nil {
			for _, snap := range cat.Snapshots() {
				if snap.CatalogSource == catalog.SourceOpenRouter && snap.ProviderID == hopID {
					return true
				}
			}
		}
	}
	return false
}

// responsesWireBodyForAttempt derives the per-hop native /v1/responses body
// without mutating the shared request body across failover hops:
//   - Non-managed (BYOK / platform / pool) callers keep their body intact.
//   - Org-owned BYOK failover hops strip gateway-injected pins.
//   - Managed hops enforce the reserved max_output_tokens ceiling,
//     pin disallowPromptTraining on Vercel hops when data_collection != allow,
//     and pin OpenRouter's provider object + usage.include on OpenRouter hops,
//     stripping vendor-specific controls on all other hops.
func (h *Handlers) responsesWireBodyForAttempt(rc *models.RequestContext, targetProviderID string, targetRP providers.ResponsesProvider, baseBody []byte) ([]byte, error) {
	// Non-managed (BYOK / platform / pool) callers keep their request body intact,
	// including any caller-supplied providerOptions.
	if credentialType(rc) != models.CredentialManaged {
		return baseBody, nil
	}
	if h.isOrgOwnedProvider(rc, targetProviderID, targetRP) {
		return stripManagedResponsesNoTrainingPin(baseBody)
	}
	var p providers.Provider
	if prov, ok := targetRP.(providers.Provider); ok {
		p = prov
	}
	isVercel := h.isManagedResponsesNoTrainingPinTarget(rc, targetProviderID, p)
	isOpenRouter := !isVercel && h.isManagedResponsesOpenRouterTarget(rc, targetProviderID, p)
	outputLimit := rc.Billing.OutputLimit

	needObj := outputLimit > 0 ||
		(isVercel && rc.Routing.Effective.DataCollection != "allow") ||
		isOpenRouter ||
		bytes.Contains(baseBody, []byte("providerOptions"))
	if !needObj {
		return baseBody, nil
	}
	var obj map[string]json.RawMessage
	if err := json.Unmarshal(baseBody, &obj); err != nil {
		return nil, err
	}
	if obj == nil {
		obj = make(map[string]json.RawMessage, 2)
	}
	// Enforce reserved output token ceiling so omitted/oversized
	// max_output_tokens cannot generate beyond the held amount.
	if outputLimit > 0 {
		clamp := true
		if raw, exists := obj["max_output_tokens"]; exists {
			var cur int
			if json.Unmarshal(raw, &cur) == nil && cur > 0 && cur <= outputLimit {
				clamp = false
			}
		}
		if clamp {
			obj["max_output_tokens"] = json.RawMessage(strconv.Itoa(outputLimit))
		}
	}
	switch {
	case isVercel && rc.Routing.Effective.DataCollection != "allow":
		delete(obj, "provider")
		obj["providerOptions"] = json.RawMessage(`{"gateway":{"disallowPromptTraining":true}}`)
	case isOpenRouter:
		delete(obj, "providerOptions")
		if rawProv, err := json.Marshal(openai.ManagedProviderObject(rc.Billing.EndpointSet, rc.Routing.Effective, false)); err == nil {
			obj["provider"] = rawProv
		}
		obj["usage"] = json.RawMessage(`{"include":true}`)
	default:
		delete(obj, "providerOptions")
	}
	return json.Marshal(obj)
}

// stripManagedResponsesNoTrainingPin removes providerOptions when present so
// non-Vercel / BYOK failover hops never receive a leaked pin.
func stripManagedResponsesNoTrainingPin(body []byte) ([]byte, error) {
	if !bytes.Contains(body, []byte("providerOptions")) {
		return body, nil
	}
	var obj map[string]json.RawMessage
	if err := json.Unmarshal(body, &obj); err != nil {
		return body, nil
	}
	if _, ok := obj["providerOptions"]; !ok {
		return body, nil
	}
	delete(obj, "providerOptions")
	return json.Marshal(obj)
}
