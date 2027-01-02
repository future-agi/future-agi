package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"slices"
	"strconv"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/anthropicfmt"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/genaifmt"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/modeldb/orgdb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	capbudget "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	anthropicprov "github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
	"github.com/futureagi/agentcc-gateway/internal/requestview"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/futureagi/agentcc-gateway/internal/toolview"
	"github.com/futureagi/agentcc-gateway/internal/translation"
	anthropictrans "github.com/futureagi/agentcc-gateway/internal/translation/anthropic"
)

// copyAnthropicCallerHeaders preserves client identity and SDK telemetry when
// a native request is forwarded to an Anthropic OAuth provider.
func copyAnthropicCallerHeaders(dst map[string]string, src http.Header) {
	for key, values := range src {
		lower := strings.ToLower(key)
		if lower != "anthropic-version" && lower != "anthropic-beta" &&
			lower != "anthropic-dangerous-direct-browser-access" &&
			lower != "user-agent" && lower != "x-app" &&
			lower != "x-claude-code-session-id" && !strings.HasPrefix(lower, "x-stainless-") {
			continue
		}
		if len(values) > 0 && values[0] != "" {
			dst[lower] = values[0]
		}
	}
}

// MappingRestorer is satisfied by translators that can restore truncated tool
// names when converting a response back to native format.  We type-assert to
// this interface when the canonical request carries a tool_name_mapping in its
// Extra; the plain ResponseFromCanonical is used otherwise.  This keeps the
// concept out of the generic InboundTranslator interface.
type MappingRestorer interface {
	ResponseFromCanonicalWithMapping(
		resp *models.ChatCompletionResponse,
		toolNameMapping map[string]string,
	) ([]byte, error)
}

// AnthropicMessages handles POST /v1/messages — native Anthropic Messages API pass-through.
func (h *Handlers) AnthropicMessages(w http.ResponseWriter, r *http.Request) {
	rc := models.AcquireRequestContext()
	defer rc.Release()
	defer rc.RunFinalizers()
	defer h.releaseAccountPoolReservation(rc)
	w, finishIdempotency := h.captureIdempotency(w, r, rc)
	defer finishIdempotency()
	w = saysCharge(w, rc)

	rc.RequestID = models.GetRequestID(r.Context())
	rc.TraceID = w.Header().Get("x-agentcc-trace-id")
	rc.EndpointType = "anthropic_messages"
	rc.RequestHeaders = cloneRequestHeaders(r)
	body, err := takeBody(r, h.maxBodySize)
	if err != nil {
		slog.Warn("failed to read anthropic request body", "request_id", rc.RequestID,
			"content_length", r.ContentLength, "error", err)
		anthropicfmt.WriteAPIError(w, bodyReadRefusal(err, "read_error", "Failed to read request body"))
		return
	}
	if int64(len(body)) > h.maxBodySize {
		anthropicfmt.WriteError(w, http.StatusRequestEntityTooLarge, "invalid_request_error",
			fmt.Sprintf("Request body exceeds maximum size of %d bytes", h.maxBodySize))
		return
	}

	if err := genaifmt.CheckUniqueKeys(body); err != nil {
		anthropicfmt.WriteAPIError(w, genaiBodyRefusal(err))
		return
	}

	// Extract minimal fields.
	model, isStream, hasMaxTokens, parseErr := anthropicfmt.ExtractMinimalRequest(body)
	if parseErr != nil {
		anthropicfmt.WriteError(w, http.StatusBadRequest, "invalid_request_error", "Invalid JSON: "+models.DescribeJSONError(parseErr))
		return
	}
	if model == "" {
		anthropicfmt.WriteError(w, http.StatusBadRequest, "invalid_request_error", "model is required")
		return
	}
	if !hasMaxTokens {
		anthropicfmt.WriteError(w, http.StatusBadRequest, "invalid_request_error", "max_tokens is required")
		return
	}

	rc.Model = model
	rc.IsStream = isStream
	rc.Metadata["client_ip"] = middleware.ClientIP(r)

	// Extract headers.
	setAuthMetadataFromRequest(rc, r)
	if !peekDelegatedKey(r.Context(), rc) {
		h.peekKeyOrgID(rc)
	}
	if rc.InternalService != nil && h.idempotencyBegin(w, r, rc, body) {
		return
	}
	readGuardrailPolicyHeader(rc, r)
	applyCacheHeaders(rc, r)
	retryOverrides, apiErr := routing.ParseRetryOverrides(r.Header)
	if apiErr != nil {
		writeAnthropicErrorFromError(w, apiErr)
		return
	}
	timeout := h.resolveTimeout(rc, r)
	ctx, cancel := withRequestTimeout(routing.WithRetryOverrides(r.Context(), retryOverrides), r, timeout, isStream)
	ctx = models.WithUpstreamHeaderObserver(ctx, rc.RecordUpstreamHeaders)
	defer cancel()

	// Model-bundle admission for /v1/messages (Claude Code): runs the exact same
	// shared-pool quota, multimodal, ZDR, and dual-mode OSS target selection engine
	// as /v1/chat/completions.
	var bundleOSSTargets []routing.OSSTarget
	if updatedBody, ossTargets, bErr := h.admitBundleAnthropicRequest(ctx, r, rc, body); bErr != nil {
		applyBundleResponseHeaders(w.Header(), rc)
		writeAnthropicErrorFromError(w, h.routeRefusal(ctx, rc, bErr))
		return
	} else {
		body = updatedBody
		model = rc.Model
		bundleOSSTargets = ossTargets
		if len(bundleOSSTargets) > 0 {
			ctx = withBundleOSSTargets(ctx, bundleOSSTargets)
		}
	}

	// An accepted native-only restriction binds before selection. Unrestricted
	// Messages still chooses between canonical and native execution as before.
	if h.nativeCaps != nil && rc.Routing.ComputerUse.Required {
		h.peekKeyOrgID(rc)
		_, cfg := h.resolveOrgConfig(rc)
		if refusal := h.bindNativeEntry(r, rc, cfg, models.NativeMessages); refusal != nil {
			writeAnthropicErrorFromError(w, refusal)
			return
		}
	}
	var provider providers.Provider
	var orgCfg *tenant.OrgConfig
	var unreadable string
	if len(bundleOSSTargets) > 0 {
		orgID, resolvedOrgCfg := h.resolveOrgConfig(rc)
		if orgID != "" {
			rc.Metadata["org_id"] = orgID
		}
		orgCfg = resolvedOrgCfg
		rc.Request = &models.ChatCompletionRequest{Model: rc.Model}
		provider, err = h.resolveBundleOSSProvider(rc, bundleOSSTargets)
	} else {
		provider, orgCfg, unreadable, err = h.resolveAnthropicRoute(ctx, r, rc, body)
	}
	if err != nil {
		writeAnthropicErrorFromError(w, h.routeRefusal(ctx, rc, err))
		return
	}
	if reqCfg := models.RequestConfigFromContext(r.Context()); reqCfg != nil && reqCfg.Retry != nil {
		retryOverrides = mergeConfigRetryOverrides(r.Context(), retryOverrides, orgCfg)
		ctx = routing.WithRetryOverrides(ctx, retryOverrides)
	}
	upstreamModel := rc.Request.Model

	// Build Anthropic-specific headers to forward.
	anthropicHeaders := make(map[string]string)
	copyAnthropicCallerHeaders(anthropicHeaders, r.Header)

	// Credit-funded requests always take canonical execution, including its
	// allowlist and cost reporting. A BYOK primary can also fall back to
	// credits, so refuse unsupported routing controls on EVERY canonical
	// path before translation drops them and before any attempt or hold.
	// Only lossless native pass-through may forward those fields unchanged.
	managed := credentialType(rc) == models.CredentialManaged
	ap, native := provider.(providers.AnthropicNativeProvider)
	routed := h.messagesRoutingChain(rc, orgCfg)
	// A routed request goes through the translation, which can take it to any
	// provider. One that the translation cannot carry stays as it is written: the
	// retries, the failover and the fallbacks run around the pass-through
	// (messagesChain), over the providers that speak the Messages API. So does one
	// whose only chain is that of the model without its provider: it is not
	// translated for it (messagesRoutingChain). An organization's maximum for a call
	// would refuse it then (below), so it goes out alone there.
	plainChain := !routed && h.onlyPlainFallbackPlan(rc, rc.FallbackRoute()) && orgCfg.ManagedPolicy().MaxCallCostUSD == nil
	passedChain := native && !managed && !rc.Routing.ComputerUse.Required &&
		(plainChain || routed && messagesNeedsPassThrough(body, anthropicHeaders))
	nativePassThrough := native && !managed && (models.BundleFunded(rc) || !routed) || passedChain
	if rc.Routing.ComputerUse.Required && models.BundleFunded(rc) {
		writeAnthropicErrorFromError(w, computerUseUnavailable())
		return
	}
	if routed || passedChain || !nativePassThrough {
		// As on chat, a short timeout of the first model ends its attempt only
		// (withModelAttemptTimeout), and the request keeps time for retries,
		// provider failover, and fallback models. A single pass-through call
		// keeps the short one.
		if outer := h.resolveOuterTimeoutFor(r, rc, orgCfg, retryOverrides, timeout, isStream); outer > timeout {
			if isStream {
				models.StreamSetTimeout(ctx, outer)
			} else {
				var cancelOuter context.CancelFunc
				ctx, cancelOuter = withRequestTimeout(routing.WithRetryOverrides(r.Context(), retryOverrides), r, outer, false)
				ctx = models.WithUpstreamHeaderObserver(ctx, rc.RecordUpstreamHeaders)
				defer cancelOuter()
			}
		}
	}
	if !nativePassThrough {
		if rc.Routing.ComputerUse.Required {
			writeAnthropicErrorFromError(w, computerUseUnavailable())
			return
		}
		if apiErr := h.managedMessagesRouting(rc, body); apiErr != nil {
			writeAnthropicErrorFromError(w, apiErr)
			return
		}
	}

	// Fast path: provider natively speaks Anthropic. The body reaches it as
	// written, so it names the id the org registered when the org's own
	// provider took the request under it (passThroughModel).
	if nativePassThrough {
		// A per-call cost limit cannot be fitted to bytes sent as written:
		// refuse it before dispatch rather than serve past it.
		refusal := h.messagesCallCap(ctx, r, rc, body, orgCfg, true)
		if refusal == nil && passedChain && orgCfg.ManagedPolicy().MaxCallCostUSD != nil {
			// The translated road keeps the organization's own maximum.
			refusal = capbudget.CapUnenforceable("Your organization sets a maximum cost for a call (managed_models.max_call_cost_usd). " +
				"It cannot be enforced on this request, which goes out as it is written because of its beta headers or native fields. " +
				"Send a plain Messages request, or use /v1/chat/completions.")
		}
		if refusal != nil {
			writeAnthropicErrorFromError(w, h.routeRefusal(ctx, rc, refusal))
			return
		}
		if sent := passThroughModel(rc, upstreamModel); rc.Metadata["model_alias"] != "" || sent != model {
			body, err = rewriteRequestModel(body, sent)
			if err != nil {
				anthropicfmt.WriteError(w, http.StatusBadRequest, "invalid_request_error", "Invalid JSON: "+models.DescribeJSONError(err))
				return
			}
		}
		// rc.Request is left nil past the eligibility judgement below, as it
		// is on the genai path. A carrier with empty Messages would hash to
		// the same cache key for every prompt (BuildCacheKey marshals
		// Messages), and the response stored against it holds usage only —
		// so a later request would be served a content-less 200.
		// Request-shaped plugins skip on nil. The guardrail checks on the
		// request read the body the provider gets, in the chat shape, from
		// rc.PassThrough, and a check's rewrite of it (a remediation) is
		// written into the body sent.
		passThrough := toolview.Anthropic(body)
		rc.PassThrough = passThrough
		rc.Request = nil
		// The view is made from the bytes that passThrough holds now: a check's rewrite
		// of the body does not change them. A chain compares each attempt with it. For one
		// call it is made here too when a check or a key policy is expected to read
		// it, and else by the first one that does.
		asSent := passThrough.SharedBody()
		setView := func() { selectMessages(rc, asSent) }
		if passedChain || h.selectedRequestIsRead(r, rc) {
			setView()
		} else {
			rc.MakeSelectedGuardrailRequest(setView)
		}
		if !rc.Routing.ComputerUse.Required {
			if refusal := h.bindNativeEntry(r, rc, orgCfg, models.NativeMessages); refusal != nil {
				writeAnthropicErrorFromError(w, refusal)
				return
			}
		}
		if refusal := h.attachNativeEntry(ctx, rc, orgCfg, passThrough, provider, anthropicHeaders, passThroughModel(rc, upstreamModel)); refusal != nil {
			writeAnthropicErrorFromError(w, refusal)
			return
		}

		var chain *messagesChain
		if passedChain {
			chain = &messagesChain{h: h, orgCfg: orgCfg, provider: provider, model: upstreamModel, req: passThrough, headers: anthropicHeaders}
		}
		if isStream {
			if chain == nil {
				ctx = h.withExplicitStreamModelTimeoutFor(ctx, rc, orgCfg, rc.Model, upstreamModel)
			}
			h.handleAnthropicStream(ctx, w, rc, ap, passThrough, anthropicHeaders, chain)
		} else {
			h.handleAnthropicNonStream(ctx, w, rc, ap, passThrough, anthropicHeaders, chain)
		}
		return
	}

	// Unlike native pass-through, a routed canonical request must be fully
	// readable; otherwise routing/translation could silently lose its input.
	if unreadable != "" {
		refusal := models.ErrBadRequest("invalid_request", unreadable)
		if ctx.Err() != nil { // the request ran out of time, not a bad body
			refusal = models.ErrEndedBeforeCall(ctx)
		}
		writeAnthropicErrorFromError(w, refusal)
		return
	}

	// The provider of a message thread keeps the conversation, and a later turn
	// brings only its new messages. No other API than Anthropic's own does that.
	if messagesThreaded(body) {
		anthropicfmt.WriteThreadUnsupported(w, fmt.Sprintf(
			"thread: the model %q is not served over the Anthropic Messages API here, so there is no thread for it. Send the full conversation without `thread`.", rc.Model))
		return
	}

	// Every canonical route extracts only text from nested tool results. Refuse
	// incompatible content before translation, pipeline credit holds or attempts,
	// regardless of the primary provider, funding source or fallback config.
	if err := messagesToolResultTranslationError(body); err != nil {
		writeAnthropicErrorFromError(w, err)
		return
	}

	// Translation path: provider speaks OpenAI-canonical internally.
	translator, ok := translation.InboundFor("anthropic")
	if !ok {
		// Should never happen — init() registers it.
		anthropicfmt.WriteError(w, http.StatusInternalServerError, "api_error", "anthropic translator not registered")
		return
	}

	canonicalReq, drops, err := translator.RequestToCanonical(body)
	if err != nil {
		status, errBody, ct := translator.ErrorFromCanonical(&models.APIError{
			Status:  http.StatusBadRequest,
			Type:    models.ErrTypeInvalidRequest,
			Message: err.Error(),
		})
		w.Header().Set("Content-Type", ct)
		w.WriteHeader(status)
		w.Write(errBody)
		return
	}
	canonicalReq.TranslatedFrom = "anthropic"
	h.tellsFirstForm(ctx, rc)
	canonicalReq.Model = upstreamModel
	canonicalReq.Stream = isStream
	drops, intent := anthropictrans.SettleMessagesThinking(body, upstreamModel, canonicalReq, drops)
	if anthropictrans.IsGemini3TextModel(upstreamModel) && !sameUnprefixedModel(upstreamModel, rc.Model) {
		intent.DirectOffModel = upstreamModel
	}
	if orgGemini3ReasoningOff(orgCfg, rc.Provider, upstreamModel, true, rc.RoutedModel, rc.Model) {
		setReasoningEffort(canonicalReq, "")
	}
	rc.MessagesThinkingIntent = intent
	if effort := anthropictrans.MessagesEffort(body); effort != "" {
		rc.Metadata["messages_effort"] = effort
	}
	drops = append(drops, anthropictrans.LeaveOutServerTools(body, canonicalReq)...)
	drops = append(drops, messagesLeftOut(body)...)
	rc.TranslationDrops = drops
	if joined := rc.SetRouteDrops(nil); joined != "" {
		w.Header().Set("x-agentcc-translation-drops", joined)
	}

	// Every routed request is judged by the eligibility engine as chat's
	// route is (resolveRoute), on the translated request, whoever's key it
	// goes out on: the key's ACL, the org's provider lock and data policy,
	// the model's catalogue state and the request's tools, and for a Future
	// AGI request the org's managed allow and deny lists and the
	// billing-mode restriction. Its verdict gives the attempt the endpoint
	// set and the effective data policy the upstream is pinned to.
	rc.Request = canonicalReq
	// The route is chosen: fix the identity the request's fallback plan is
	// judged for and dispatched on (fallback_plan.go).
	h.fixFallbackRoute(rc)
	if v := h.checkEligibility(rc, orgCfg, rc.Provider, upstreamModel, provider); v != nil {
		writeAnthropicErrorFromError(w, h.routeRefusal(ctx, rc, v.apiError()))
		return
	}
	// The per-call cost limit, fitted as chat fits it, on the priced route and
	// before the pipeline holds credits or any attempt is made.
	h.tellsTools(rc)
	if refusal := h.messagesCallCap(ctx, r, rc, body, orgCfg, false); refusal != nil {
		writeAnthropicErrorFromError(w, h.routeRefusal(ctx, rc, refusal))
		return
	}

	if isStream {
		h.handleAnthropicStreamViaCanonical(ctx, w, rc, provider, translator, canonicalReq, orgCfg)
	} else {
		h.handleAnthropicNonStreamViaCanonical(ctx, w, rc, provider, translator, canonicalReq, orgCfg)
	}
}

