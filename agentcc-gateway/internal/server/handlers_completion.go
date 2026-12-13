package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

// TextCompletion handles POST /v1/completions.
// Converts the legacy text completion format to chat format internally,
// then converts the response back to the legacy format.
func (h *Handlers) TextCompletion(w http.ResponseWriter, r *http.Request) {
	rc := models.AcquireRequestContext()
	defer rc.Release()

	rc.RequestID = models.GetRequestID(r.Context())
	rc.TraceID = w.Header().Get("x-agentcc-trace-id")
	rc.EndpointType = "completion"
	rc.RequestHeaders = cloneRequestHeaders(r)
	body, err := io.ReadAll(io.LimitReader(r.Body, h.maxBodySize+1))
	if err != nil {
		models.WriteError(w, models.ErrBadRequest("read_error", "Failed to read request body"))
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

	var req models.CompletionRequest
	if err := json.Unmarshal(body, &req); err != nil {
		models.WriteError(w, models.ErrBadRequest("invalid_json", "Invalid JSON in request body: "+err.Error()))
		return
	}

	// Validate required fields.
	if req.Model == "" {
		models.WriteError(w, models.ErrBadRequest("missing_model", "model is required"))
		return
	}
	if req.Prompt == nil || len(req.Prompt) == 0 {
		models.WriteError(w, models.ErrBadRequest("missing_prompt", "prompt is required"))
		return
	}

	// Convert to chat format internally as a fallback for providers that don't
	// implement nativeTextCompletionProvider. If the resolved provider IS an
	// OpenAI-compat provider, we forward the raw CompletionRequest to upstream
	// /v1/completions instead (see handleCompletionNative below). Required for
	// legacy-only models like gpt-3.5-turbo-instruct which reject
	// /v1/chat/completions with "not a chat model".
	chatReq := req.ToChatRequest()

	rc.Model = req.Model
	rc.Request = chatReq
	if _, inspectable := textInputMessages(req.Prompt); !inspectable {
		rc.GuardrailInputUnsupported = "completion prompt is not inspectable text"
	}
	rc.IsStream = req.Stream
	rc.UserID = req.User

	// Extract client IP for audit.
	rc.Metadata["client_ip"] = h.clientIP(r)

	setAuthMetadataFromRequest(rc, r)

	// Caller dimensions, from the x-agentcc-metadata header.
	applyCallerMetadata(rc, r, nil)
	if sid := r.Header.Get("x-agentcc-session-id"); sid != "" {
		if len(sid) > maxSessionIDLen {
			models.WriteError(w, models.ErrBadRequest("session_id_too_long",
				fmt.Sprintf("x-agentcc-session-id exceeds maximum length of %d characters", maxSessionIDLen)))
			return
		}
		rc.SessionID = sid
	}

	// Extract guardrail policy override header.
	if v := r.Header.Get("X-Guardrail-Policy"); v != "" {
		rc.Metadata["x-guardrail-policy"] = v
	}

	applyCacheHeaders(rc, r)

	// Mark this as a completions-format request for downstream.
	rc.Metadata["endpoint_format"] = "completions"

	// Resolve timeout.
	timeout := h.resolveTimeout(rc, r)
	ctx, cancel := context.WithTimeout(r.Context(), timeout)
	defer cancel()
	rc.Metadata["timeout_ms"] = fmt.Sprintf("%d", timeout.Milliseconds())

	// Peek key org_id before resolving org config (same as ChatCompletion).
	h.peekKeyOrgID(rc)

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

	// Resolve provider.
	provider, upstreamModel, err := h.resolveProviderForOrg(ctx, rc, req.Model, orgCfg)
	if err != nil {
		// If global registry doesn't know this model, try org provider model lists.
		if orgCfg != nil && orgID != "" && h.orgProviderCache != nil {
			if orgP, providerID := h.resolveOrgProvider(orgID, orgCfg, req.Model); orgP != nil {
				provider = orgP
				rc.Provider = providerID
				rc.Metadata["org_provider"] = "true"
				err = nil
			}
		}
		if err != nil {
			models.WriteErrorFromError(w, err)
			return
		}
	} else {
		req.Model = upstreamModel
		chatReq.Model = upstreamModel
		if shouldApplyOrgProviderOverride(rc) {
			provider = h.applyOrgProviderOverride(orgID, orgCfg, rc.Provider, provider)
		}
	}

	// Enforce the key's provider list. The auth plugin has not run yet, so the
	// list is read from the key store.
	if rc.Provider != "" && !h.keyProviderAllowed(rc, rc.Provider) {
		models.WriteError(w, models.ErrForbidden("API key does not have access to provider: "+rc.Provider))
		return
	}

	// Native passthrough: OpenAI-compat providers get the legacy /v1/completions
	// request forwarded verbatim so legacy-only models (gpt-3.5-turbo-instruct,
	// davinci-002, babbage-002) work. Other providers fall back to
	// chat-translation. Streaming isn't implemented for the native path yet;
	// rather than silently chat-translating a legacy model and hitting the
	// upstream's "not a chat model" error, we reject upfront.
	if req.Stream {
		if isLegacyCompletionModel(req.Model) {
			models.WriteError(w, &models.APIError{
				Status:  http.StatusNotImplemented,
				Type:    models.ErrTypeServer,
				Code:    "streaming_not_supported",
				Message: fmt.Sprintf("Model %q only supports non-streaming /v1/completions. Set stream=false or use /v1/chat/completions with a chat-capable model.", req.Model),
			})
			return
		}
		h.handleCompletionStream(ctx, w, rc, provider)
	} else if native, ok := provider.(nativeTextCompletionProvider); ok {
		// This path forwards req, not rc.Request. Only selected checks inspect
		// immutable original content; legacy org/static checks keep their working
		// projection and remediation sequence. Streaming/non-native paths are mutable.
		rc.GuardrailInspectionOnly = true
		if messages, inspectable := textInputMessages(req.Prompt); inspectable {
			// Keep ToChatRequest's joined prompt for legacy org/static checks.
			// Selected checks additionally inspect every prompt and the native suffix,
			// without changing either that legacy view or the forwarded request.
			selected := *rc.Request
			selected.Messages = messages
			if req.Suffix != "" {
				selected.Messages = append(selected.Messages, textMessage("user", req.Suffix))
			}
			rc.SelectedGuardrailRequest = &selected
		} else {
			rc.GuardrailInputUnsupported = "native completion prompt is not text; token IDs and unsupported input forms cannot be inspected"
		}
		h.handleCompletionNative(ctx, w, rc, native, &req)
	} else {
		h.handleCompletionNonStream(ctx, w, rc, provider)
	}

}

// nativeTextCompletionProvider is implemented by providers that can serve
// /v1/completions directly (currently only the openai-compat provider).
type nativeTextCompletionProvider interface {
	providers.Provider
	TextCompletion(ctx context.Context, req *models.CompletionRequest) (*models.CompletionResponse, error)
}

// isLegacyCompletionModel returns true for models that only expose the
// legacy /v1/completions surface and reject /v1/chat/completions.
func isLegacyCompletionModel(model string) bool {
	switch model {
	case "gpt-3.5-turbo-instruct", "gpt-3.5-turbo-instruct-0914",
		"davinci-002", "babbage-002":
		return true
	}
	return false
}

// handleCompletionNative forwards the raw legacy request to the provider's
// upstream /v1/completions endpoint. The wire response sent to the caller is
// the native CompletionResponse shape, but rc.Response is populated with an
// equivalent ChatCompletionResponse so downstream post-plugins
// (cost/credits/logging/prometheus) that key off rc.Response.Usage and
// rc.Response.Model keep working uniformly — they don't need to branch on
// completion vs chat format. The legacy response contains choice zero only;
// selected policies receive every choice through their separate output view.
func (h *Handlers) handleCompletionNative(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, provider nativeTextCompletionProvider, req *models.CompletionRequest) {
	h.prepareFallbackCandidates(ctx, rc, nil)
	boundFallback := rc.FallbackModel
	var nativeResp *models.CompletionResponse

	callNative := func(ctx context.Context, rc *models.RequestContext, target nativeTextCompletionProvider, callReq *models.CompletionRequest) error {
		lease, err := h.admitDirectProvider(ctx, h.healthMonitor.CircuitBreakerRegistry(), rc, rc.Provider, target)
		if err != nil {
			return err
		}
		defer lease.Abandon()
		start := time.Now()
		resp, err := target.TextCompletion(ctx, callReq)
		lease.Complete(ctx, err)
		h.recordProviderOutcome(ctx, target, time.Since(start), err)
		if err != nil {
			return err
		}
		recordServedBy(rc, target)
		nativeResp = resp
		text, finish := "", ""
		if len(resp.Choices) > 0 {
			text, finish = resp.Choices[0].Text, resp.Choices[0].FinishReason
		}
		rc.Response = &models.ChatCompletionResponse{
			ID:      resp.ID,
			Object:  "chat.completion",
			Created: resp.Created,
			Model:   resp.Model,
			Choices: []models.Choice{{
				Index: 0, Message: textMessage("assistant", text), FinishReason: finish,
			}},
			Usage:             resp.Usage,
			SystemFingerprint: resp.SystemFingerprint,
		}
		selected := *rc.Response
		selected.Choices = make([]models.Choice, 0, len(resp.Choices))
		for _, choice := range resp.Choices {
			selected.Choices = append(selected.Choices, models.Choice{
				Index: choice.Index, Message: textMessage("assistant", choice.Text),
				FinishReason: choice.FinishReason, Logprobs: choice.Logprobs,
			})
		}
		rc.SelectedGuardrailResponse = &selected
		rc.ResolvedModel = resp.Model
		return nil
	}

	providerCall := func(ctx context.Context, rc *models.RequestContext) error {
		if resolvedFallbackRefused(rc, boundFallback) {
			return h.callResolvedModelFallbacks(ctx, rc, nil, func(p providers.Provider, upstreamModel string) error {
				if np, ok := p.(nativeTextCompletionProvider); ok {
					fbReq := *req
					fbReq.Model = upstreamModel
					return callNative(ctx, rc, np, &fbReq)
				}
				lease, err := h.admitDirectProvider(ctx, h.healthMonitor.CircuitBreakerRegistry(), rc, rc.Provider, p)
				if err != nil {
					return err
				}
				defer lease.Abandon()
				resp, err := h.callChatProvider(ctx, p, rc.Request)
				lease.Complete(ctx, err)
				if err != nil {
					return err
				}
				recordServedBy(rc, p)
				rc.Response = resp
				rc.ResolvedModel = resp.Model
				nativeResp = models.CompletionResponseFromChat(resp)
				return nil
			})
		}
		return callNative(ctx, rc, provider, req)
	}

	if err := h.processTextInspection(ctx, rc, "completions.create", providerCall); err != nil {
		models.WriteErrorFromError(w, err)
		return
	}

	if nativeResp == nil {
		models.WriteError(w, models.ErrInternal("no response from provider"))
		return
	}

	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(nativeResp)
}

func (h *Handlers) handleCompletionNonStream(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, provider providers.Provider) {
	h.prepareFallbackCandidates(ctx, rc, nil)
	boundFallback := rc.FallbackModel
	call := func(ctx context.Context, rc *models.RequestContext, target providers.Provider) error {
		lease, err := h.admitDirectProvider(ctx, h.healthMonitor.CircuitBreakerRegistry(), rc, rc.Provider, target)
		if err != nil {
			return err
		}
		defer lease.Abandon()
		resp, err := h.callChatProvider(ctx, target, rc.Request)
		lease.Complete(ctx, err)
		if err != nil {
			return err
		}
		recordServedBy(rc, target)
		rc.Response = resp
		rc.ResolvedModel = resp.Model
		return nil
	}
	providerCall := func(ctx context.Context, rc *models.RequestContext) error {
		if resolvedFallbackRefused(rc, boundFallback) {
			return h.callResolvedModelFallbacks(ctx, rc, nil, func(p providers.Provider, _ string) error {
				return call(ctx, rc, p)
			})
		}
		return call(ctx, rc, provider)
	}

	if err := h.processTextInspection(ctx, rc, "completions.create", providerCall); err != nil {
		models.WriteErrorFromError(w, err)
		return
	}

	if rc.Response == nil {
		models.WriteError(w, models.ErrInternal("no response from provider"))
		return
	}

	// Convert chat response to legacy completion format.
	completionResp := models.CompletionResponseFromChat(rc.Response)

	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(completionResp)
}

func (h *Handlers) handleCompletionStream(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, provider providers.Provider) {
	sseWriter := streaming.NewSSEWriter(w)
	if sseWriter == nil {
		models.WriteError(w, models.ErrInternal("streaming not supported by server"))
		return
	}

	h.prepareFallbackCandidates(ctx, rc, nil)
	boundFallback := rc.FallbackModel
	servingProvider := provider

	var chunks <-chan models.StreamChunk
	var errCh <-chan error
	var upstreamStart time.Time
	var lease *routing.ProbeLease
	streamCtx, streamCancel := context.WithCancel(ctx)
	defer func() {
		lease.Abandon()
		cancelAndDrainStream(streamCancel, chunks)
	}()

	providerCall := func(ctx context.Context, rc *models.RequestContext) error {
		if resolvedFallbackRefused(rc, boundFallback) {
			return h.callResolvedModelFallbacks(ctx, rc, nil, func(p providers.Provider, upstreamModel string) error {
				if isLegacyCompletionModel(upstreamModel) {
					return errFallbackProviderUnsupported
				}
				admitted, err := h.admitDirectProvider(ctx, h.healthMonitor.CircuitBreakerRegistry(), rc, rc.Provider, p)
				if err != nil {
					return err
				}
				start := time.Now()
				c, e := p.StreamChatCompletion(streamCtx, rc.Request)
				if c == nil {
					err := models.ErrInternal("no stream from provider")
					admitted.Complete(ctx, err)
					h.recordProviderOutcome(ctx, p, time.Since(start), err)
					return err
				}
				lease, upstreamStart, chunks, errCh, servingProvider = admitted, start, c, e, p
				recordServedBy(rc, p)
				return nil
			})
		}
		var err error
		lease, err = h.admitDirectProvider(ctx, h.healthMonitor.CircuitBreakerRegistry(), rc, rc.Provider, provider)
		if err != nil {
			return err
		}
		upstreamStart = time.Now()
		chunks, errCh = provider.StreamChatCompletion(streamCtx, rc.Request)
		// Sample here: after Process, a nil stream can also mean a pre-plugin
		// short-circuited and the provider was never called.
		if chunks == nil {
			err := models.ErrInternal("no stream from provider")
			lease.Complete(ctx, err)
			h.recordProviderOutcome(ctx, provider, time.Since(upstreamStart), err)
		} else {
			recordServedBy(rc, provider)
		}
		return nil
	}

	if err := h.processTextInspection(ctx, rc, "completions.create", providerCall); err != nil {
		// A pre-plugin's refusal — auth, rate limit, budget — keeps its status.
		models.WriteErrorFromError(w, err)
		return
	}

	if rc.Flags.ShortCircuited && rc.Response != nil {
		completionResp := models.CompletionResponseFromChat(rc.Response)
		h.setAgentccHeaders(w, rc)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		json.NewEncoder(w).Encode(completionResp)
		return
	}

	if chunks == nil {
		models.WriteError(w, models.ErrInternal("no stream from provider"))
		return
	}

	// Track last usage from stream chunks for post-plugin cost/credits tracking.
	var seen streamUsage
	capture := newStreamCapture(h.captureStreamContent)

	// finalizeStream populates rc.Response with accumulated usage and runs
	// post-plugins (cost, credits, logging). Must be called before every return.
	finalizeStream := func(detach bool) {
		// Keep the legacy no-report case distinct from an unfinished report.
		usage := seen.usage
		if usage == nil && seen.provisional != nil {
			usage = seen.accounted(rc)
		}
		rc.Response = &models.ChatCompletionResponse{
			Object: "chat.completion",
			Model:  rc.ResolvedModel,
			Usage:  usage,
		}
		capture.applyTo(rc.Response)
		pluginCtx := ctx
		if detach {
			pluginCtx = context.Background()
		}
		h.engine.RunPostPlugins(pluginCtx, rc)
	}

	// The provider asks for usage on every stream, so the cost is known; the
	// chunk that carries it goes to the client only if the client asked too.
	clientWantsUsage := rc.Request.StreamOptions != nil && rc.Request.StreamOptions.IncludeUsage

	// relay sends one chunk on as a legacy completion chunk; false ends the stream.
	relay := func(chunk models.StreamChunk) bool {
		if len(chunk.Choices) > 0 && rc.ResolvedModel == "" {
			rc.ResolvedModel = chunk.Model
		}
		seen.observe(chunk)
		capture.observe(chunk)
		if len(chunk.Choices) == 0 && chunk.Usage != nil && !clientWantsUsage {
			return true
		}

		data, err := json.Marshal(models.CompletionStreamChunkFromChat(chunk))
		if err != nil {
			slog.Warn("error marshaling completion stream chunk",
				"request_id", rc.RequestID,
				"error", err,
			)
			return true
		}
		if err := sseWriter.WriteRaw(data); err != nil {
			slog.Warn("error writing completion stream chunk",
				"request_id", rc.RequestID,
				"error", err,
			)
			finalizeStream(false)
			return false
		}
		return true
	}

	// Commit to the 200 only once the upstream has produced a chunk, so a
	// stream that fails to start — a provider's 4xx included — answers with
	// its own status, as /v1/chat/completions does.
	first, startErr := waitForFirstStreamChunk(ctx, chunks, errCh)
	if startErr != nil {
		lease.Complete(ctx, startErr)
		h.recordProviderOutcome(ctx, servingProvider, time.Since(upstreamStart), startErr)
		if apiErr := streamEndError(ctx, startErr); apiErr != nil {
			rc.AddError(apiErr)
			models.WriteError(w, apiErr)
		}
		finalizeStream(ctx.Err() != nil)
		return
	}
	// Routing latency is time to first chunk, not the whole stream's length,
	// for the outcome recorded below whether the stream succeeds or fails.
	firstChunkLatency := time.Since(upstreamStart)
	h.setAgentccHeaders(w, rc)
	sseWriter.WriteHeaders()
	if !relay(*first) {
		return
	}

	for {
		select {
		case chunk, ok := <-chunks:
			if !ok {
				outcome := closedStreamOutcome(ctx, errCh)
				lease.Complete(ctx, outcome.err)
				h.recordProviderOutcome(ctx, servingProvider, firstChunkLatency, outcome.err)
				if outcome.err != nil {
					apiErr := outcome.apiError(ctx)
					if apiErr != nil {
						rc.AddError(apiErr)
						sseWriter.WriteError(apiErr)
					}
					finalizeStream(ctx.Err() != nil)
					return
				}
				if wantsStreamMetadata(rc) {
					// Finalise first: the last chunk carries the cost.
					finalizeStream(false)
					metadataChunk := models.CompletionStreamChunkFromChat(*h.buildStreamingMetadataChunk(rc, "", 0, seen.usage))
					if data, err := json.Marshal(metadataChunk); err == nil {
						sseWriter.WriteRaw(data)
					}
					sseWriter.WriteDone()
					return
				}
				sseWriter.WriteDone()
				finalizeStream(false)
				return
			}
			if !relay(chunk) {
				return
			}

		case err, ok := <-errCh:
			if !ok {
				errCh = nil
				continue
			}
			if err != nil {
				lease.Complete(ctx, err)
				h.recordProviderOutcome(ctx, servingProvider, firstChunkLatency, err)
				apiErr, isAPI := err.(*models.APIError)
				if !isAPI {
					apiErr = models.ErrInternal(err.Error())
				}
				rc.AddError(apiErr)
				sseWriter.WriteError(apiErr)
				finalizeStream(false)
				return
			}

		case <-ctx.Done():
			outcome := closedStreamOutcome(ctx, errCh)
			lease.Complete(ctx, outcome.err)
			// The client left, or the request reached its deadline; only the
			// second has anyone to tell. Drain the channel and run post-plugins.
			if apiErr := outcome.apiError(ctx); apiErr != nil {
				h.recordProviderOutcome(ctx, servingProvider, firstChunkLatency, outcome.err)
				rc.AddError(apiErr)
				sseWriter.WriteError(apiErr)
			}
			finalizeStream(true)
			return
		}
	}
}
