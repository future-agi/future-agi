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
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/anthropicfmt"
	"github.com/futureagi/agentcc-gateway/internal/genaifmt"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
	"github.com/futureagi/agentcc-gateway/internal/translation"
	anthropictrans "github.com/futureagi/agentcc-gateway/internal/translation/anthropic"
)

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

	rc.RequestID = models.GetRequestID(r.Context())
	rc.TraceID = w.Header().Get("x-agentcc-trace-id")
	rc.EndpointType = "anthropic_messages"
	rc.RequestHeaders = cloneRequestHeaders(r)
	body, err := io.ReadAll(io.LimitReader(r.Body, h.maxBodySize+1))
	if err != nil {
		slog.Warn("failed to read anthropic request body", "request_id", rc.RequestID,
			"content_length", r.ContentLength, "error", err)
		anthropicfmt.WriteError(w, http.StatusBadRequest, "invalid_request_error", "Failed to read request body")
		return
	}
	if int64(len(body)) > h.maxBodySize {
		anthropicfmt.WriteError(w, http.StatusRequestEntityTooLarge, "invalid_request_error",
			fmt.Sprintf("Request body exceeds maximum size of %d bytes", h.maxBodySize))
		return
	}

	// Guardrails inspect, and routing and billing read, a parse of this body
	// that keeps the last value of a repeated key and matches keys in any case,
	// while a native provider gets the body as sent. A provider that keeps the
	// first value, or reads keys in one case only, would act on content that
	// was never inspected, so such a body is refused before it is read for
	// anything else, before the model is looked up, and before anything is
	// sent. The refusal is typed, so a release boundary keeps its message.
	if err := genaifmt.CheckUniqueKeys(body); err != nil {
		anthropicfmt.WriteAPIError(w, jsonBodyRefusal(err))
		return
	}

	// Extract minimal fields.
	model, isStream, hasMaxTokens, parseErr := anthropicfmt.ExtractMinimalRequest(body)
	if parseErr != nil {
		anthropicfmt.WriteError(w, http.StatusBadRequest, "invalid_request_error", "Invalid JSON: "+parseErr.Error())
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
	rc.Metadata["client_ip"] = h.clientIP(r)

	// Extract headers.
	setAuthMetadataFromRequest(rc, r)
	applyCacheHeaders(rc, r)
	// Caller dimensions, from the x-agentcc-metadata header and the body's own
	// non-spec fields. Read from the raw bytes: the native pass-through below
	// never unmarshals this body.
	applyCallerMetadata(rc, r, nil)
	applyCallerExtrasFromBody(rc, body, anthropictrans.KnownRequestFields())

	// Resolve timeout and context.
	timeout := h.resolveTimeout(rc, r)
	ctx, cancel := context.WithTimeout(r.Context(), timeout)
	defer cancel()
	rc.Metadata["timeout_ms"] = fmt.Sprintf("%d", timeout.Milliseconds())

	// Peek key org_id before resolving org config (same as ChatCompletion).
	h.peekKeyOrgID(rc)

	// Resolve org config.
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

	// Claude Code only accepts Claude-shaped model names. Resolve access-group aliases before
	// provider selection so an alias can route its Anthropic request to a non-Anthropic backend.
	keyGroups := splitCSV(rc.Metadata["key_access_groups"])
	if h.accessGroupChecker.IsEnabled() && len(keyGroups) > 0 {
		resolved := h.accessGroupChecker.ResolveAlias(rc.Model, keyGroups)
		if resolved != rc.Model {
			rc.RequestedModel = rc.Model
			rc.SetMetadata("model_alias", rc.Model)
			rc.Model = resolved
			model = resolved
		}
		if _, allowed := h.accessGroupChecker.Check(rc.Model, keyGroups); !allowed {
			writeAnthropicErrorFromError(w, models.ErrForbidden(
				fmt.Sprintf("Model %q is not available for this API key. %s", rc.Model,
					h.accessGroupChecker.DescribeAllowed(keyGroups))))
			return
		}
	}

	// Resolve provider.
	provider, upstreamModel, err := h.resolveProviderWithOrgFallback(ctx, rc, orgID, orgCfg, model)
	if err != nil {
		writeAnthropicErrorFromError(w, err)
		return
	}

	// Build Anthropic-specific headers to forward.
	anthropicHeaders := make(map[string]string)
	for _, key := range []string{"anthropic-version", "anthropic-beta", "anthropic-dangerous-direct-browser-access"} {
		if v := r.Header.Get(key); v != "" {
			anthropicHeaders[key] = v
		}
	}

	if !completeNativeInput("anthropic", body) {
		rc.GuardrailInputUnsupported = "Messages input contains content without a complete text projection"
	}

	// Fast path: provider natively speaks Anthropic.
	if ap, ok := provider.(providers.AnthropicNativeProvider); ok {
		if rc.Metadata["model_alias"] != "" || upstreamModel != model {
			body, err = rewriteRequestModel(body, upstreamModel)
			if err != nil {
				anthropicfmt.WriteError(w, http.StatusBadRequest, "invalid_request_error", "Invalid JSON: "+err.Error())
				return
			}
		}
		// rc.Request is deliberately left nil, as it is on the genai path.
		// A carrier with empty Messages would hash to the same cache key for
		// every prompt (BuildCacheKey marshals Messages), and the response
		// stored against it holds usage only — so a later request would be
		// served a content-less 200. Request-shaped plugins skip on nil;
		// guardrails read the text from GuardrailRequest instead.
		rc.GuardrailRequest = guardrailRequest("anthropic", body)
		if rc.GuardrailRequest == nil {
			// No view to inspect: a selected blocking check refuses the call with
			// this reason, any other call is forwarded as before.
			rc.GuardrailInputUnsupported = anthropicUninspectableMessage
		}
		if isStream {
			h.handleAnthropicStream(ctx, w, rc, ap, body, anthropicHeaders)
		} else {
			h.handleAnthropicNonStream(ctx, w, rc, ap, body, anthropicHeaders)
		}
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
		status, errBody, ct := inspectionErrorFromCanonical(w, translator, &models.APIError{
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
	canonicalReq.Model = upstreamModel
	canonicalReq.Stream = isStream
	rc.TranslationDrops = drops
	if len(drops) > 0 {
		joined := strings.Join(drops, ",")
		rc.Metadata["translation_drops"] = joined
		w.Header().Set("x-agentcc-translation-drops", joined)
	}

	if isStream {
		h.handleAnthropicStreamViaCanonical(ctx, w, rc, provider, translator, canonicalReq)
	} else {
		h.handleAnthropicNonStreamViaCanonical(ctx, w, rc, provider, translator, canonicalReq)
	}
}

// AnthropicCountTokens handles POST /v1/messages/count_tokens — native Anthropic count_tokens pass-through.
func (h *Handlers) AnthropicCountTokens(w http.ResponseWriter, r *http.Request) {
	rc := models.AcquireRequestContext()
	defer rc.Release()

	rc.RequestID = models.GetRequestID(r.Context())
	rc.TraceID = w.Header().Get("x-agentcc-trace-id")
	rc.EndpointType = "anthropic_count_tokens"
	rc.RequestHeaders = cloneRequestHeaders(r)
	body, err := io.ReadAll(io.LimitReader(r.Body, h.maxBodySize+1))
	if err != nil {
		slog.Warn("failed to read anthropic token-count request body", "request_id", rc.RequestID,
			"content_length", r.ContentLength, "error", err)
		anthropicfmt.WriteError(w, http.StatusBadRequest, "invalid_request_error", "Failed to read request body")
		return
	}
	if int64(len(body)) > h.maxBodySize {
		anthropicfmt.WriteError(w, http.StatusRequestEntityTooLarge, "invalid_request_error",
			fmt.Sprintf("Request body exceeds maximum size of %d bytes", h.maxBodySize))
		return
	}

	// The model is routed and checked from a parse that keeps the last value
	// of a repeated key, while the provider gets the body as sent, so a body
	// that repeats a key is refused here too, before anything is sent.
	if err := genaifmt.CheckUniqueKeys(body); err != nil {
		anthropicfmt.WriteAPIError(w, jsonBodyRefusal(err))
		return
	}

	var req struct {
		Model json.RawMessage `json:"model"`
	}
	if err := json.Unmarshal(body, &req); err != nil {
		anthropicfmt.WriteError(w, http.StatusBadRequest, "invalid_request_error", "Invalid JSON: "+err.Error())
		return
	}
	var model string
	if err := json.Unmarshal(req.Model, &model); err != nil || model == "" {
		anthropicfmt.WriteError(w, http.StatusBadRequest, "invalid_request_error", "model is required")
		return
	}

	rc.Model = model
	rc.Metadata["client_ip"] = h.clientIP(r)
	setAuthMetadataFromRequest(rc, r)

	timeout := h.resolveTimeout(rc, r)
	ctx, cancel := context.WithTimeout(r.Context(), timeout)
	defer cancel()

	h.peekKeyOrgID(rc)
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

	keyGroups := splitCSV(rc.Metadata["key_access_groups"])
	if h.accessGroupChecker.IsEnabled() && len(keyGroups) > 0 {
		resolved := h.accessGroupChecker.ResolveAlias(rc.Model, keyGroups)
		if resolved != rc.Model {
			rc.RequestedModel = rc.Model
			rc.SetMetadata("model_alias", rc.Model)
			rc.Model = resolved
			model = resolved
		}
		if _, allowed := h.accessGroupChecker.Check(rc.Model, keyGroups); !allowed {
			writeAnthropicErrorFromError(w, models.ErrForbidden(
				fmt.Sprintf("Model %q is not available for this API key. %s", rc.Model,
					h.accessGroupChecker.DescribeAllowed(keyGroups))))
			return
		}
	}

	provider, upstreamModel, err := h.resolveProviderWithOrgFallback(ctx, rc, orgID, orgCfg, model)
	if err != nil {
		writeAnthropicErrorFromError(w, err)
		return
	}

	// count_tokens skips the pipeline, but not its access checks.
	if apiErr := h.engine.CheckAccess(ctx, rc); apiErr != nil {
		writeAnthropicErrorFromError(w, apiErr)
		return
	}

	// Fast path: native Anthropic provider supports count_tokens.
	if ap, ok := provider.(providers.AnthropicNativeProvider); ok {
		if rc.Metadata["model_alias"] != "" || upstreamModel != model {
			body, err = rewriteRequestModel(body, upstreamModel)
			if err != nil {
				anthropicfmt.WriteError(w, http.StatusBadRequest, "invalid_request_error", "Invalid JSON: "+err.Error())
				return
			}
		}
		anthropicHeaders := make(map[string]string)
		for _, key := range []string{"anthropic-version", "anthropic-beta", "anthropic-dangerous-direct-browser-access"} {
			if v := r.Header.Get(key); v != "" {
				anthropicHeaders[key] = v
			}
		}
		respBody, statusCode, err := ap.CountAnthropicTokens(ctx, body, anthropicHeaders)
		if err != nil {
			writeAnthropicErrorFromError(w, err)
			return
		}
		h.setAgentccHeaders(w, rc)
		if rejection := models.NativeRelayStatusError(statusCode); rejection != nil {
			writeAnthropicErrorFromError(w, rejection)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(statusCode)
		w.Write(respBody)
		return
	}

	// Translation path: count_tokens is not supported for non-Anthropic backends.
	// Token counts are available in the usage block of the actual /v1/messages response.
	h.setAgentccHeaders(w, rc)
	anthropicfmt.WriteError(w, http.StatusNotImplemented, "not_supported_error",
		fmt.Sprintf("count_tokens is not supported for provider %q (api_format is not anthropic). "+
			"Use /v1/messages — token counts are in the response usage block.", rc.Provider))
}

// rewriteRequestModel changes only the routed model while preserving every
// other field of a JSON request body forwarded upstream as-is.
func rewriteRequestModel(body []byte, model string) ([]byte, error) {
	var request map[string]json.RawMessage
	if err := json.Unmarshal(body, &request); err != nil {
		return nil, err
	}
	encodedModel, err := json.Marshal(model)
	if err != nil {
		return nil, err
	}
	request["model"] = encodedModel
	return json.Marshal(request)
}

// ─── Native pass-through helpers (unchanged from original) ───────────────────

func (h *Handlers) handleAnthropicNonStream(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, ap providers.AnthropicNativeProvider, body []byte, headers map[string]string) {
	h.prepareFallbackCandidates(ctx, rc, nil)
	boundFallback := rc.FallbackModel
	var respBody []byte
	var rejection *models.APIError

	callNative := func(ctx context.Context, rc *models.RequestContext, target providers.AnthropicNativeProvider, reqBody []byte) error {
		rejection = nil
		var statusCode int
		var callErr error
		respBody, statusCode, callErr = target.CreateAnthropicMessage(ctx, reqBody, headers)
		if callErr != nil {
			return callErr
		}
		recordServedBy(rc, target)
		if rejection = models.NativeRelayStatusError(statusCode); rejection != nil {
			return rejection
		}
		applyAnthropicUsage(rc, respBody)
		rc.GuardrailResponse = assistantText(anthropicResponseText(respBody))
		setNativeOutputProjection(rc, "anthropic", respBody)
		return nil
	}

	err := h.processTextInspection(ctx, rc, "messages.create", func(ctx context.Context, rc *models.RequestContext) error {
		if resolvedFallbackRefused(rc, boundFallback) {
			return h.callResolvedModelFallbacks(ctx, rc, nil, func(p providers.Provider, upstreamModel string) error {
				if fbAP, ok := p.(providers.AnthropicNativeProvider); ok {
					fbBody, err := rewriteRequestModel(body, upstreamModel)
					if err != nil {
						return err
					}
					return callNative(ctx, rc, fbAP, fbBody)
				}
				rejection = nil
				translator, ok := translation.InboundFor("anthropic")
				if !ok {
					return errFallbackProviderUnsupported
				}
				canonicalReq, _, err := translator.RequestToCanonical(body)
				if err != nil {
					return errFallbackProviderUnsupported
				}
				canonicalReq.TranslatedFrom = "anthropic"
				canonicalReq.Model = upstreamModel
				canonicalReq.Stream = false
				mapping := takeToolNameMapping(canonicalReq)
				noteRouteDrops(w, rc, p, canonicalReq)
				canonicalResp, callErr := p.ChatCompletion(ctx, canonicalReq)
				if callErr != nil {
					return callErr
				}
				recordServedBy(rc, p)
				rc.Response = canonicalResp
				if canonicalResp.Model != "" {
					rc.ResolvedModel = canonicalResp.Model
				}
				wireResp := canonicalResp
				if alias := rc.Metadata["model_alias"]; alias != "" {
					copyResp := *canonicalResp
					copyResp.Model = alias
					wireResp = &copyResp
				}
				var out []byte
				if mapping != nil {
					if mr, ok := translator.(MappingRestorer); ok {
						out, err = mr.ResponseFromCanonicalWithMapping(wireResp, mapping)
					} else {
						out, err = translator.ResponseFromCanonical(wireResp)
					}
				} else {
					out, err = translator.ResponseFromCanonical(wireResp)
				}
				if err != nil {
					return err
				}
				respBody = out
				applyAnthropicUsage(rc, respBody)
				rc.GuardrailResponse = assistantText(anthropicResponseText(respBody))
				setNativeOutputProjection(rc, "anthropic", respBody)
				return nil
			})
		}
		return callNative(ctx, rc, ap, body)
	})
	if err != nil {
		if rejection != nil {
			h.setAgentccHeaders(w, rc)
		}
		writeAnthropicErrorFromError(w, err)
		return
	}

	// A plugin answered it — a cache hit. Its response is canonical.
	if respBody == nil {
		h.writeAnthropicShortCircuit(w, rc)
		return
	}

	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	w.Write(respBody)
}

// applyAnthropicUsage lifts the usage block onto rc. rc.Response is populated
// because that is what the cost plugin prices from; it carries usage only, not
// a translation of the response.
func applyAnthropicUsage(rc *models.RequestContext, respBody []byte) {
	u := anthropicfmt.ExtractUsage(respBody)
	inputTokens, outputTokens := u.PromptTokens, u.CompletionTokens
	if inputTokens > 0 {
		rc.Metadata["input_tokens"] = strconv.Itoa(inputTokens)
	}
	if outputTokens > 0 {
		rc.Metadata["output_tokens"] = strconv.Itoa(outputTokens)
	}
	if resolvedModel := anthropicfmt.ExtractModel(respBody); resolvedModel != "" {
		rc.ResolvedModel = resolvedModel
	}
	if inputTokens == 0 && outputTokens == 0 {
		return
	}
	model := rc.ResolvedModel
	if model == "" {
		model = rc.Model
	}
	rc.Response = &models.ChatCompletionResponse{
		Model: model,
		Usage: u,
	}
}

// writeAnthropicShortCircuit renders a plugin-produced response in Anthropic
// wire format.
func (h *Handlers) writeAnthropicShortCircuit(w http.ResponseWriter, rc *models.RequestContext) {
	translator, ok := translation.InboundFor("anthropic")
	if !ok || rc.Response == nil {
		h.setAgentccHeaders(w, rc)
		anthropicfmt.WriteError(w, http.StatusInternalServerError, "api_error",
			"request was answered internally but the response could not be formatted")
		return
	}
	out, err := translator.ResponseFromCanonical(rc.Response)
	if err != nil {
		h.setAgentccHeaders(w, rc)
		anthropicfmt.WriteError(w, http.StatusInternalServerError, "api_error",
			"failed to format response: "+err.Error())
		return
	}
	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	w.Write(out)
}

func (h *Handlers) handleAnthropicStream(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, ap providers.AnthropicNativeProvider, body []byte, headers map[string]string) {
	h.prepareFallbackCandidates(ctx, rc, nil)
	boundFallback := rc.FallbackModel
	var stream io.ReadCloser
	var rejection *models.APIError
	var canonicalTranslator translation.InboundTranslator
	var canonicalMapping map[string]string
	var canonicalRawCh <-chan models.StreamChunk
	var canonicalErrCh <-chan error
	var canonicalFirst *models.StreamChunk
	var canonicalStreamCtx context.Context
	var canonicalStreamCancel context.CancelFunc
	defer func() {
		if canonicalStreamCancel != nil {
			canonicalStreamCancel()
		}
	}()

	callNative := func(ctx context.Context, rc *models.RequestContext, target providers.AnthropicNativeProvider, reqBody []byte) error {
		rejection = nil
		var statusCode int
		var callErr error
		stream, statusCode, callErr = target.StreamAnthropicMessage(ctx, reqBody, headers)
		if callErr != nil {
			return callErr
		}
		recordServedBy(rc, target)
		if rejection = models.NativeRelayStatusError(statusCode); rejection != nil {
			if stream != nil {
				stream.Close()
				stream = nil
			}
			return rejection
		}
		return nil
	}

	// Post-plugins wait for the close, when the counts are known.
	if err := h.processTextInspection(ctx, rc, "messages.create", func(ctx context.Context, rc *models.RequestContext) error {
		if resolvedFallbackRefused(rc, boundFallback) {
			return h.callResolvedModelFallbacks(ctx, rc, nil, func(p providers.Provider, upstreamModel string) error {
				if fbAP, ok := p.(providers.AnthropicNativeProvider); ok {
					fbBody, err := rewriteRequestModel(body, upstreamModel)
					if err != nil {
						return err
					}
					return callNative(ctx, rc, fbAP, fbBody)
				}
				rejection = nil
				translator, ok := translation.InboundFor("anthropic")
				if !ok {
					return errFallbackProviderUnsupported
				}
				canonicalReq, _, err := translator.RequestToCanonical(body)
				if err != nil {
					return errFallbackProviderUnsupported
				}
				canonicalReq.TranslatedFrom = "anthropic"
				canonicalReq.Model = upstreamModel
				canonicalReq.Stream = true
				mapping := takeToolNameMapping(canonicalReq)
				attemptCtx, attemptCancel := context.WithCancel(ctx)
				noteRouteDrops(w, rc, p, canonicalReq)
				rawCh, errCh := p.StreamChatCompletion(attemptCtx, canonicalReq)
				if rawCh == nil {
					attemptCancel()
					return models.ErrUpstreamProvider(http.StatusBadGateway, "upstream provider returned no stream")
				}
				chunk, err := waitForFirstStreamChunk(attemptCtx, rawCh, errCh)
				if err != nil {
					attemptCancel()
					if attemptCtx.Err() != nil {
						return deadlineAsTimeout(attemptCtx, err)
					}
					return err
				}
				recordServedBy(rc, p)
				canonicalTranslator = translator
				canonicalMapping = mapping
				canonicalRawCh = rawCh
				canonicalErrCh = errCh
				canonicalFirst = chunk
				canonicalStreamCtx = attemptCtx
				canonicalStreamCancel = attemptCancel
				return nil
			})
		}
		return callNative(ctx, rc, ap, body)
	}); err != nil {
		if stream != nil {
			stream.Close()
		}
		if rejection != nil {
			h.setAgentccHeaders(w, rc)
		}
		writeAnthropicErrorFromError(w, err)
		return
	}

	if canonicalFirst != nil {
		h.relayAnthropicCanonicalStream(ctx, canonicalStreamCtx, canonicalStreamCancel, w, rc, canonicalTranslator, canonicalMapping, canonicalRawCh, canonicalErrCh, canonicalFirst)
		return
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
	defer stream.Close()

	// Without this the stream would be priced at zero and logged as such.
	var usage anthropicfmt.StreamUsageScanner
	var streamed streamedChars
	finalize := func(detach bool) {
		applyAnthropicStreamUsage(rc, &usage, streamed)
		pluginCtx := ctx
		if detach {
			pluginCtx = context.Background()
		}
		h.engine.RunPostPlugins(pluginCtx, rc)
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

	reportError := func(err error) {
		if apiErr := streamEndError(ctx, err); apiErr != nil {
			writeAnthropicStreamError(w, flusher, rc, apiErr)
		}
	}

	// Relay the stream one event at a time, each as it arrived. The boundaries
	// let the relay act on message_stop and on an error event the upstream sends.
	events := streaming.NewEventReader(stream)
	observeUsage := func(ev streaming.Event) {
		if ev.Name == "message_start" || ev.Name == "message_delta" || ev.Name == "" {
			usage.Observe(ev.Data())
		}
	}
	for {
		ev, readErr := events.Next()
		observeUsage(ev)
		if readErr != nil && readErr != io.EOF {
			// The event the error cut off is not forwarded: run into the error
			// event, it would hide that event from the client's parser.
			slog.Warn("error reading anthropic stream", "request_id", rc.RequestID, "error", readErr)
			reportError(readErr)
			break
		}
		data := ev.Data()
		if apiErr := nativeStreamError(ev.Name, data); apiErr != nil {
			reportError(apiErr)
			// Collect usage through message_stop; later bytes are only drained.
			for ev.Name != "message_stop" && readErr == nil && ctx.Err() == nil {
				ev, readErr = events.Next()
				observeUsage(ev)
			}
			if ev.Name == "message_stop" && readErr == nil {
				drain(stream)
			}
			break
		}
		if ev.Name == "content_block_delta" {
			streamed.addEvent(data)
		}
		if ev.Name == "message_stop" && (readErr == nil || json.Valid(data)) {
			endRelay(ctx, w, flusher, rc, ev, stream, finalize)
			return
		}
		if len(ev.Raw) > 0 {
			if _, writeErr := w.Write(ev.Raw); writeErr != nil {
				slog.Warn("error writing anthropic stream", "request_id", rc.RequestID, "error", writeErr)
				// Client gone, tokens still spent — detach from its context.
				finalize(true)
				return
			}
			flusher.Flush()
		}
		if readErr == io.EOF {
			finalize(false)
			return
		}
		if ctx.Err() != nil {
			reportError(ctx.Err())
			break
		}
	}
	finalize(ctx.Err() != nil)
}

// writeAnthropicStreamError reports a failure inside a stream that has already
// answered 200, and records it, so the request is logged as the failure it was.
func writeAnthropicStreamError(w http.ResponseWriter, flusher http.Flusher, rc *models.RequestContext, apiErr *models.APIError) {
	rc.AddError(apiErr)
	if _, err := w.Write(anthropicfmt.StreamErrorEvent(apiErr)); err == nil {
		flusher.Flush()
	}
}

// applyAnthropicStreamUsage moves collected counts onto rc. A stream cut
// before message_delta has only message_start's placeholder output_tokens, so
// its output is estimated from what was relayed.
func applyAnthropicStreamUsage(rc *models.RequestContext, usage *anthropicfmt.StreamUsageScanner, streamed streamedChars) {
	if model := usage.Model(); model != "" {
		rc.ResolvedModel = model
	}
	u, ok := usage.Usage()
	if (ok || streamed > 0) && !usage.Finished() {
		u.CompletionTokens = estimatedTokens(int(streamed))
		u.TotalTokens = u.PromptTokens + u.CompletionTokens
		rc.Metadata[usageEstimatedKey] = "true"
		ok = true
	}
	inputTokens, outputTokens := u.PromptTokens, u.CompletionTokens
	if !ok {
		// Leave rc.Response nil so the cost plugin skips it — a gap is honest
		// where a zero is not.
		return
	}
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
	rc.Response = &models.ChatCompletionResponse{
		Model: model,
		Usage: u,
	}
}

// ─── Translation-path helpers ─────────────────────────────────────────────────

// handleAnthropicNonStreamViaCanonical routes a non-streaming Anthropic
// request through the canonical provider interface.
func (h *Handlers) handleAnthropicNonStreamViaCanonical(
	ctx context.Context,
	w http.ResponseWriter,
	rc *models.RequestContext,
	provider providers.Provider,
	translator translation.InboundTranslator,
	canonicalReq *models.ChatCompletionRequest,
) {
	// Without this the pipeline sees a nil rc.Request.
	rc.Request = canonicalReq
	h.prepareFallbackCandidates(ctx, rc, nil)
	boundFallback := rc.FallbackModel
	originalModel := canonicalReq.Model
	mapping := takeToolNameMapping(canonicalReq)

	var canonicalResp *models.ChatCompletionResponse
	callCanonical := func(ctx context.Context, rc *models.RequestContext, target providers.Provider) error {
		noteRouteDrops(w, rc, target, canonicalReq)
		var callErr error
		canonicalResp, callErr = target.ChatCompletion(ctx, canonicalReq)
		if callErr != nil {
			return callErr
		}
		recordServedBy(rc, target)
		rc.Response = canonicalResp
		return nil
	}
	err := h.processTextInspection(ctx, rc, "messages.create", func(ctx context.Context, rc *models.RequestContext) error {
		if resolvedFallbackRefused(rc, boundFallback) {
			err := h.callResolvedModelFallbacks(ctx, rc, nil, func(p providers.Provider, upstreamModel string) error {
				canonicalReq.Model = upstreamModel
				return callCanonical(ctx, rc, p)
			})
			if err != nil {
				canonicalReq.Model = originalModel
			}
			return err
		}
		return callCanonical(ctx, rc, provider)
	})
	if err != nil {
		var apiErr *models.APIError
		if errors.As(err, &apiErr) {
			status, body, ct := inspectionErrorFromCanonical(w, translator, apiErr)
			h.setAgentccHeaders(w, rc)
			w.Header().Set("Content-Type", ct)
			w.WriteHeader(status)
			w.Write(body)
			return
		}
		status, body, ct := inspectionErrorFromCanonical(w, translator, &models.APIError{
			Status:  http.StatusBadGateway,
			Type:    models.ErrTypeServer,
			Message: err.Error(),
		})
		h.setAgentccHeaders(w, rc)
		w.Header().Set("Content-Type", ct)
		w.WriteHeader(status)
		w.Write(body)
		return
	}

	// A plugin answered instead of the provider — a cache hit.
	if canonicalResp == nil {
		canonicalResp = rc.Response
	}
	if canonicalResp == nil {
		status, errBody, ct := inspectionErrorFromCanonical(w, translator, &models.APIError{
			Status:  http.StatusInternalServerError,
			Type:    models.ErrTypeServer,
			Message: "no response from provider",
		})
		h.setAgentccHeaders(w, rc)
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

	if mapping != nil {
		if mr, ok := translator.(MappingRestorer); ok {
			respBody, marshalErr = mr.ResponseFromCanonicalWithMapping(canonicalResp, mapping)
		} else {
			respBody, marshalErr = translator.ResponseFromCanonical(canonicalResp)
		}
	} else {
		respBody, marshalErr = translator.ResponseFromCanonical(canonicalResp)
	}

	if marshalErr != nil {
		status, errBody, ct := inspectionErrorFromCanonical(w, translator, &models.APIError{
			Status:  http.StatusInternalServerError,
			Type:    models.ErrTypeServer,
			Message: "failed to format response: " + marshalErr.Error(),
		})
		h.setAgentccHeaders(w, rc)
		w.Header().Set("Content-Type", ct)
		w.WriteHeader(status)
		w.Write(errBody)
		return
	}

	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	w.Write(respBody)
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
) {
	rc.Request = canonicalReq
	h.prepareFallbackCandidates(ctx, rc, nil)
	boundFallback := rc.FallbackModel
	originalModel := canonicalReq.Model
	mapping := takeToolNameMapping(canonicalReq)
	streamCtx, streamCancel := context.WithCancel(ctx)
	defer streamCancel()

	var rawChunkCh <-chan models.StreamChunk
	var errCh <-chan error
	var firstChunk *models.StreamChunk

	startStream := func(ctx context.Context, rc *models.RequestContext, target providers.Provider) error {
		// Do not commit a 200/SSE response until the upstream has actually
		// produced a chunk. Vertex can terminate before its first chunk (for
		// example, an unexpected EOF), which must remain a retryable HTTP error.
		noteRouteDrops(w, rc, target, canonicalReq)
		for attempt := 0; attempt < 2; attempt++ {
			rawChunkCh, errCh = target.StreamChatCompletion(streamCtx, canonicalReq)
			if rawChunkCh == nil {
				return models.ErrUpstreamProvider(http.StatusBadGateway, "upstream provider returned no stream")
			}
			chunk, err := waitForFirstStreamChunk(streamCtx, rawChunkCh, errCh)
			if err == nil {
				firstChunk = chunk
				recordServedBy(rc, target)
				return nil
			}
			// A stream that never started because the deadline passed is a
			// timeout: answer 504 now rather than retry or report a bare
			// context error as a 500.
			if streamCtx.Err() != nil {
				return deadlineAsTimeout(streamCtx, err)
			}
			var apiErr *models.APIError
			if attempt == 1 || !errors.As(err, &apiErr) || (apiErr.Status != http.StatusBadGateway && apiErr.Status != http.StatusGatewayTimeout) {
				return err
			}
			select {
			case <-streamCtx.Done():
				return deadlineAsTimeout(streamCtx, streamCtx.Err())
			case <-time.After(250 * time.Millisecond):
			}
		}
		return models.ErrInternal("upstream stream did not start")
	}

	// Pre-plugins run before the upstream stream opens; post-plugins wait for
	// the final chunk, which is where usage arrives.
	if err := h.processTextInspection(ctx, rc, "messages.create", func(ctx context.Context, rc *models.RequestContext) error {
		if resolvedFallbackRefused(rc, boundFallback) {
			err := h.callResolvedModelFallbacks(ctx, rc, nil, func(p providers.Provider, upstreamModel string) error {
				canonicalReq.Model = upstreamModel
				return startStream(ctx, rc, p)
			})
			if err != nil {
				canonicalReq.Model = originalModel
			}
			return err
		}
		return startStream(ctx, rc, provider)
	}); err != nil {
		writeAnthropicErrorFromError(w, err)
		return
	}

	if rc.Flags.ShortCircuited && rc.Response != nil {
		// Answered by a plugin, returned as JSON — the canonical chat handler
		// does the same for a cache hit on a streaming request.
		h.writeAnthropicShortCircuit(w, rc)
		return
	}
	if rawChunkCh == nil || firstChunk == nil {
		writeAnthropicErrorFromError(w, models.ErrInternal("no stream from provider"))
		return
	}
	h.relayAnthropicCanonicalStream(ctx, streamCtx, streamCancel, w, rc, translator, mapping, rawChunkCh, errCh, firstChunk)
}

func (h *Handlers) relayAnthropicCanonicalStream(
	ctx context.Context,
	streamCtx context.Context,
	streamCancel context.CancelFunc,
	w http.ResponseWriter,
	rc *models.RequestContext,
	translator translation.InboundTranslator,
	mapping map[string]string,
	rawChunkCh <-chan models.StreamChunk,
	errCh <-chan error,
	firstChunk *models.StreamChunk,
) {
	// Reinsert the already-observed first chunk for the usage tee and
	// Anthropic translator. Stop forwarding promptly if the client leaves.
	startedChunks := make(chan models.StreamChunk)
	go func() {
		defer close(startedChunks)
		select {
		case startedChunks <- *firstChunk:
		case <-streamCtx.Done():
			return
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
	// translated SSE bytes.
	chunkCh, usageCh := teeStreamUsage(streamCtx, startedChunks)
	if alias := rc.Metadata["model_alias"]; alias != "" {
		chunkCh = rewriteStreamModel(streamCtx, chunkCh, alias)
	}

	// Must be reached from every exit below — the tokens were spent either way.
	finalize := func(detach bool) {
		applyCanonicalStreamUsage(rc, usageCh)
		pluginCtx := ctx
		if detach {
			pluginCtx = context.Background()
		}
		h.engine.RunPostPlugins(pluginCtx, rc)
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
			StreamEventsFromCanonicalWithMapping(ctx context.Context, chunks <-chan models.StreamChunk, mapping map[string]string) (<-chan []byte, <-chan error)
		}
		if smr, ok := translator.(streamMappingRestorer); ok {
			eventCh, translatorErrCh = smr.StreamEventsFromCanonicalWithMapping(streamCtx, chunkCh, mapping)
		} else {
			eventCh, translatorErrCh = translator.StreamEventsFromCanonical(streamCtx, chunkCh)
		}
	} else {
		eventCh, translatorErrCh = translator.StreamEventsFromCanonical(streamCtx, chunkCh)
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
	flusher.Flush()

	// Drain events and errors concurrently.
	// translatorErrCh closes last; eventCh closes before or with it.
	for {
		select {
		case <-ctx.Done():
			if apiErr := streamEndError(ctx, ctx.Err()); apiErr != nil {
				writeAnthropicStreamError(w, flusher, rc, apiErr)
			}
			finalize(true)
			return

		case event, ok := <-eventCh:
			if !ok {
				// Event channel closed — translator is done.
				eventCh = nil
				break
			}
			if bytes.HasPrefix(event, []byte("event: message_stop\n")) {
				// The translator sends message_stop whenever the chunk channel
				// closes, after a provider error or the deadline too.
				if apiErr, finished := closedStreamError(ctx, errCh); !finished {
					if apiErr != nil {
						writeAnthropicStreamError(w, flusher, rc, apiErr)
					}
					finalize(ctx.Err() != nil)
					return
				}
				// message_stop is the terminal Anthropic event. Some upstream
				// providers leave an auxiliary channel open after their finish
				// reason, so waiting for every channel keeps the HTTP body open.
				streamCancel()
				stop, _ := streaming.NewEventReader(bytes.NewReader(event)).Next()
				endRelay(ctx, w, flusher, rc, stop, nil, finalize)
				return
			}
			if _, writeErr := w.Write(event); writeErr != nil {
				slog.Warn("error writing translated anthropic stream", "request_id", rc.RequestID, "error", writeErr)
				finalize(true)
				return
			}
			flusher.Flush()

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
				slog.Warn("translator stream error", "request_id", rc.RequestID, models.ErrorTypeAttr(err))
				// The translator reports on errs first, then queues its own
				// error event. Forward what it queued, or the client never
				// learns why the stream ended.
				rc.AddError(models.ErrUpstreamProvider(0, "translating the stream: "+err.Error()))
				if eventCh != nil {
					for event := range eventCh {
						if _, writeErr := w.Write(event); writeErr != nil {
							break
						}
					}
					flusher.Flush()
				}
				finalize(false)
				return
			}

		case err, ok := <-errCh:
			if !ok {
				errCh = nil
				break
			}
			if err != nil {
				slog.Warn("provider stream error", "request_id", rc.RequestID, "error", rc.LoggedError(err))
				if apiErr := streamEndError(ctx, err); apiErr != nil {
					writeAnthropicStreamError(w, flusher, rc, apiErr)
				}
				finalize(false)
				return
			}
		}

		// Once every channel is drained, we're done.
		if eventCh == nil && errCh == nil && translatorErrCh == nil {
			finalize(false)
			return
		}
	}
}

// deadlineAsTimeout is err, for a stream that could not start before ctx
// ended, as the gateway timeout it is when ctx reached its deadline. When the
// client left instead, nobody is reading, and err is returned as it is.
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

// streamUsage is what a finished stream reported about itself, and how much
// output it carried.
type streamUsage struct {
	usage, provisional *models.Usage
	model              string
	chars              streamedChars
}

func (s *streamUsage) observe(chunk models.StreamChunk) {
	s.chars.addChunk(chunk)
	s.observeCounts(chunk)
	if chunk.Model != "" {
		s.model = chunk.Model
	}
}

func (s *streamUsage) observeCounts(chunk models.StreamChunk) {
	if chunk.ProvisionalUsage != nil {
		s.provisional = chunk.ProvisionalUsage
	}
	if chunk.Usage != nil {
		s.usage = chunk.Usage
	}
}

func (s *streamUsage) accounted(rc *models.RequestContext) *models.Usage {
	if s.usage != nil {
		return s.usage
	}
	if s.provisional != nil {
		u := *s.provisional
		if u.PromptTokens == 0 {
			u.PromptTokens = chatPromptTokens(rc.Request)
		}
		u.CompletionTokens = estimatedTokens(int(s.chars))
		u.TotalTokens = u.PromptTokens + u.CompletionTokens
		rc.Metadata[usageEstimatedKey] = "true"
		return &u
	}
	if s.chars > 0 {
		return estimatedStreamUsage(rc, chatPromptTokens(rc.Request), s.chars)
	}
	return nil
}

// teeStreamUsage passes chunks through untouched, keeping the last usage and
// model. The result travels on a channel so reading it after the drain loop is
// ordered against the goroutine that wrote it.
func teeStreamUsage(ctx context.Context, in <-chan models.StreamChunk, initial ...models.StreamChunk) (<-chan models.StreamChunk, <-chan streamUsage) {
	out := make(chan models.StreamChunk, len(initial))
	done := make(chan streamUsage, 1)

	go func() {
		var seen streamUsage
		defer func() {
			done <- seen
			close(done)
			close(out)
		}()
		// The first chunk may already have been read to check stream startup.
		for _, chunk := range initial {
			seen.observe(chunk)
			out <- chunk // Buffered for exactly these initial chunks.
		}
		for chunk := range in {
			seen.observe(chunk)
			select {
			case out <- chunk:
			case <-ctx.Done():
				// The consumer is gone — the translator returns on ctx.Done
				// without draining. Forwarding would park here forever while
				// finalize waits on the usage channel, leaking both goroutines
				// and the provider stream. Keep draining so the counts still
				// arrive, just stop forwarding.
				for c := range in {
					seen.observe(c)
				}
				return
			}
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

// applyCanonicalStreamUsage moves a finished stream's usage onto rc. A stream
// that relayed output without usage is estimated; one that relayed nothing is
// left nil, so the cost plugin skips rather than bills zero.
func applyCanonicalStreamUsage(rc *models.RequestContext, usageCh <-chan streamUsage) {
	seen := <-usageCh
	if seen.model != "" {
		rc.ResolvedModel = seen.model
	}
	seen.usage = seen.accounted(rc)
	if seen.usage == nil {
		return
	}
	if seen.usage.PromptTokens > 0 {
		rc.Metadata["input_tokens"] = strconv.Itoa(seen.usage.PromptTokens)
	}
	if seen.usage.CompletionTokens > 0 {
		rc.Metadata["output_tokens"] = strconv.Itoa(seen.usage.CompletionTokens)
	}
	model := rc.ResolvedModel
	if model == "" {
		model = rc.Model
	}
	usage := *seen.usage
	if usage.TotalTokens == 0 {
		// Providers vary on whether they send it; the native paths always fill
		// it, so do the same here rather than diverge.
		usage.TotalTokens = usage.PromptTokens + usage.CompletionTokens
	}
	rc.Response = &models.ChatCompletionResponse{Model: model, Usage: &usage}
}

// setUsageResponse gives the post-plugins the minimal canonical response they
// price from. The dialect handlers forward native bytes and never build one.
func setUsageResponse(rc *models.RequestContext, promptTokens, completionTokens int) {
	model := rc.ResolvedModel
	if model == "" {
		model = rc.Model
	}
	rc.Response = &models.ChatCompletionResponse{
		Model: model,
		Usage: &models.Usage{
			PromptTokens:     promptTokens,
			CompletionTokens: completionTokens,
			TotalTokens:      promptTokens + completionTokens,
		},
	}
}

// noteRouteDrops rebuilds the serving attempt's notes after routing and pre-plugins.
// A fallback must not inherit warnings or a cache marker from a prior attempt.
func noteRouteDrops(w http.ResponseWriter, rc *models.RequestContext, provider providers.Provider, req *models.ChatCompletionRequest) {
	var drops []string
	rc.ChatRoute = ""
	if p, ok := provider.(interface {
		ChatRouteDrops(*models.ChatCompletionRequest) (models.ChatRoute, []string)
	}); ok {
		rc.ChatRoute, drops = p.ChatRouteDrops(req)
	}
	joined := rc.SetRouteDrops(models.RouteNotes(req, drops))
	// Async/scheduled requests have no response writer at dispatch time.
	if w == nil {
		return
	}
	if joined == "" {
		w.Header().Del("x-agentcc-translation-drops")
		return
	}
	w.Header().Set("x-agentcc-translation-drops", joined)
}