// AnthropicCountTokens handles POST /v1/messages/count_tokens — native Anthropic count_tokens pass-through.
func (h *Handlers) AnthropicCountTokens(w http.ResponseWriter, r *http.Request) {
	rc := models.AcquireRequestContext()
	defer rc.Release()
	// A connected account with a limit is selected with an open reservation. A count
	// records no use, so it is dropped here.
	defer h.releaseAccountPoolReservation(rc)

	rc.RequestID = models.GetRequestID(r.Context())
	rc.TraceID = w.Header().Get("x-agentcc-trace-id")
	rc.EndpointType = "anthropic_count_tokens"
	rc.RequestHeaders = cloneRequestHeaders(r)
	body, err := takeBody(r, h.maxBodySize)
	if err != nil {
		slog.Warn("failed to read anthropic token-count request body", "request_id", rc.RequestID,
			"content_length", r.ContentLength, "error", err)
		anthropicfmt.WriteAPIError(w, bodyReadRefusal(err, "read_error", "Failed to read request body"))
		return
	}
	if int64(len(body)) > h.maxBodySize {
		anthropicfmt.WriteError(w, http.StatusRequestEntityTooLarge, "invalid_request_error",
			fmt.Sprintf("Request body exceeds maximum size of %d bytes", h.maxBodySize))
		return
	}

	if err := genaifmt.CheckUniqueKeys(body); err != nil {
		anthropicfmt.WriteAPIError(w, genaiBodyRefusal(err))
		return
	}

	var req struct {
		Model string `json:"model"`
	}
	if err := json.Unmarshal(body, &req); err != nil {
		anthropicfmt.WriteError(w, http.StatusBadRequest, "invalid_request_error", "Invalid JSON in request body: "+models.DescribeJSONError(err))
		return
	}
	model := req.Model
	if model == "" {
		anthropicfmt.WriteError(w, http.StatusBadRequest, "invalid_request_error", "model is required")
		return
	}

	rc.Model = model
	rc.Metadata["client_ip"] = middleware.ClientIP(r)
	setAuthMetadataFromRequest(rc, r)
	if apiErr := h.admitBundleNonChatEndpoint(r, rc, rc.EndpointType); apiErr != nil {
		writeAnthropicErrorFromError(w, apiErr)
		return
	}
	readGuardrailPolicyHeader(rc, r)

	timeout := h.resolveTimeout(rc, r)
	ctx, cancel := context.WithTimeout(r.Context(), timeout)
	ctx = models.WithUpstreamHeaderObserver(ctx, rc.RecordUpstreamHeaders)
	defer cancel()

	provider, orgCfg, _, err := h.resolveAnthropicRoute(ctx, r, rc, body)
	if err != nil {
		writeAnthropicErrorFromError(w, h.routeRefusal(ctx, rc, err))
		return
	}
	upstreamModel := rc.Request.Model

	// Counting sends the prompt upstream too. Apply chat's eligibility rules,
	// but render every refusal in this endpoint's Anthropic envelope, just as
	// the unknown-model path above does.
	h.fixFallbackRoute(rc)
	if v := h.checkEligibility(rc, orgCfg, rc.Provider, upstreamModel, provider); v != nil {
		writeAnthropicErrorFromError(w, h.routeRefusal(ctx, rc, v.apiError()))
		return
	}

	// Selection is the Messages route, not a separate BYOK alternative. Counting
	// cannot create a managed hold or generation. Refuse a credit-funded route
	// before the pipeline instead of returning a count for a different model.
	if credentialType(rc) == models.CredentialManaged {
		h.setAgentccErrorHeaders(w, rc)
		anthropicfmt.WriteError(w, http.StatusNotImplemented, "not_supported_error",
			"count_tokens is not supported for a Future AGI credits route; use /v1/messages for usage")
		return
	}
	// The canonical view was for route judgement only. Native checks read the
	// count-specific PassThrough view; neither a generation nor usage is stored.
	rc.Request = nil

	// Fast path: native Anthropic provider supports count_tokens. The body
	// names the model as /v1/messages's does (passThroughModel).
	if ap, ok := provider.(providers.AnthropicNativeProvider); ok {
		if sent := passThroughModel(rc, upstreamModel); rc.Metadata["model_alias"] != "" || sent != model {
			body, err = rewriteRequestModel(body, sent)
			if err != nil {
				anthropicfmt.WriteError(w, http.StatusBadRequest, "invalid_request_error", "Invalid JSON: "+models.DescribeJSONError(err))
				return
			}
		}
		anthropicHeaders := make(map[string]string)
		copyAnthropicCallerHeaders(anthropicHeaders, r.Header)
		// The provider gets the whole prompt to count it, so the request
		// goes through the pipeline as /v1/messages does: the key is
		// authenticated, the call is rate-limited and logged, and the checks
		// on the request read the body (rc.PassThrough; rc.Request stays
		// nil). A check that blocks refuses it before the provider is
		// called, and a check's rewrite reaches the provider.
		passThrough := requestview.AnthropicCountTokens(body)
		rc.PassThrough = passThrough
		prepareInputOnlyInspection(ctx, rc, "anthropic.count_tokens", "token counting returns counts, not text output")
		var respBody []byte
		var statusCode int
		var respHeaders http.Header
		if err := h.engine.Process(ctx, rc, func(ctx context.Context, rc *models.RequestContext) error {
			var callErr error
			respBody, statusCode, respHeaders, callErr = ap.CountAnthropicTokens(models.WithRemovedErrorSecretsSink(ctx, rc), passThrough.Body(), anthropicHeaders)
			if callErr == nil {
				// The answer is passed through as the provider sent it: the
				// log records its status and the count (rc has no answer).
				models.RecordPassedThroughAnswer(rc, statusCode, respBody, true)
			}
			return callErr
		}); err != nil {
			// An error quoting a credential goes out with the fixed message
			// (see withheldProviderError), named for its provider as any other.
			writeAnthropicErrorFromError(w, providerFailure(rc, withheldProviderError(rc, 0, err)))
			return
		}
		if failure := withheldNativeFailure(rc, statusCode, respBody, respHeaders); failure != nil {
			h.setAgentccErrorHeaders(w, rc)
			writeAnthropicErrorFromError(w, failure)
			return
		}
		if respBody == nil {
			writeAnthropicErrorFromError(w, models.ErrInternal("no response from provider"))
			return
		}
		h.setAgentccHeaders(w, rc)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(statusCode)
		w.Write(redactAnthropicPassedThroughBody(respBody, false, rc.ProviderSecrets()...))
		return
	}

	// Translation path: count_tokens is not supported for non-Anthropic backends.
	// Token counts are available in the usage block of the actual /v1/messages response.
	// This answer skips the pipeline, but not its access checks: a caller the
	// key or IP rules refuse is refused before it learns the route.
	if apiErr := h.engine.CheckAccess(ctx, rc); apiErr != nil {
		writeAnthropicErrorFromError(w, apiErr)
		return
	}
	h.setAgentccErrorHeaders(w, rc)
	anthropicfmt.WriteError(w, http.StatusNotImplemented, "not_supported_error",
		fmt.Sprintf("count_tokens is not supported for provider %q (api_format is not anthropic). "+
			"Use /v1/messages — token counts are in the response usage block.", rc.Provider))
}

// selectedRequestIsRead says whether a guardrail is expected to read the view of rc
// (guardrails.GuardrailPlugin.ReadsSelectedRequest).
func (h *Handlers) selectedRequestIsRead(r *http.Request, rc *models.RequestContext) bool {
	plugin, ok := h.engine.Plugin("guardrails").(*guardrails.GuardrailPlugin)
	id, _ := middleware.KeyIdentity(r.Context()) // rc gets the key from the auth plugin
	return ok && plugin.ReadsSelectedRequest(rc.Metadata["org_id"], id.KeyID)
}

// selectMessages gives rc the view of a native Messages body that key policies and
// checks read, or the reason why there is none.
func selectMessages(rc *models.RequestContext, body []byte) {
	if completeNativeInput("anthropic", body) {
		if view := guardrailRequest("anthropic", body); view != nil {
			rc.SetSelectedGuardrailRequest(view)
			return
		}
	}
	rc.GuardrailInputUnsupported = "Messages input contains content without a complete text projection"
}

// rewriteRequestModel changes only the routed model while preserving every
// other field of a JSON request body forwarded upstream as-is.
func rewriteRequestModel(body []byte, model string) ([]byte, error) {
	return toolview.RewriteModel(body, model)
}

// ─── Native pass-through helpers (unchanged from original) ───────────────────

func (h *Handlers) handleAnthropicNonStream(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, ap providers.AnthropicNativeProvider, req models.NativeBody, headers map[string]string, chains ...*messagesChain) {
	var chain *messagesChain // nil for a request without retries, failover and fallbacks
	if len(chains) > 0 {
		chain = chains[0]
	}
	prepareTextInspection(ctx, rc, "anthropic.messages")
	var respBody []byte
	var statusCode int
	var respHeaders http.Header
	// readAnswer gives the plugins after the call the usage and the text of
	// respBody.
	readAnswer := func() {
		answerInTurn(ctx, respBody, func() {
			applyAnthropicUsage(rc, respBody)
			rc.GuardrailResponse = assistantText(anthropicResponseText(respBody))
			setNativeOutputProjection(rc, "anthropic", respBody)
		})
		// An output check reads the answer the client gets, not only its
		// usage.
		if rc.Flags.AnswerReaders != 0 {
			var answer *models.ChatCompletionResponse
			var err error
			answerInTurn(ctx, respBody, func() { answer, err = anthropicprov.AnswerFromNative(respBody) })
			if err == nil {
				giveChecksTheAnswer(ctx, rc, answer)
			} else {
				markAnswerUnreadable(rc)
			}
		} else {
			inspectOutput(ctx, rc)
		}
	}

	err := h.engine.Process(ctx, rc, func(ctx context.Context, rc *models.RequestContext) error {
		if chain != nil {
			if err := chain.run(ctx, rc); err != nil {
				return err
			}
			respBody, statusCode = chain.answer, http.StatusOK
			readAnswer()
			return nil
		}
		var callErr error
		// The body after the checks on the request, with any rewrite of
		// theirs.
		callCtx, body, attempt, refusal := h.beforeNativeDispatch(ctx, rc, req, ap, headers, "")
		if refusal != nil {
			return refusal
		}
		defer h.endNativeAttempt(attempt, capbudget.NativeAborted)
		hold, rlErr := h.admitProviderRateLimit(callCtx, rc, rc.Provider, h.isOrgOwnedProvider(rc, rc.Provider, ap))
		if rlErr != nil {
			h.recordProviderRateLimitRejection(rc, rlErr)
			return rlErr
		}
		var sent dispatchTrace
		respBody, statusCode, respHeaders, callErr = ap.CreateAnthropicMessage(sent.trace(models.WithRemovedErrorSecretsSink(callCtx, rc)), body, headers)
		if callErr != nil {
			hold.Rollback()
			if models.BundleFunded(rc) && sent.unanswered(callCtx, callErr) {
				markBundleDispatchedWithoutUsage(rc)
			}
			return callErr
		}
		if statusCode >= 400 {
			hold.Rollback()
		} else {
			hold.Attach(rc)
		}
		recordServedBy(rc, ap)
		if statusCode >= 400 && rc.Inspection != nil && rc.Inspection.Required(models.InspectionOutput) {
			if rejection := models.NativeRelayStatusError(statusCode); rejection != nil {
				return rejection
			}
		}
		if statusCode < 400 {
			readAnswer()
		}
		if refusal := validateNativeResponse(ctx, req, rc.Routing.ComputerUse, respBody); refusal != nil {
			return refusal
		}
		if refusal := h.endNativeAttempt(attempt, capbudget.NativeCompleted); refusal != nil {
			return refusal
		}
		return nil
	})
	h.afterNativeBilling(context.WithoutCancel(ctx), rc)
	// An output check that withheld the answer is refused like a pre-stage
	// block, and respBody is never served.
	if err = pipelineErr(rc, err); err != nil {
		h.recordAccountPoolStatusOutcome(ctx, rc, statusCode, err)
		failure := h.messagesFailure(w, rc, chain, err)
		if chain != nil {
			h.nameRefusingProvider(w, rc, err, failure)
		}
		writeAnthropicErrorFromError(w, failure)
		return
	}

	if failure := withheldNativeFailure(rc, statusCode, respBody, respHeaders); failure != nil {
		h.recordAccountPoolStatusOutcome(ctx, rc, statusCode, failure)
		waitForAccount(rc, failure)
		h.setAgentccErrorHeaders(w, rc)
		writeAnthropicErrorFromError(w, failure)
		return
	}
	h.recordAccountPoolStatusOutcome(ctx, rc, statusCode, nil)

	// A plugin answered it — a cache hit. Its response is canonical.
	if respBody == nil {
		h.writeAnthropicShortCircuit(w, rc)
		return
	}

	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	answerInTurn(ctx, respBody, func() {
		respBody = redactAnthropicPassedThroughBody(respBody, true, rc.ProviderSecrets()...)
	})
	sendAnswer(ctx, w, respBody)
}

// redactAnthropicPassedThroughBody is a native 2xx answer as the client gets
// it, its URL credentials removed everywhere but in the model's output, every
// other byte as sent. It fails closed: only a message (message is true) whose
// one, exact top-level "type" is "message" has output, its top-level content
// (text, tool input, thinking), which goes out byte for byte; the message's
// other strings are redacted in place. Any other body (a token count, which
// carries no model text, an error object, a body whose type a decoder could
// read another way, plain text) is upstream or proxy text, redacted whole as
// a stream's error event is. A body with no credential comes back unchanged.
// An error object also loses secrets, the request's own provider credentials,
// and every registered value (streaming.RedactErrorEventWithSecrets).
func redactAnthropicPassedThroughBody(body []byte, message bool, secrets ...string) []byte {
	lead := len(body) - len(bytes.TrimLeft(body, " \t\r\n"))
	trimmed := bytes.TrimRight(body[lead:], " \t\r\n")
	if anthropicErrorBody(trimmed) {
		return streaming.RedactErrorEventWithSecrets(streaming.Event{Raw: body}, secrets...).Raw
	}
	whole := streaming.RedactEvent(streaming.Event{Raw: body}).Raw
	if !message || bytes.Equal(whole, body) {
		return whole
	}
	if jsonTopLevelType(trimmed) != "message" {
		return whole
	}
	out := append([]byte(nil), body[:lead]...)
	out = appendJSONOutsideOutput(out, trimmed, func(path []string) bool {
		return len(path) >= 2 && path[0] == "content"
	})
	return append(out, body[lead+len(trimmed):]...)
}

// anthropicErrorBody reports whether trimmed, a passed-through 2xx response
// body, is an Anthropic error object ("type":"error" or a non-null "error").
func anthropicErrorBody(trimmed []byte) bool {
	if jsonTopLevelType(trimmed) == "error" {
		return true
	}
	if !bytes.Contains(trimmed, []byte(`"error"`)) {
		return false
	}
	var payload struct {
		Error json.RawMessage `json:"error"`
	}
	return json.Unmarshal(trimmed, &payload) == nil && len(payload.Error) > 0 && string(bytes.TrimSpace(payload.Error)) != "null"
}

// nativeErrorMessage is the message of a provider's native error answer,
// {"error":{"message":...}} as Anthropic and OpenAI write it, else the body
// itself, cut to 500 bytes. secrets, the request's own provider credentials,
// and every registered value are removed from it (redactNativeErrorText).
func nativeErrorMessage(body []byte, secrets ...string) string {
	var answer struct {
		Error struct {
			Message string `json:"message"`
		} `json:"error"`
	}
	if json.Unmarshal(body, &answer) == nil && answer.Error.Message != "" {
		return redactNativeErrorText(answer.Error.Message, secrets...)
	}
	// Redact before the cut: a cut inside a URL or token can leave part of a
	// credential that no longer reads as one.
	msg := redactNativeErrorText(string(body), secrets...)
	if len(msg) > 500 {
		msg = msg[:500] + "..."
	}
	return msg
}

// redactNativeErrorText is s, an upstream's error text, with secrets and
// every value registered with models.AddConfigSecrets removed exactly, then
// the shared credential patterns.
func redactNativeErrorText(s string, secrets ...string) string {
	return privacy.RedactCredentials(models.RedactForCallerWithSecrets(s, secrets...), common.ProviderRedacted)
}

// applyAnthropicUsage lifts the usage block onto rc. rc.Response is populated
// because that is what the cost plugin prices from; it carries usage only, not
// a translation of the response.
func applyAnthropicUsage(rc *models.RequestContext, respBody []byte) {
	metered := anthropicfmt.ExtractUsageEvidence(respBody)
	inputTokens, outputTokens := 0, 0
	if metered != nil {
		inputTokens, outputTokens = metered.PromptTokens, metered.CompletionTokens
	}
	if inputTokens > 0 {
		rc.Metadata["input_tokens"] = strconv.Itoa(inputTokens)
	}
	if outputTokens > 0 {
		rc.Metadata["output_tokens"] = strconv.Itoa(outputTokens)
	}
	if resolvedModel := anthropicfmt.ExtractModel(respBody); resolvedModel != "" {
		rc.ResolvedModel = resolvedModel
	}
	// Server-tool counters (web search, web fetch) are metered on the native
	// path too.
	serverTools := anthropicprov.ServerToolUsage(respBody)
	if metered == nil && serverTools == nil {
		return
	}
	model := rc.ResolvedModel
	if model == "" {
		model = rc.Model
	}
	if metered == nil {
		metered = &models.Usage{}
	}
	metered.ServerToolUse = serverTools
	rc.Response = &models.ChatCompletionResponse{Model: model, Usage: metered}
}

// writeAnthropicShortCircuit renders a plugin-produced response in Anthropic
// wire format. A translated request gives the tool names that were shortened for
// it (takeToolNameMapping), for the client to get its own back.
func (h *Handlers) writeAnthropicShortCircuit(w http.ResponseWriter, rc *models.RequestContext, mappings ...map[string]string) {
	if isConditionalCacheHit(rc) {
		h.writeConditionalCacheHit(w, rc)
		return
	}
	translator, ok := translation.InboundFor("anthropic")
	if !ok || rc.Response == nil {
		h.setAgentccErrorHeaders(w, rc)
		anthropicfmt.WriteError(w, http.StatusInternalServerError, "api_error",
			"request was answered internally but the response could not be formatted")
		return
	}
	rc.Response.JoinAnswerParts() // a cached one can be a chat client's
	var out []byte
	var err error
	if mr, ok := translator.(MappingRestorer); ok && len(mappings) > 0 && mappings[0] != nil {
		out, err = mr.ResponseFromCanonicalWithMapping(rc.Response, mappings[0])
	} else {
		out, err = translator.ResponseFromCanonical(rc.Response)
	}
	if err != nil {
		h.setAgentccErrorHeaders(w, rc)
		var upstream *models.APIError
		if errors.As(err, &upstream) {
			anthropicfmt.WriteError(w, upstream.Status, "api_error", upstream.Message)
			return
		}
		anthropicfmt.WriteError(w, http.StatusInternalServerError, "api_error",
			"failed to format response: "+err.Error())
		return
	}
	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	w.Write(out)
}

func (h *Handlers) handleAnthropicStream(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, ap providers.AnthropicNativeProvider, req models.NativeBody, headers map[string]string, chains ...*messagesChain) {
	var chain *messagesChain // nil for a request without retries, failover and fallbacks
	if len(chains) > 0 {
		chain = chains[0]
	}
	var nativeAttempt capbudget.NativeAttempt
	nativeReason := capbudget.NativeAborted
	postComplete := false
	defer func() {
		h.endNativeAttempt(nativeAttempt, capbudget.NativeAborted)
		if !postComplete {
			h.engine.RunPostPlugins(context.WithoutCancel(ctx), rc)
		}
		h.afterNativeBilling(context.WithoutCancel(ctx), rc)
	}()
	var stream io.ReadCloser
	var statusCode int
	// streamCallCtx is the context the upstream call runs on: a deadline
	// that ends it cuts the stream (streamCutError).
	streamCallCtx := ctx
	// The request's time to first token: from the upstream call to the first
	// event of model output the relay reads.
	ttft := newFirstTokenWatch(rc, anthropicFirstToken)

	// Post-plugins wait for the close, when the counts are known.
	prepareTextInspection(ctx, rc, "anthropic.messages")
	err := h.engine.Process(ctx, rc, func(ctx context.Context, rc *models.RequestContext) error {
		if chain != nil {
			ttft.begin()
			if err := chain.open(ctx, rc); err != nil {
				return err
			}
			stream, statusCode, streamCallCtx = chain.stream, http.StatusOK, chain.opened.ctx
			return nil
		}
		var callErr error
		// The body after the checks on the request, with any rewrite of
		// theirs.
		gate, refusal := prepareNativeStream(ctx, req, rc.Routing.ComputerUse)
		if refusal != nil {
			return refusal
		}
		callCtx, body, attempt, refusal := h.beforeNativeDispatch(ctx, rc, req, ap, headers, "")
		if refusal != nil {
			return refusal
		}
		hold, rlErr := h.admitProviderRateLimit(callCtx, rc, rc.Provider, h.isOrgOwnedProvider(rc, rc.Provider, ap))
		if rlErr != nil {
			h.endNativeAttempt(attempt, capbudget.NativeAborted)
			h.recordProviderRateLimitRejection(rc, rlErr)
			return rlErr
		}
		streamCallCtx = callCtx
		nativeAttempt = attempt
		opened := false
		defer func() {
			if !opened {
				hold.Rollback()
				h.endNativeAttempt(attempt, capbudget.NativeAborted)
			}
		}()
		ttft.begin()
		var sent dispatchTrace
		stream, statusCode, callErr = ap.StreamAnthropicMessage(sent.trace(callCtx), body, headers)
		if callErr != nil {
			if models.BundleFunded(rc) && sent.sent() && (callerStoppedStream(ctx, false) || sent.unanswered(callCtx, callErr)) {
				markBundleDispatchedWithoutUsage(rc)
			}
			if stream != nil {
				stream.Close()
			}
			return callErr
		}
		hold.Attach(rc)
		recordServedBy(rc, ap)
		stream = gate.wrap(callCtx, stream)
		opened = true
		return nil
	})
	// A cache hit an output check withheld is refused like a pre-stage block.
	if err = pipelineErr(rc, err); err != nil {
		postComplete = true
		h.recordAccountPoolStatusOutcome(ctx, rc, statusCode, err)
		writeAnthropicErrorFromError(w, h.messagesFailure(w, rc, chain, err))
		return
	}

	if rc.Flags.ShortCircuited {
		postComplete = true
	}
	if rc.Flags.ShortCircuited && rc.Response != nil {
		// JSON even though a stream was asked for, as the chat handler does.
		h.writeAnthropicShortCircuit(w, rc)
		return
	}
	if stream == nil {
		writeAnthropicErrorFromError(w, models.ErrInternal("no stream from provider"))
		return
	}
	closeStream := closeNativeStreamOnce(stream)
	defer closeStream()
	clientGone := false                                   // writing to the client failed
	defer func() { chain.ended(ctx, true, clientGone) }() // a way out that did not finalize

	// Without this the stream would be priced at zero and logged as such.
	var usage anthropicfmt.StreamUsageScanner
	// The output its content_block_delta events relayed since the last
	// message_delta that reported output_tokens. It is estimated.
	output := responsesStreamOutput{blocks: true}
	// The text the stream sends, for an output check that reads the answer.
	answer := newSSEAnswer(rc.Flags.AnswerReaders != 0, newAnthropicEvents)
	// A stream that a blocking check on the answer reads is held until the
	// checks have passed the whole answer (heldStream).
	var held *heldStream
	if holdsTheStream(rc) {
		held = newHeldStream(rc, w, &h.held)
		answer.holdAll(rc, &h.held)
	}
	var errs *passedOnErrors       // the client's writer, once the stream has started
	var flushes *streaming.Flusher // its flusher, from then on
	finalize := func(detach bool) {
		flushes.End()
		closeStream()
		if errs != nil {
			holdTail(held, errs.ended())
		}
		applyAnthropicStreamUsage(rc, &usage, output.chars)
		if statusCode < http.StatusMultipleChoices && models.BundleFunded(rc) && !usage.Finished() {
			markBundleDispatchedWithoutUsage(rc)
		}
		chain.ended(ctx, nativeReason != capbudget.NativeCompleted, clientGone)
		chain.book(rc)
		checks := checksContext(ctx, held, detach)
		answer.giveTo(checks, rc)
		held.beforeChecks(rc, answer.complete())
		h.endNativeAttempt(nativeAttempt, nativeReason)
		postComplete = true
		h.engine.RunPostPlugins(checks, rc)
		h.recordAccountPoolStatusOutcome(ctx, rc, statusCode, nil)
		h.afterNativeBilling(context.WithoutCancel(ctx), rc)
		if errs != nil {
			errs.settled(rc)
			held.chargeFailure(rc)
		}
	}

	// If upstream answered with a status of 300 or above, an error status or a
	// redirect the provider did not follow, read the body and answer it as the
	// provider's failure with that status (nativeStreamOpenFailure); no stream
	// is started. Still finalised: the non-streaming path records a 4xx through
	// Process, and a streamed one that skipped it would be missing from the log
	// and the trace.
	if statusCode >= http.StatusMultipleChoices {
		errBody, truncated := readBoundedErrorBody(stream, 1024*1024)
		if truncated {
			logUpstreamErrorWithheld(rc, statusCode)
			errBody = withheldErrorBody
		}
		h.setAgentccErrorHeaders(w, rc)
		failure := nativeStreamOpenFailure(rc, statusCode, errBody)
		rc.AddError(failure)
		writeAnthropicErrorFromError(w, failure)
		finalize(false)
		return
	}

	if held != nil {
		w = held
	}
	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "no-cache")
	w.Header().Set("Connection", "keep-alive")
	w.WriteHeader(http.StatusOK)

	flusher, ok := w.(http.Flusher)
	if !ok {
		slog.Warn("streaming not supported", "request_id", rc.RequestID)
		// Stream is open, so the request still has to be accounted for.
		finalize(true)
		return
	}
	flusher.Flush()
	errs = newPassedOnErrors(w, flusher, rc)
	defer errs.ended()
	flushes = streaming.NewFlusher(errs, inLine(streamCallCtx, rc, held))
	w, flusher = errs, flushes

	// Relay the stream one event at a time, each as it arrived. The
	// boundaries let the relay act on message_stop and on an error event the
	// upstream sends, and keep an event a cut split from the client.
	// The request's own provider credentials, removed exactly from every
	// upstream error text the relay passes on.
	providerSecrets := rc.ProviderSecrets()
	events := streaming.NewEventReader(flushes.Before(stream)).CutShort()
	var sawTerminal bool
	for {
		ev, readErr := events.Next()
		if !keepsAlive(ev) {
			models.StreamStarted(ctx)
		}
		if usage.Write(ev.Raw) {
			output.chars = 0
		} else {
			output.event(ev)
		}
		if readErr != nil && readErr != io.EOF {
			// The event the error cut off is not forwarded: run into the error
			// event, it would hide that event from the client's parser.
			// The operator log records the read error the way every request
			// error is recorded, with its credentials removed. The event the
			// client gets names the kind of failure only: a read error's own
			// text names the connection's addresses.
			relayErr := relayStreamReadError(readErr, "anthropic stream")
			slog.Warn("error reading anthropic stream", "request_id", rc.RequestID, "error", rc.LoggedError(operatorReadError(readErr)))
			nativeReason = capbudget.NativeProviderDisconnected
			// A stream the request's deadline cut ends with the gateway
			// timeout's error event, never as a stream that finished; one
			// its upstream cut, with the upstream failure's. Nil when the
			// client left: nobody is reading.
			cut := streamCutError(streamCallCtx, rc)
			if cut == nil {
				cut = anthropicStreamEndError(ctx, relayErr)
			}
			if cut != nil {
				rc.AddError(cut)
			}
			finalize(false)
			if cut != nil {
				endCutAnthropicStream(w, flusher, held, rc, cut)
				return
			}
			settleHeldStream(held, rc, messagesErrorEvent(rc))
			return
		}
		if !ev.TextDelta && anthropicTerminalEvent(ev.Name, ev.Data()) && (readErr == nil || json.Valid(ev.Data())) {
			nativeReason = capbudget.NativeCompleted
			ev = redactAnthropicRelayedEvent(ev, providerSecrets...)
			answer.read(ev)
			ttft.Write(ev.Raw)
			closeUpstream := closeStream
			if wantsStreamMetadata(rc) {
				// message_stop waits for the post-plugins, not for the
				// upstream to close: finalize leaves the upstream open, and
				// endAnthropicRelay drains and closes it after the event.
				// (The deferred close above kept the real closeStream.)
				closeStream = func() {}
			}
			endAnthropicRelay(ctx, w, flusher, held, rc, ev, stream, finalize, closeUpstream)
			return
		}
		if ev.Name == "error" {
			// Relayed as the upstream sent it, its credentials removed, and
			// recorded, so the request is logged as the failure it was.
			sawTerminal = true
			ev = streaming.RedactErrorEventWithSecrets(ev, providerSecrets...)
			rc.AddError(anthropicUpstreamStreamError(ev.Data()))
			held.failedWith(ev.Raw)
			errs.failed()
		} else if anthropicUnnamedErrorFrame(ev) {
			// An error frame with no event: line is relayed as sent too,
			// its credentials removed.
			sawTerminal = true
			ev = streaming.RedactErrorEventWithSecrets(ev, providerSecrets...)
			held.failedWith(ev.Raw)
			errs.failed()
		} else if !ev.TextDelta { // that has only output, which keeps every byte
			// Bytes that are not SSE framing (a raw JSON error body, plain
			// text), and a frame that is not one of the stream's events, are
			// relayed as sent too, their credentials removed.
			ev = redactAnthropicRelayedEvent(ev, providerSecrets...)
		}
		if len(ev.Raw) > 0 {
			answer.read(ev)
			ttft.event(ev)
			if _, writeErr := w.Write(ev.Raw); writeErr != nil {
				slog.Warn("error writing anthropic stream", "request_id", rc.RequestID, "error", writeErr)
				markShutdownCut(ctx, rc, sawTerminal)
				// Client gone, tokens still spent — detach from its context.
				clientGone = true
				finalize(true)
				return
			}
			flushes.Sent(len(ev.Raw))
		}
		if readErr == io.EOF {
			// A stream the request's deadline cut, or that closed cleanly
			// without message_stop or an error event, ends with an error event
			// and is recorded as failed rather than completed.
			cut := streamCutError(streamCallCtx, rc)
			if cut == nil && !sawTerminal {
				cut = anthropicStreamEndError(ctx, incompleteStreamError())
			}
			if cut != nil || !sawTerminal {
				nativeReason = capbudget.NativeProviderDisconnected
				if cut != nil {
					rc.AddError(cut)
				}
				finalize(false)
				if cut != nil {
					endCutAnthropicStream(w, flusher, held, rc, cut)
					return
				}
				settleHeldStream(held, rc, messagesErrorEvent(rc))
				return
			}
			nativeReason = capbudget.NativeCompleted
			finalize(false)
			endStream(w, flusher, held, rc, messagesErrorEvent(rc))
			return
		}

		select {
		case <-ctx.Done():
			// The request's deadline ends ctx before its cancellation
			// reaches streamCallCtx, a child: a handler woken here may find
			// the call context still live, so the request's own deadline
			// counts too (streamDeadlineError). Only a client that left
			// gets no error event.
			cut := streamCutError(streamCallCtx, rc)
			if cut == nil {
				cut = streamDeadlineError(ctx, streamCallCtx, rc)
			}
			if cut != nil {
				rc.AddError(cut)
			}
			markClientCancelled(ctx, rc)
			finalize(true)
			if cut != nil {
				endCutAnthropicStream(w, flusher, held, rc, cut)
				return
			}
			settleHeldStream(held, rc, messagesErrorEvent(rc))
			return
		default:
		}
	}
}

// applyAnthropicStreamUsage moves collected counts onto rc. A stream cut
// before message_delta has only message_start's placeholder output_tokens,
// so when it relayed outputChars of content_block_delta output its output is
// estimated from them, at about 4 characters a token, and the request is
// marked usage_estimated; its input stays message_start's. The estimate of
// output that came after message_delta is added to its output_tokens.
func applyAnthropicStreamUsage(rc *models.RequestContext, usage *anthropicfmt.StreamUsageScanner, outputChars int) {
	if model := usage.Model(); model != "" {
		rc.ResolvedModel = model
	}
	metered := usage.UsageEvidence()
	if outputChars > 0 && usage.Finished() {
		metered = billing.AddLaterOutput(metered, outputChars)
		rc.Metadata["usage_estimated"] = "true"
	} else if outputChars > 0 {
		var prompt *int
		if metered.HasPromptTokens() {
			prompt = &metered.PromptTokens
		}
		completion := (outputChars + 3) / 4
		stated := metered
		metered = models.NewUsage(prompt, &completion)
		if stated != nil { // the cache has its own prices
			metered.PromptDetails, metered.CacheCreation = stated.PromptDetails, stated.CacheCreation
			metered.MergeDetails()
		}
		metered.Estimated = true
		metered.ServiceTier = usage.ServiceTier()
		rc.Metadata["usage_estimated"] = "true"
	}
	if metered == nil {
		// Leave rc.Response nil so the cost plugin skips it — a gap is honest
		// where a zero is not.
		return
	}
	if models.BundleFunded(rc) && !usage.Finished() {
		markBundleDispatchedWithoutUsage(rc)
	}
	inputTokens, outputTokens := metered.PromptTokens, metered.CompletionTokens
	if inputTokens > 0 {
		rc.Metadata["input_tokens"] = strconv.Itoa(inputTokens)
	}
	if outputTokens > 0 {
		rc.Metadata["output_tokens"] = strconv.Itoa(outputTokens)
	}
	model := rc.ResolvedModel
	if model == "" {
		model = rc.Model
	}
	rc.Response = &models.ChatCompletionResponse{Model: model, Usage: metered}
}

// ─── Translation-path helpers ─────────────────────────────────────────────────

func (h *Handlers) orgConfigFor(rc *models.RequestContext) *tenant.OrgConfig {
	if h == nil || h.tenantStore == nil || rc == nil {
		return nil
	}
	orgID := rc.Metadata[tenant.MetadataKeyOrgID]
	if orgID == "" {
		return nil
	}
	return h.tenantStore.Get(orgID)
}

func sameUnprefixedModel(a, b string) bool {
	if a == "" || b == "" {
		return false
	}
	if i := strings.LastIndexByte(a, '/'); i >= 0 {
		a = a[i+1:]
	}
	if i := strings.LastIndexByte(b, '/'); i >= 0 {
		b = b[i+1:]
	}
	return strings.EqualFold(a, b)
}

func orgReasoningDisabled(ov *tenant.ModelOverrideOrgConfig) bool {
	return ov != nil && ov.Capabilities != nil && ov.Capabilities.Reasoning != nil && !*ov.Capabilities.Reasoning
}

func orgGemini3ReasoningOff(orgCfg *tenant.OrgConfig, providerID, model string, allowUnmatched bool, altModels ...string) bool {
	if orgCfg == nil || !anthropictrans.IsGemini3TextModel(model) {
		return false
	}
	if orgReasoningDisabled(orgdb.Override(orgCfg, providerID, model)) {
		return true
	}
	for _, alt := range altModels {
		if alt == "" || alt == model {
			continue
		}
		if !allowUnmatched && !sameUnprefixedModel(model, alt) {
			continue
		}
		if orgReasoningDisabled(orgdb.Override(orgCfg, providerID, alt)) {
			return true
		}
	}
	return false
}

func (h *Handlers) settleMessagesThinking(rc *models.RequestContext, providerID string, req *models.ChatCompletionRequest) bool {
	if rc == nil || req == nil || !rc.MessagesThinkingIntent.Active {
		return false
	}
	if providerID == "" {
		providerID = rc.Provider
	}
	intent := rc.MessagesThinkingIntent
	var level string
	var wantThinkingDrop bool
	if anthropictrans.IsGemini3TextModel(req.Model) {
		allowClientModel := intent.DirectOffModel != "" && sameUnprefixedModel(req.Model, intent.DirectOffModel)
		if intent.AskedLow && !orgGemini3ReasoningOff(h.orgConfigFor(rc), providerID, req.Model, allowClientModel, rc.RoutedModel, rc.Model) {
			level = "low"
		}
		wantThinkingDrop = intent.SentThinking
	} else {
		level = intent.NonGemini3Level
		wantThinkingDrop = intent.FirstHadThinkingDrop
	}
	changed := setReasoningEffort(req, level)
	setTranslationDrop(rc, "thinking_unsupported", wantThinkingDrop)
	setTranslationDrop(rc, effortDrop, intent.SentEffort && level == "")
	return changed
}

func setReasoningEffort(req *models.ChatCompletionRequest, level string) bool {
	if level == "" {
		if req.Extra == nil {
			return false
		}
		if _, exists := req.Extra["reasoning_effort"]; !exists {
			return false
		}
		delete(req.Extra, "reasoning_effort")
		if len(req.Extra) == 0 {
			req.Extra = nil
		}
		return true
	}
	levelJSON, err := json.Marshal(level)
	if err != nil {
		return false
	}
	if req.Extra != nil {
		if prev, exists := req.Extra["reasoning_effort"]; exists && bytes.Equal(prev, levelJSON) {
			return false
		}
	}
	if req.Extra == nil {
		req.Extra = make(map[string]json.RawMessage, 1)
	}
	req.Extra["reasoning_effort"] = levelJSON
	return true
}

// effortDrop names an output_config.effort that the model is not sent. Only an attempt sets
// it: a stored answer is served without one and can be a fallback model's.
const effortDrop = "effort_unsupported"

func setTranslationDrop(rc *models.RequestContext, name string, want bool) {
	has := slices.Contains(rc.TranslationDrops, name)
	if want == has {
		return
	}
	if want {
		rc.TranslationDrops = append(rc.TranslationDrops, name)
	} else {
		out := make([]string, 0, len(rc.TranslationDrops))
		for _, d := range rc.TranslationDrops {
			if d != name {
				out = append(out, d)
			}
		}
		if len(out) == 0 {
			out = nil
		}
		rc.TranslationDrops = out
	}
	rc.SetRouteDrops(nil)
}

// handleAnthropicNonStreamViaCanonical routes a non-streaming Anthropic
// request through the canonical provider interface.
func (h *Handlers) handleAnthropicNonStreamViaCanonical(
	ctx context.Context,
	w http.ResponseWriter,
	rc *models.RequestContext,
	provider providers.Provider,
	translator translation.InboundTranslator,
	canonicalReq *models.ChatCompletionRequest,
	orgConfigs ...*tenant.OrgConfig,
) {
	var orgCfg *tenant.OrgConfig
	if len(orgConfigs) > 0 {
		orgCfg = orgConfigs[0]
	}
	// Without this the pipeline sees a nil rc.Request.
	rc.Request = canonicalReq
	mapping := takeToolNameMapping(canonicalReq)
	// After the mapping is out of Extra, before the pre-plugins hold credit.
	if apiErr := h.checkRoutedRequest(rc); apiErr != nil {
		writeAnthropicErrorFromError(w, apiErr)
		return
	}

	_, err := h.runNonStream(ctx, rc, provider, orgCfg)
	canonicalResp := rc.Response

	// An output check that withheld the answer is refused like a pre-stage
	// block, and canonicalResp is never served.
	if err = pipelineErr(rc, err); err != nil {
		err = providerFailure(rc, h.attemptLimitError(w, rc, err))
		var apiErr *models.APIError
		if !errors.As(err, &apiErr) {
			apiErr = &models.APIError{
				Status:  http.StatusBadGateway,
				Type:    models.ErrTypeServer,
				Message: models.RedactForCaller(err.Error()),
			}
		}
		h.setAgentccErrorHeaders(w, rc)
		writeAnthropicErrorFromError(w, apiErr)
		return
	}

	// A plugin answered instead of the provider — a cache hit.
	if canonicalResp == nil {
		canonicalResp = rc.Response
		if canonicalResp != nil {
			canonicalResp.JoinAnswerParts() // a cached one can be a chat client's
		}
	}
	if canonicalResp != nil && rc.MessagesThinkingIntent.Active && rc.MessagesThinkingIntent.SentThinking {
		servedModel := canonicalResp.Model
		if servedModel == "" {
			servedModel = rc.ResolvedModel
		}
		if servedModel != "" && anthropictrans.IsGemini3TextModel(servedModel) {
			setTranslationDrop(rc, "thinking_unsupported", true)
		}
	}
	if isConditionalCacheHit(rc) {
		h.writeConditionalCacheHit(w, rc)
		return
	}
	if canonicalResp == nil {
		status, errBody, ct := translator.ErrorFromCanonical(&models.APIError{
			Status:  http.StatusInternalServerError,
			Type:    models.ErrTypeServer,
			Message: "no response from provider",
		})
		h.setAgentccErrorHeaders(w, rc)
		w.Header().Set("Content-Type", ct)
		w.WriteHeader(status)
		w.Write(errBody)
		return
	}

	// Track usage.
	if canonicalResp.Usage != nil {
		if canonicalResp.Usage.PromptTokens > 0 {
			rc.Metadata["input_tokens"] = strconv.Itoa(canonicalResp.Usage.PromptTokens)
		}
		if canonicalResp.Usage.CompletionTokens > 0 {
			rc.Metadata["output_tokens"] = strconv.Itoa(canonicalResp.Usage.CompletionTokens)
		}
	}
	if canonicalResp.Model != "" {
		rc.ResolvedModel = canonicalResp.Model
	}
	if alias := rc.Metadata["model_alias"]; alias != "" {
		wireResp := *canonicalResp
		wireResp.Model = alias
		canonicalResp = &wireResp
	}

	// Convert response back to Anthropic wire format.
	// If the original request had a tool_name_mapping, restore truncated names.
	var respBody []byte
	var marshalErr error

	answerInTurn(ctx, nil, func() {
		if mr, ok := translator.(MappingRestorer); ok && mapping != nil {
			respBody, marshalErr = mr.ResponseFromCanonicalWithMapping(canonicalResp, mapping)
		} else {
			respBody, marshalErr = translator.ResponseFromCanonical(canonicalResp)
		}
	})

	if marshalErr != nil {
		answer := &models.APIError{
			Status:  http.StatusInternalServerError,
			Type:    models.ErrTypeServer,
			Message: "failed to format response: " + marshalErr.Error(),
		}
		var upstream *models.APIError
		if errors.As(marshalErr, &upstream) {
			answer = upstream
		}
		status, errBody, ct := translator.ErrorFromCanonical(answer)
		h.setAgentccErrorHeaders(w, rc)
		w.Header().Set("Content-Type", ct)
		w.WriteHeader(status)
		w.Write(errBody)
		return
	}

	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	sendAnswer(ctx, w, respBody)
}

// handleAnthropicStreamViaCanonical routes a streaming Anthropic request
// through the canonical provider interface, piping chunks through the
// translator's SSE state machine.
func (h *Handlers) handleAnthropicStreamViaCanonical(
	ctx context.Context,
	w http.ResponseWriter,
	rc *models.RequestContext,
	provider providers.Provider,
	translator translation.InboundTranslator,
	canonicalReq *models.ChatCompletionRequest,
	orgConfigs ...*tenant.OrgConfig,
) {
	var orgCfg *tenant.OrgConfig
	if len(orgConfigs) > 0 {
		orgCfg = orgConfigs[0]
	}
	rc.Request = canonicalReq
	mapping := takeToolNameMapping(canonicalReq)
	// After the mapping is out of Extra, before the pre-plugins hold credit.
	if apiErr := h.checkRoutedRequest(rc); apiErr != nil {
		writeAnthropicErrorFromError(w, apiErr)
		return
	}
	// Ask every canonical stream for usage, as chat does. A BYOK primary can
	// fall back to a credit-funded model, so this cannot depend on the initial
	// credential type. Anthropic adapters map usage into their native dialect.
	if canonicalReq.StreamOptions == nil {
		canonicalReq.StreamOptions = &models.StreamOptions{IncludeUsage: true}
	} else {
		canonicalReq.StreamOptions.IncludeUsage = true
	}
	streamCtx, streamCancel := context.WithCancel(ctx)
	defer streamCancel()

	opened, err := h.openRoutedChatStream(streamCtx, rc, provider, orgCfg)
	if err != nil {
		setDropsHeader(w.Header(), rc.Metadata["translation_drops"])
		h.recordAccountPoolOutcome(ctx, rc, err)
		writeAnthropicErrorFromError(w, providerFailure(rc, h.attemptLimitError(w, rc, err)))
		return
	}
	defer func() {
		if opened != nil {
			opened.lease.Abandon()
			if opened.cancel != nil {
				opened.cancel()
			}
		}
	}()

	// A cache hit an output check withheld is refused like a pre-stage block.
	if err = pipelineErr(rc, err); err != nil {
		writeAnthropicErrorFromError(w, err)
		return
	}

	if rc.Flags.ShortCircuited && rc.Response != nil {
		// Answered by a plugin, returned as JSON — the canonical chat handler
		// does the same for a cache hit on a streaming request.
		h.writeAnthropicShortCircuit(w, rc, mapping)
		return
	}
	if opened == nil {
		writeAnthropicErrorFromError(w, models.ErrInternal("no stream from provider"))
		return
	}
	rawChunkCh, errCh, firstChunk, streamPrefixes := opened.chunks, opened.errors, opened.first, opened.prefixes
	if rawChunkCh == nil || firstChunk == nil {
		writeAnthropicErrorFromError(w, models.ErrInternal("no stream from provider"))
		return
	}
	// Reinsert the already-observed first chunk for the usage tee and
	// Anthropic translator. Stop forwarding promptly if the client leaves.
	startedChunks := make(chan models.StreamChunk)
	go func() {
		defer close(startedChunks)
		for _, chunk := range append(streamPrefixes, *firstChunk) {
			// The start gate has already observed the concrete completion.
			// Sparse replayed metadata must not open message_start with an
			// empty model or a generated ID. Enrich only this dialect's copy;
			// chat keeps the original prefix bytes and order.
			if chunk.Model == "" {
				chunk.Model = firstChunk.Model
			}
			if chunk.ID == "" {
				chunk.ID = firstChunk.ID
			}
			select {
			case startedChunks <- chunk:
			case <-streamCtx.Done():
				return
			}
		}
		for {
			select {
			case chunk, ok := <-rawChunkCh:
				if !ok {
					return
				}
				select {
				case startedChunks <- chunk:
				case <-streamCtx.Done():
					return
				}
			case <-streamCtx.Done():
				return
			}
		}
	}()

	// Tee for usage: the counts are already structured here, unlike in the
	// translated SSE bytes. It assembles the text for an output check that
	// reads the answer.
	capture := newStreamCapture(rc.Flags.AnswerReaders != 0)
	// A stream that a blocking check on the answer reads is held until the
	// checks have passed the whole answer (heldStream).
	var held *heldStream
	if holdsTheStream(rc) {
		held = newHeldStream(rc, w, &h.held)
		capture.holdAll(rc, &h.held)
	}
	chunkCh, usageCh := teeStreamUsage(streamCtx, startedChunks, capture)
	chunkCh = anthropicStreamEstimates(streamCtx, chunkCh, estimatedManagedStreamUsage(rc, &streamedOutput{}))
	if alias := rc.Metadata["model_alias"]; alias != "" {
		chunkCh = rewriteStreamModel(streamCtx, chunkCh, alias)
	}

	// Freeze response-bound ownership before finalizing the translated stream.
	streamAttemptID := latestStreamAttempt(rc)
	var terminalEvidence *models.ProviderBillingEvidence
	// Terminal paths may stop consuming events while the translator is blocked
	// on its event buffer. Drain the usage tee independently, without canceling
	// the replay or upstream: both may still hold output and billing evidence.
	// Only this handler goroutine starts the drain, including translator errors.
	drainingUsage := false
	drainUsage := func() {
		if !drainingUsage {
			drainingUsage = true
			go func() {
				for range chunkCh {
				}
			}()
		}
	}
	// upstreamEnded is set at the stream's two clean ends, when the upstream
	// closed it without an error while the request was still live. Any other
	// end is a cut: a managed stream cut before its usage, for a reason that
	// is neither its caller's stop nor our own shutdown, is charged at its hold,
	// as chat charges it (applyCanonicalStreamUsageOf). A stream stopped by its
	// caller or by our shutdown keeps the estimate of what was received.
	var upstreamEnded, clientWriteFailed bool
	// streamFailure is the provider's error the stream ended with, for why
	// it ended (markStreamCallEnd). translatorEnded is set when the gateway's
	// own translation ended it: none of the causes call_end names.
	var streamFailure *models.APIError
	var translatorEnded bool
	// stopRead is set once the stream's message_stop was read: a shutdown that
	// then closes the client's connection cut nothing of the provider's answer.
	var stopRead bool
	// upstreamErr is what the serving attempt's upstream ended with: its
	// error, the request's end cutting it, or nil for a stream it finished.
	// A stream the gateway's own translation ended was served by the
	// provider. The attempt's outcome is recorded once, here, with its time
	// to first chunk (openRoutedStream recorded a failed start), as chat
	// records it: never for a caller that stopped the stream.
	var upstreamErr error
	settled := false
	var flushes *streaming.Flusher // the client's, once the stream has started
	settle := func() {
		flushes.End()
		if settled {
			return
		}
		settled = true
		if !callerStoppedStream(ctx, clientWriteFailed) && !isServerShutdown(ctx) {
			opened.lease.Complete(ctx, upstreamErr)
			h.recordProviderOutcome(ctx, opened.provider, opened.firstChunkLatency, upstreamErr)
		} else {
			opened.lease.Abandon()
		}
	}
	defer settle()
	// Every terminal exit below must drain -> finalize -> cancel. Canceling
	// first can discard even the already-admitted first chunk during replay.
	finalize := func(detach bool) {
		settle() // before the post-plugins: the caller may leave while they run
		drainUsage()
		markStreamCallEnd(rc, upstreamEnded || translatorEnded || (stopRead && isServerShutdown(ctx)), ctx, opened.ctx, clientWriteFailed, streamFailure)
		applyCanonicalStreamUsageOf(rc, usageCh, streamAttemptID, streamCutShouldBillHold(ctx, upstreamEnded || streamFailure.StreamEnded(), clientWriteFailed))
		if !upstreamEnded && models.BundleFunded(rc) && (rc.Response == nil || rc.Response.Usage == nil || rc.Response.Usage.Estimated) {
			markBundleDispatchedWithoutUsage(rc)
		}
		applyStreamFailureEvidence(rc, streamAttemptID, terminalEvidence)
		markUnfinishedStream(ctx, rc, streamAttemptID, upstreamEnded, clientWriteFailed)
		// After the usage: the tee has finished writing the capture.
		checks := checksContext(ctx, held, detach)
		giveChecksTheStreamedAnswer(checks, rc, capture)
		held.beforeChecks(rc, capture.complete())
		h.engine.RunPostPlugins(checks, rc)
		h.recordAccountPoolOutcome(ctx, rc, upstreamErr)
		streamCancel()
		opened.cancel()
	}

	// Translate the OpenAI chunk stream into Anthropic SSE events. If the
	// request came in with a tool_name_mapping (a tool was truncated to fit
	// OpenAI's 64-char limit during RequestToCanonical), use the variant that
	// restores original names on content_block_start tool_use events —
	// otherwise the client would see the truncated name in the stream.
	var eventCh <-chan []byte
	var translatorErrCh <-chan error
	if mapping != nil {
		type streamMappingRestorer interface {
			StreamEventsFromCanonicalWithMapping(ctx context.Context, rc *models.RequestContext, chunks <-chan models.StreamChunk, mapping map[string]string) (<-chan []byte, <-chan error)
		}
		if smr, ok := translator.(streamMappingRestorer); ok {
			eventCh, translatorErrCh = smr.StreamEventsFromCanonicalWithMapping(streamCtx, rc, chunkCh, mapping)
		} else {
			eventCh, translatorErrCh = translator.StreamEventsFromCanonical(streamCtx, rc, chunkCh)
		}
	} else {
		eventCh, translatorErrCh = translator.StreamEventsFromCanonical(streamCtx, rc, chunkCh)
	}

	if held != nil {
		w = held
	}
	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "no-cache")
	w.WriteHeader(http.StatusOK)
	flusher, ok := w.(http.Flusher)
	if !ok {
		slog.Warn("streaming not supported", "request_id", rc.RequestID)
		finalize(true)
		return
	}
	flushes = streaming.NewFlusher(flusher, inLine(opened.ctx, rc, held))
	flusher = flushes
	flusher.Flush()

	// A provider failure is terminal, but it cannot overtake output already
	// admitted by the start gate. Keep the translator as the sole chunk reader
	// until EOF: it delivers the output and keeps the usage tee draining even
	// when the provider queues more than an event buffer before its final bill.
	// After that delivery, finalize drains and settles before canceling; no
	// terminal failure may open another routing attempt.
	var providerErr *models.APIError
	recordProviderError := func(err error) {
		if err == nil || providerErr != nil {
			return
		}
		// A provider's error is not built by a redacting constructor, and its
		// code is provider text too: the log records it through rc.LoggedError,
		// redacting request credentials as the client's copy below is redacted.
		slog.Warn("provider stream error", "request_id", rc.RequestID, "error", rc.LoggedError(err))
		var apiErr *models.APIError
		if !errors.As(err, &apiErr) {
			apiErr = models.ErrUpstreamProvider(http.StatusBadGateway, err.Error())
		}
		upstreamErr = apiErr
		terminalEvidence = apiErr.BillingEvidence
		if redacted := models.RedactForCaller(apiErr.Message); redacted != apiErr.Message {
			wireErr := *apiErr
			wireErr.Message = redacted
			providerErr = &wireErr
		} else {
			providerErr = apiErr
		}
		streamFailure = providerErr
	}
	drainReadyProviderErrors := func() {
		// Adapters publish terminal errors before closing chunks. The
		// translator's terminal events follow that EOF, so any queued error
		// must win over a successful stop, even if the event wins the select.
		// Do not wait for an auxiliary error channel that may stay open.
		for errCh != nil {
			select {
			case err, ok := <-errCh:
				if !ok {
					errCh = nil
				} else {
					recordProviderError(err)
				}
			default:
				return
			}
		}
	}
	endProviderFailure := func() {
		if settleHeldStream(held, rc, messagesErrorEvent(rc)) {
			return
		}
		apiErr := providerErr
		if withheld := withheldAnswerError(rc); withheld != nil {
			apiErr = withheld
		}
		if _, writeErr := w.Write(messagesErrorEvent(rc)(rc.RedactAPIErrorForCaller(apiErr))); writeErr != nil {
			slog.Warn("error writing anthropic provider error", "request_id", rc.RequestID, "error", writeErr)
			return
		}
		flusher.Flush()
	}

	// Drain events and errors concurrently.
	// translatorErrCh closes last; eventCh closes before or with it.
	translatorFailed := false
	for {
		if len(eventCh) == 0 {
			flushes.Rest()
		}
		select {
		case <-ctx.Done():
			// A server-side timeout counts against the provider; a client that
			// left does not (recordProviderOutcome).
			upstreamErr = ctx.Err()
			// A deadline that cut the stream ends it with the gateway
			// timeout's error event, as chat ends it (streamCutError). The
			// request's deadline ends ctx before its cancellation reaches
			// opened.ctx, a child, so the request's own deadline counts too
			// (streamDeadlineError): only a client that left gets no event.
			cut := streamCutError(opened.ctx, rc)
			if cut == nil {
				cut = streamDeadlineError(ctx, opened.ctx, rc)
			}
			if cut != nil {
				recordProviderError(cut)
				rc.AddError(cut)
				finalize(true)
				endProviderFailure()
				return
			}
			finalize(true)
			settleHeldStream(held, rc, messagesErrorEvent(rc))
			return

		case event, ok := <-eventCh:
			if !ok {
				// Event channel closed — translator is done.
				eventCh = nil
				break
			}
			isStop := bytes.HasPrefix(event, []byte("event: message_stop\n"))
			if isStop || bytes.HasPrefix(event, []byte("event: message_delta\n")) {
				drainReadyProviderErrors()
				if providerErr != nil {
					// Suppress the synthesized success markers, not the preceding
					// output. At message_stop, translation and accounting reached
					// chunk EOF; replace it with a single native error event.
					if isStop {
						rc.AddError(providerErr)
						finalize(false)
						endProviderFailure()
						return
					}
					continue
				}
				if ctx.Err() != nil {
					// The translator sends its success markers whenever the
					// chunk channel closes, and a provider closes it without
					// an error once the request's end cut the call. Leave them
					// out: ctx.Done reports the end as the cut it was.
					continue
				}
				if cut := streamCutError(opened.ctx, rc); cut != nil {
					// Likewise once a deadline on the call cut it, the request
					// still live. message_stop is where the translation and
					// its accounting ended: end the stream there with the
					// gateway timeout's error event, without waiting for an
					// auxiliary error channel a provider may leave open.
					if isStop {
						recordProviderError(cut)
						rc.AddError(cut)
						finalize(false)
						endProviderFailure()
						return
					}
					continue
				}
			}
			if isStop && wantsStreamMetadata(rc) {
				// The caller asked for the cost, which the post-plugins
				// set: message_stop waits for them, and carries it.
				upstreamEnded = true
				finalize(false)
				stop, _ := streaming.NewEventReader(bytes.NewReader(event)).Next()
				if _, writeErr := w.Write(anthropicWithStreamMetadata(stop, anthropicStreamMetadata(rc))); writeErr != nil {
					slog.Warn("error writing translated anthropic stream", "request_id", rc.RequestID, "error", writeErr)
					return
				}
				flusher.Flush()
				endStream(w, flusher, held, rc, messagesErrorEvent(rc))
				return
			}
			if isStop {
				// The provider finished. Many callers close on message_stop, so
				// this cannot wait until it is written.
				stopRead = true
				settle()
			}
			if _, writeErr := w.Write(event); writeErr != nil {
				slog.Warn("error writing translated anthropic stream", "request_id", rc.RequestID, "error", writeErr)
				clientWriteFailed = true
				finalize(true)
				return
			}
			flushes.Sent(len(event))
			if isStop {
				// The canonical translator emits message_stop only after chunks
				// close, so the usage tee has all trailing evidence. Do not wait
				// for auxiliary error channels that a provider may leave open.
				// A close the request's end caused is a cut.
				upstreamEnded = ctx.Err() == nil
				upstreamErr = ctx.Err()
				finalize(false)
				endStream(w, flusher, held, rc, messagesErrorEvent(rc))
				return
			}

		case err, ok := <-translatorErrCh:
			if !ok {
				// Error channel closed. Don't return yet — eventCh may still
				// hold the final message_delta / message_stop events (the
				// translator's defer ordering closes events before errs but
				// without this guard the handler would exit before draining
				// them).
				translatorErrCh = nil
				break
			}
			if err != nil {
				// The translator's error can quote the provider's chunk it
				// failed on, so the warning records only its error type.
				slog.Warn("translator stream error", "request_id", rc.RequestID, models.ErrorTypeAttr(err))
				if !translatorFailed {
					translatorFailed = true
					// The client gets the translator's error event; this
					// records the request as the failure it was.
					rc.AddError(models.ErrUpstreamProvider(0, "translating the stream: "+err.Error()))
					// The translator no longer consumes chunks. Keep the usage
					// tee moving through trailing billing evidence, without
					// canceling the upstream. Drain its error event too: it may
					// still be queued when the error channel wins this select.
					drainUsage()
				}
			}

		case err, ok := <-errCh:
			if !ok {
				errCh = nil
				break
			}
			recordProviderError(err)
		}

		if translatorFailed && eventCh == nil && translatorErrCh == nil {
			translatorEnded = true
			drainReadyProviderErrors() // a queued provider error is its outcome
			finalize(false)
			settleHeldStream(held, rc, messagesErrorEvent(rc))
			return
		}
		// Once every channel is drained, we're done.
		if eventCh == nil && errCh == nil && translatorErrCh == nil {
			// An upstream call a deadline ended closes its stream without an
			// error: the cut is the gateway timeout's (streamCutError).
			var cutRecorded *models.APIError
			if cut := streamCutError(opened.ctx, rc); providerErr == nil && cut != nil {
				recordProviderError(cut)
				rc.AddError(cut)
				cutRecorded = cut
			}
			upstreamEnded = providerErr == nil && ctx.Err() == nil
			if providerErr == nil {
				upstreamErr = ctx.Err()
			}
			if providerErr != nil && cutRecorded == nil {
				rc.AddError(providerErr)
			}
			finalize(false)
			if providerErr != nil {
				endProviderFailure()
			} else {
				endStream(w, flusher, held, rc, messagesErrorEvent(rc))
			}
			return
		}
	}
}

// endCutAnthropicStream ends a Messages stream that the request's deadline
// cut, once its post-plugins have run: a held stream an output check
// withheld sends the guardrail's error; any other gets the gateway timeout's
// error event after what it sent, as a chat stream gets streamCutError's.
func endCutAnthropicStream(w http.ResponseWriter, flusher http.Flusher, held *heldStream, rc *models.RequestContext, cut *models.APIError) {
	if settleHeldStream(held, rc, messagesErrorEvent(rc)) {
		return
	}
	if held != nil {
		// Released: the event follows the answer on the client's writer.
		w, flusher = held.w, held.flusher
	}
	if _, err := w.Write(messagesErrorEvent(rc)(cut)); err != nil {
		slog.Warn("error writing the stream's timeout event", "request_id", rc.RequestID, "error", err)
		return
	}
	flusher.Flush()
}

// deadlineAsTimeout is err, for a stream that could not start before ctx
// ended, as the gateway timeout it is when ctx reached its deadline. When the
// client left instead, nobody is reading, and err is returned as it is. The
// translated Messages stream starts through openRoutedChatStream, whose
// start wait (awaitCanonicalStreamStart) answers the same 504.
func deadlineAsTimeout(ctx context.Context, err error) error {
	if ctx.Err() == nil || errors.Is(ctx.Err(), context.Canceled) {
		return err
	}
	return models.ErrGatewayTimeout("request timed out before the stream started")
}

// writeAnthropicErrorFromError converts an error to Anthropic error format.
func writeAnthropicErrorFromError(w http.ResponseWriter, err error) {
	var apiErr *models.APIError
	if errors.As(err, &apiErr) {
		anthropicfmt.WriteAPIError(w, apiErr)
		return
	}
	anthropicfmt.WriteError(w, http.StatusInternalServerError, "api_error", err.Error())
}

// takeToolNameMapping removes and returns the truncated→original tool name map
// stashed by the Anthropic translator's RequestToCanonical when it had to
// shorten a tool name to fit OpenAI's 64-char limit. It must run before the
// provider call: Extra is forwarded upstream verbatim. Returns nil if no
// mapping is set or the encoded value is malformed (restoration is skipped).
func takeToolNameMapping(req *models.ChatCompletionRequest) map[string]string {
	raw, ok := req.Extra["tool_name_mapping"]
	if !ok {
		return nil
	}
	delete(req.Extra, "tool_name_mapping")
	var m map[string]string
	if err := json.Unmarshal(raw, &m); err != nil {
		return nil
	}
	return m
}

// streamUsage is what a finished stream reported about itself, and the
// output it carried, which bills a Future AGI stream that ended before its
// upstream reported usage (applyCanonicalStreamUsage).
type streamUsage struct {
	usage    *models.Usage
	model    string
	streamed streamedOutput
}

// teeStreamUsage passes chunks through untouched, keeping the last usage and
// model, counting the output of every chunk, and assembling the text into
// capture when it is not nil. The result travels on a channel so reading it,
// or capture, after the drain loop is ordered against the goroutine that
// wrote it. first holds any chunks consumed by the admission handshake; they
// are metered and forwarded before in, through the same path as later chunks.
func teeStreamUsage(ctx context.Context, in <-chan models.StreamChunk, capture *streamCapture, first ...models.StreamChunk) (<-chan models.StreamChunk, <-chan streamUsage) {
	out := make(chan models.StreamChunk)
	done := make(chan streamUsage, 1)

	record := func(seen *streamUsage, chunk models.StreamChunk) {
		if chunk.Usage != nil {
			seen.usage = models.MergeUsage(seen.usage, chunk.Usage)
		}
		if chunk.Model != "" {
			seen.model = chunk.Model
		}
		seen.streamed.observe(chunk)
		capture.observe(chunk)
	}

	go func() {
		var seen streamUsage
		defer func() {
			done <- seen
			close(done)
			close(out)
		}()
		forwarding := true
		forward := func(chunk models.StreamChunk) {
			record(&seen, chunk)
			if !forwarding {
				return
			}
			select {
			case out <- chunk:
			case <-ctx.Done():
				// The consumer is gone. Keep draining and recording usage,
				// but never block forwarding to the abandoned translator.
				forwarding = false
			}
		}
		for _, chunk := range first {
			forward(chunk)
		}
		for chunk := range in {
			forward(chunk)
		}
	}()

	return out, done
}

// rewriteStreamModel keeps the Anthropic wire response consistent with the Claude-shaped
// alias accepted by Claude Code. Usage collection happens before this rewrite, so telemetry
// still records the concrete upstream model.
func rewriteStreamModel(ctx context.Context, in <-chan models.StreamChunk, model string) <-chan models.StreamChunk {
	out := make(chan models.StreamChunk)
	go func() {
		defer close(out)
		for chunk := range in {
			chunk.Model = model
			select {
			case out <- chunk:
			case <-ctx.Done():
				return
			}
		}
	}()
	return out
}

// applyCanonicalStreamUsage moves a finished stream's usage onto rc: the
// usage the upstream reported, which always wins, or, for a Future AGI
// (managed) stream, or any stream that relayed output, that ended before the
// upstream reported any (the client left, the deadline or the upstream cut
// it, a guardrail withheld the answer, the upstream sends none), an estimate
// from the request and the output the stream carried, as chat bills the same
// stream (relayedStreamUsage). Any other stream without usage
// leaves rc.Response nil, so the cost plugin skips rather than bills zero.
func applyCanonicalStreamUsage(rc *models.RequestContext, usageCh <-chan streamUsage) {
	applyCanonicalStreamUsageForAttempt(rc, usageCh, "")
}

func applyCanonicalStreamUsageForAttempt(rc *models.RequestContext, usageCh <-chan streamUsage, attemptID string) {
	applyCanonicalStreamUsageOf(rc, usageCh, attemptID, false)
}

// applyCanonicalStreamUsageOf is applyCanonicalStreamUsageForAttempt for a
// stream that may have been cut (cut: it did not end at the upstream's own
// close, nor at its caller's stop): a managed stream cut before the upstream
// reported its usage is charged at its attempt's hold
// (markDispatchedWithoutUsage), as chat charges it; the estimate stays its
// token counts.
func applyCanonicalStreamUsageOf(rc *models.RequestContext, usageCh <-chan streamUsage, attemptID string, cut bool) {
	seen := <-usageCh
	seen.usage = seen.streamed.atTier(seen.usage)
	bindStreamEvidence(rc, attemptID, seen.streamed.generation, seen.usage)
	if cut && seen.usage.NeedsTokenEstimate() {
		markDispatchedWithoutUsage(rc, attemptID)
		markBundleDispatchedWithoutUsage(rc)
	}
	if seen.model != "" {
		rc.ResolvedModel = seen.model
	}
	metered := seen.usage
	if metered.NeedsTokenEstimate() {
		metered = billing.CompleteUsage(metered, relayedStreamUsage(rc, seen.usage, &seen.streamed, false))
	}
	if metered == nil {
		return
	}
	if metered.Estimated {
		rc.Metadata["usage_estimated"] = "true"
	}
	if metered.PromptTokens > 0 {
		rc.Metadata["input_tokens"] = strconv.Itoa(metered.PromptTokens)
	}
	if metered.CompletionTokens > 0 {
		rc.Metadata["output_tokens"] = strconv.Itoa(metered.CompletionTokens)
	}
	model := rc.ResolvedModel
	if model == "" {
		model = rc.Model
	}
	usage := *metered
	if usage.TotalTokens == 0 {
		// Providers vary on whether they send it; the native paths always fill
		// it, so do the same here rather than diverge.
		usage.TotalTokens = usage.PromptTokens + usage.CompletionTokens
	}
	rc.Response = &models.ChatCompletionResponse{ID: seen.streamed.generation.ID, Model: model, Usage: &usage, UpstreamProvider: seen.streamed.provider}
}

// setUsageResponse gives the post-plugins the minimal canonical response they
// price from. The dialect handlers forward native bytes and never build one.
func setUsageResponse(rc *models.RequestContext, usage *models.Usage) {
	model := rc.ResolvedModel
	if model == "" {
		model = rc.Model
	}
	rc.Response = &models.ChatCompletionResponse{Model: model, Usage: usage}
}

// messagesThreaded reports whether a Messages request asks for a message thread,
// a new one or one to continue. Another value asks for nothing that Anthropic
// documents, and is left out for another API as every unknown field is.
func messagesThreaded(body []byte) bool {
	var top struct {
		Thread json.RawMessage `json:"thread"`
	}
	var thread struct {
		Type string `json:"type"`
	}
	return json.Unmarshal(body, &top) == nil && json.Unmarshal(top.Thread, &thread) == nil &&
		(thread.Type == "create" || thread.Type == "continue")
}
