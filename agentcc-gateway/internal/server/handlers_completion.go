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
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/requestview"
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

	var req models.CompletionRequest
	if err := json.Unmarshal(body, &req); err != nil {
		models.WriteError(w, models.ErrBadRequest("invalid_json", "Invalid JSON in request body: "+models.DescribeJSONError(err)))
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
	// Only a client that asked for usage gets a stream's usage chunk
	// (handleCompletionStream), as on /v1/chat/completions; another gets the
	// usage on the last text chunk.
	rc.Flags.ClientIncludeUsage = req.Stream && req.StreamOptions != nil && req.StreamOptions.IncludeUsage

	// Extract client IP for audit.
	rc.Metadata["client_ip"] = middleware.ClientIP(r)

	setAuthMetadataFromRequest(rc, r)
	if apiErr := h.admitBundleNonChatEndpoint(r, rc, rc.EndpointType); apiErr != nil {
		models.WriteError(w, apiErr)
		return
	}

	// Caller dimensions, from the x-agentcc-metadata header and the body's
	// metadata field.
	applyCallerMetadata(rc, r, models.FieldValue(body, "metadata"))
	if sid := r.Header.Get("x-agentcc-session-id"); sid != "" {
		if len(sid) > maxSessionIDLen {
			models.WriteError(w, models.ErrBadRequest("session_id_too_long",
				fmt.Sprintf("x-agentcc-session-id exceeds maximum length of %d characters", maxSessionIDLen)))
			return
		}
		rc.SessionID = sid
	}

	// Extract guardrail policy override header.
	readGuardrailPolicyHeader(rc, r)

	applyCacheHeaders(rc, r)

	// Mark this as a completions-format request for downstream.
	rc.Metadata["endpoint_format"] = "completions"

	// Resolve timeout.
	timeout := h.resolveTimeout(rc, r)
	ctx, cancel := withRequestTimeout(r.Context(), r, timeout, req.Stream)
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
	if apiErr := h.enforceKeyModelACL(ctx, rc); apiErr != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, apiErr))
		return
	}
	req.Model = rc.Model

	callerModel := rc.Model
	if !h.enforceAccessGroups(w, r, rc) {
		return
	}
	if rc.Model != req.Model {
		req.Model = rc.Model
		chatReq.Model = rc.Model
	}

	// Resolve provider.
	provider, upstreamModel, err := h.resolveProvider(ctx, rc, orgCfg, req.Model)
	if err != nil {
		// If global registry doesn't know this model, try org provider model lists.
		if orgCfg != nil && orgID != "" && h.orgProviderCache != nil {
			if orgP, providerID, upstream := h.resolveOrgProvider(rc, orgID, orgCfg, req.Model); orgP != nil {
				provider = orgP
				rc.Provider = providerID
				rc.Metadata["org_provider"] = "true"
				req.Model = upstream
				chatReq.Model = upstream
				err = nil
			}
		}
		if err != nil {
			models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, err))
			return
		}
	} else {
		req.Model = upstreamModel
		chatReq.Model = upstreamModel
		if shouldApplyOrgProviderOverride(rc) {
			provider = h.overrideWithOrgKey(rc, orgID, orgCfg, provider)
		}
	}
	if !h.enforceQualifiedModelAccess(w, ctx, rc, orgCfg, callerModel) {
		return
	}
	h.noteOnlyProvider(ctx, rc, orgCfg, chatReq.Model)

	// The actual selected instance owns the credential, including a direct
	// org-provider fallback or override with no billing metadata.
	rc.CredentialSource = credentialSourceOf(provider, orgID)

	if apiErr := h.admitRoute(rc, orgCfg, req.Model, provider); apiErr != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, apiErr))
		return
	}
	if refusal := h.callCapGate(ctx, r, rc, body, orgCfg); refusal != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, refusal))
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
		ctx = h.withExplicitStreamModelTimeoutFor(ctx, rc, orgCfg, callerModel, req.Model)
		h.handleCompletionStream(ctx, w, rc, provider)
	} else if native, ok := supportsNativeTextCompletion(provider); ok {
		rc.GuardrailInspectionOnly = true
		// The cache key is built from ToChatRequest, which drops echo and
		// best_of (logprobs and suffix get their own partitions), so a cached
		// answer could not be served losslessly to a request that sets them.
		// It also joins a list of prompts into one text, which is another
		// prompt with another answer.
		rc.Flags.CacheBypass = req.Echo || req.BestOf != nil || !bytes.HasPrefix(req.Prompt, []byte(`"`))
		if messages, inspectable := textInputMessages(req.Prompt); inspectable {
			selected := *rc.Request
			selected.Messages = messages
			if req.Suffix != "" {
				selected.Messages = append(selected.Messages, textMessage("user", req.Suffix))
			}
			rc.SetSelectedGuardrailRequest(&selected)
		} else {
			rc.GuardrailInputUnsupported = "native completion prompt is not text; token IDs and unsupported input forms cannot be inspected"
		}
		h.handleCompletionNative(ctx, w, rc, native, &req)
	} else {
		h.handleCompletionNonStream(ctx, w, rc, provider)
	}

	// Provider health and latency for routing are recorded per upstream call
	// (recordProviderOutcome), never for a request its client cancelled.
}

// nativeTextCompletionProvider is implemented by providers that can serve
// /v1/completions directly (currently only the openai-compat provider).
type nativeTextCompletionProvider interface {
	providers.Provider
	TextCompletion(ctx context.Context, req *models.CompletionRequest) (*models.CompletionResponse, error)
}

func supportsNativeTextCompletion(p providers.Provider) (nativeTextCompletionProvider, bool) {
	native, ok := p.(nativeTextCompletionProvider)
	if !ok {
		return nil, false
	}
	if check, ok := p.(interface{ SupportsNativeTextCompletion() bool }); ok && !check.SupportsNativeTextCompletion() {
		return nil, false
	}
	return native, true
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
// completion vs chat format. It holds every choice the client gets (a request
// with n above 1, or with a list of prompts, gets several), so an output check
// reads each of them, and the log shows them all.
func (h *Handlers) handleCompletionNative(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, provider nativeTextCompletionProvider, req *models.CompletionRequest) {
	var nativeResp *models.CompletionResponse
	boundFallback := rc.FallbackModel

	// The provider gets req's prompt and suffix, not rc.Request, which the
	// checks on the request read: a check's rewrite of rc.Request (a
	// remediation) is written into req's prompt and suffix, or the request is
	// refused when it cannot be.
	// requestview.Completion adds req's suffix to rc.Request as its second
	// user message.
	rc.PassThrough = requestview.Completion(req, rc.Request)

	// The canonical request omits the native integer logprobs option. Carry
	// it separately (including zero) so the cache never shares these opaque
	// native logprobs with chat, or with a request that did not ask for them.
	// cache_* metadata is gateway-owned and cannot be supplied by a caller.
	if req.Logprobs != nil {
		rc.Metadata["cache_native_logprobs"] = strconv.Itoa(*req.Logprobs)
	}
	// The suffix is a second user message of rc.Request (requestview.Completion),
	// which the cache keeps apart from a chat request's.
	if req.Suffix != "" {
		rc.Metadata["cache_native_suffix"] = "1"
	}
	// Without max_tokens the endpoint's own default applies, not chat's.
	if req.MaxTokens == nil {
		rc.Metadata["cache_native_default_limit"] = "1"
	}

	runNative := func(ctx context.Context, rc *models.RequestContext, p nativeTextCompletionProvider, callReq *models.CompletionRequest) error {
		var resp *models.CompletionResponse
		callCtx, _ := answer.NewProviderDoneClock(ctx)
		err := h.callProvider(callCtx, h.healthMonitor.CircuitBreakerRegistry(), rc, p, func() error {
			start := time.Now()
			var callErr error
			resp, callErr = p.TextCompletion(callCtx, callReq)
			h.recordProviderOutcome(callCtx, p, answer.Elapsed(callCtx, start), callErr)
			return callErr
		})
		if err != nil {
			h.recordProviderRateLimitRejection(rc, err)
			return err
		}
		recordServedBy(rc, p)
		nativeResp = resp
		rc.Response = chatAnswerFromCompletion(resp)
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
		inspectOutput(ctx, rc)
		return nil
	}

	providerCall := func(ctx context.Context, rc *models.RequestContext) error {
		if resolvedFallbackRefused(rc, boundFallback) {
			_, orgCfg := h.resolveOrgConfig(rc)
			return h.callModelFallbacks(ctx, rc, orgCfg, rc.Model, refusedFallbackError(rc), false, func(p providers.Provider) error {
				nativeP, ok := supportsNativeTextCompletion(p)
				if !ok {
					return models.ErrInternal("fallback provider does not support native completions")
				}
				reqCopy := *req
				reqCopy.Model = rc.Request.Model
				return runNative(ctx, rc, nativeP, &reqCopy)
			})
		}
		return runNative(ctx, rc, provider, req)
	}

	// An output check that withheld the answer is refused like a pre-stage
	// block, and nativeResp is never served.
	prepareTextInspection(ctx, rc, "completions")
	if err := pipelineErr(rc, h.engine.Process(ctx, rc, providerCall)); err != nil {
		h.recordAccountPoolOutcome(ctx, rc, err)
		models.WriteErrorFromError(w, providerFailure(rc, err))
		return
	}
	h.recordAccountPoolOutcome(ctx, rc, nil)

	if isConditionalCacheHit(rc) {
		h.writeConditionalCacheHit(w, rc)
		return
	}

	// A cache hit skips providerCall, so only the canonical answer exists.
	// Convert it after pipelineErr so an output check can still withhold it,
	// then use the same headers and legacy wire format as an upstream answer.
	if rc.Flags.ShortCircuited && rc.Response != nil {
		// A cached answer's stored charge is withheld, as on chat.
		presentUsageCost(rc)
		nativeResp = models.CompletionResponseFromChat(rc.Response)
	} else if nativeResp != nil && nativeResp.Usage != nil {
		// A managed answer shows the amount billed, never the upstream's
		// own charge. A copy: the upstream's answer is left as it came.
		resp := *nativeResp
		resp.Usage = billedUsage(rc, resp.Usage)
		nativeResp = &resp
	}
	if nativeResp == nil {
		models.WriteError(w, models.ErrInternal("no response from provider"))
		return
	}

	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	writeAnswer(ctx, w, nativeResp)
}

// chatAnswerFromCompletion is a native /v1/completions answer as the chat
// answer rc.Response holds: one choice per choice of the answer, with its
// index, its text as the message content and its finish reason, and the
// answer's usage and model. Logprobs stay native for lossless same-route cache
// hits; the cache isolates requests for them and removes unrequested logprobs
// from shared entries rather than pretending this opaque payload is chat-shaped.
func chatAnswerFromCompletion(resp *models.CompletionResponse) *models.ChatCompletionResponse {
	answer := &models.ChatCompletionResponse{
		ID:                resp.ID,
		Object:            "chat.completion",
		Created:           resp.Created,
		Model:             resp.Model,
		Choices:           make([]models.Choice, 0, len(resp.Choices)),
		Usage:             resp.Usage,
		SystemFingerprint: resp.SystemFingerprint,
	}
	for _, choice := range resp.Choices {
		content, _ := json.Marshal(choice.Text)
		answer.Choices = append(answer.Choices, models.Choice{
			Index:        choice.Index,
			Message:      models.Message{Role: "assistant", Content: content},
			FinishReason: choice.FinishReason,
			Logprobs:     choice.Logprobs,
		})
	}
	return answer
}

func (h *Handlers) handleCompletionNonStream(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, provider providers.Provider) {
	boundFallback := rc.FallbackModel
	runChat := func(ctx context.Context, rc *models.RequestContext, p providers.Provider) error {
		var resp *models.ChatCompletionResponse
		callCtx, _ := answer.NewProviderDoneClock(ctx)
		err := h.callProvider(callCtx, h.healthMonitor.CircuitBreakerRegistry(), rc, p, func() error {
			var callErr error
			resp, callErr = h.callChatProvider(callCtx, p, rc.Request)
			return callErr
		})
		if err != nil {
			h.recordProviderRateLimitRejection(rc, err)
			return err
		}
		recordServedBy(rc, p)
		rc.Response = resp
		rc.ResolvedModel = resp.Model
		inspectOutput(ctx, rc)
		return nil
	}
	providerCall := func(ctx context.Context, rc *models.RequestContext) error {
		if resolvedFallbackRefused(rc, boundFallback) {
			_, orgCfg := h.resolveOrgConfig(rc)
			return h.callModelFallbacks(ctx, rc, orgCfg, rc.Model, refusedFallbackError(rc), false, func(p providers.Provider) error {
				return runChat(ctx, rc, p)
			})
		}
		return runChat(ctx, rc, provider)
	}

	// An output check that withheld the answer is refused like a pre-stage
	// block, not answered 500 for the response it dropped.
	prepareTextInspection(ctx, rc, "completions")
	if err := pipelineErr(rc, h.engine.Process(ctx, rc, providerCall)); err != nil {
		h.recordAccountPoolOutcome(ctx, rc, err)
		models.WriteErrorFromError(w, providerFailure(rc, err))
		return
	}
	h.recordAccountPoolOutcome(ctx, rc, nil)

	if isConditionalCacheHit(rc) {
		h.writeConditionalCacheHit(w, rc)
		return
	}

	if rc.Response == nil {
		models.WriteError(w, models.ErrInternal("no response from provider"))
		return
	}

	// Convert chat response to legacy completion format, with a managed
	// answer's billed cost and a cached answer's stored charge withheld.
	presentUsageCost(rc)
	completionResp := models.CompletionResponseFromChat(rc.Response)

	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	writeAnswer(ctx, w, completionResp)
}

func (h *Handlers) handleCompletionStream(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, provider providers.Provider) {
	if _, ok := w.(http.Flusher); !ok {
		models.WriteError(w, models.ErrInternal("streaming not supported by server"))
		return
	}

	h.setAgentccHeaders(w, rc)

	ctx, cancel := context.WithCancel(ctx)
	var chunks <-chan models.StreamChunk
	var errCh <-chan error
	var firstChunk *models.StreamChunk
	var prefixes []models.StreamChunk // what came before firstChunk
	var lease *routing.ProbeLease
	defer func() {
		lease.Abandon()
		cancelAndDrainStream(cancel, chunks)
	}()
	// When the upstream call started, and how long its first chunk took: the
	// routing latency signal, rather than the whole stream's length.
	var upstreamStart time.Time
	var firstChunkLatency time.Duration
	// The request's time to first token, from upstreamStart to the first
	// chunk of model output. The startup chunk can be the end of an empty
	// answer, so each chunk is read as it arrives, until one carries output.
	var ttft ttftClock
	observeTTFT := func(chunk models.StreamChunk, at time.Time) {
		if chunkCarriesOutput(chunk) {
			ttft.recordAt(rc, at)
		}
	}

	providerCall := func(ctx context.Context, rc *models.RequestContext) error {
		hold, l, admitErr := h.admitDirectProvider(ctx, h.healthMonitor.CircuitBreakerRegistry(), rc, rc.Provider, provider)
		lease = l
		if admitErr != nil {
			h.recordProviderRateLimitRejection(rc, admitErr)
			return admitErr
		}
		upstreamStart = time.Now()
		ttft.started = upstreamStart
		chunks, errCh = provider.StreamChatCompletion(ctx, rc.Request)
		if chunks == nil {
			err := models.ErrInternal("no stream from provider")
			hold.Rollback()
			lease.Complete(ctx, err)
			h.recordProviderOutcome(ctx, provider, time.Since(upstreamStart), err)
			return err
		}
		recordServedBy(rc, provider)
		var err error
		firstChunk, errCh, err = awaitCanonicalStreamStart(ctx, chunks, errCh)
		if err == nil {
			// As on chat, a role or a usage alone is no answer yet: a stream that
			// closes or fails before the model's first output is an error with its
			// own status, and not an empty answer.
			firstChunk, prefixes, _, err = waitForStreamStart(ctx, ctx, upstreamStart, chunks, errCh, true, *firstChunk)
			if err != nil && firstChunk != nil && firstChunk.Usage != nil {
				if firstChunk.Model != "" {
					rc.ResolvedModel = firstChunk.Model
				}
				setUsageResponse(rc, firstChunk.Usage) // it belongs to this call all the same
			}
			if errors.Is(err, context.DeadlineExceeded) {
				err = models.ErrGatewayTimeout("upstream stream timed out before model output")
			}
		}
		if err != nil {
			hold.Rollback()
			lease.Complete(ctx, err)
			h.recordProviderOutcome(ctx, provider, time.Since(upstreamStart)-answer.Waited(ctx, upstreamStart), err)
			return err
		}
		hold.Attach(rc)
		firstChunkLatency = time.Since(upstreamStart) - answer.Waited(ctx, upstreamStart)
		return nil
	}

	// A refusal keeps its own status (a guardrail block 403, a missing key
	// 401), as on every other surface; it used to be answered 500, which
	// SDKs retry. A cache hit an output check withheld is refused the same
	// way.
	prepareTextInspection(ctx, rc, "completions")
	if err := pipelineErr(rc, h.engine.Process(ctx, rc, providerCall)); err != nil {
		h.recordAccountPoolOutcome(ctx, rc, err)
		models.WriteErrorFromError(w, providerFailure(rc, err))
		return
	}

	if rc.Flags.ShortCircuited && rc.Response != nil {
		presentUsageCost(rc)
		completionResp := models.CompletionResponseFromChat(rc.Response)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		writeAnswer(ctx, w, completionResp)
		return
	}

	if chunks == nil {
		models.WriteError(w, models.ErrInternal("no stream from provider"))
		return
	}

	// A stream that a blocking check on the answer reads is held until the
	// checks have passed the whole answer (heldStream), as on a chat stream.
	var held *heldStream
	if holdsTheStream(rc) {
		if held = newHeldStream(rc, w, &h.held); held != nil {
			w = held
		}
	}
	sseWriter := streaming.NewSSEWriter(w, inLine(ctx, rc, held))
	sseWriter.WriteHeaders()

	// Track the usage the upstream reports for post-plugin cost/credits
	// tracking, and what was received, for a stream that ends before it.
	var lastUsage, provisionalUsage *models.Usage
	var streamed streamedOutput
	begun := false // the model's output has begun, which is when a chat stream starts
	streamAttemptID := latestStreamAttempt(rc)
	// Whether the upstream closed its stream itself, and whether the client
	// stopped taking it.
	var upstreamEnded, clientWriteFailed bool
	// The usage the request is billed on, once the stream has ended.
	var metered *models.Usage
	// The stream's id and created, for the final usage chunk.
	var streamID string
	var streamCreated int64
	// The answer the stream sends, assembled for the request log and for an
	// output check that reads it at the stream's end, whether or not the log
	// keeps bodies.
	capture := newStreamCapture(h.captureStreamContent || rc.Flags.AnswerReaders != 0)
	if held != nil {
		capture.holdAll(rc, &h.held)
	}

	// finalizeStream populates rc.Response with accumulated usage and runs
	// post-plugins (cost, credits, logging). Must be called before every return.
	// It returns the usage the client sees, the one billed: the upstream's, or,
	// as on a chat stream, the estimate when the upstream sent none
	// (meteredStreamUsage; nil when neither is known). A stream that ended
	// before any output is no started one on chat: it is billed on what the
	// upstream reported, and never on an estimate of its prompt.
	finalizeStream := func(detach bool) *models.Usage {
		sseWriter.End()
		lastUsage = streamed.atTier(lastUsage)
		reported := lastUsage
		if reported == nil {
			reported = provisionalUsage
		}
		rc.Flags.NoUsageReported = reported == nil
		bindStreamEvidence(rc, streamAttemptID, streamed.generation, reported)
		metered = lastUsage
		if begun {
			metered = h.meteredStreamUsage(ctx, rc, streamAttemptID, reported, &streamed, upstreamEnded, clientWriteFailed)
		}
		rc.Response = &models.ChatCompletionResponse{
			ID:               streamID,
			Object:           "chat.completion",
			Created:          streamCreated,
			Model:            rc.ResolvedModel,
			Usage:            metered,
			UpstreamProvider: streamed.provider,
		}
		checks := checksContext(ctx, held, detach)
		capture.giveTo(checks, rc.Response)
		held.beforeChecks(rc, capture.complete())
		h.engine.RunPostPlugins(checks, rc)
		h.recordAccountPoolOutcome(ctx, rc, nil)
		return billedUsage(rc, metered)
	}

	// writeChunk writes a chat chunk to the client as a legacy completion
	// chunk.
	writeChunk := func(chunk models.StreamChunk) error {
		data, err := json.Marshal(models.CompletionStreamChunkFromChat(chunk))
		if err != nil {
			slog.Warn("error marshaling completion stream chunk",
				"request_id", rc.RequestID,
				"error", err,
			)
			return nil
		}
		if err := sseWriter.RelayRaw(data); err != nil {
			clientWriteFailed = true
			return err
		}
		return nil
	}
	// For a client that did not ask for usage, each choice's finish chunk
	// waits for the upstream's end and goes out with the billed usage
	// (finishHold), as on a chat stream.
	hold := newFinishHold(rc)
	writeHeld := func(usage *models.Usage) {
		for _, c := range hold.drain(usage) {
			if err := writeChunk(c); err != nil {
				slog.Warn("error writing held completion finish chunk",
					"request_id", rc.RequestID,
					"error", err,
				)
				return
			}
		}
	}
	// refuseHeld ends a held stream whose answer an output check refused,
	// once the post-plugins have run: none of it goes out (what it holds and
	// the finish chunks finishHold keeps are dropped), only the guardrail's
	// error event. It reports whether it did; false for a stream that is not
	// held, whose answer passed and is now released as it came.
	refuseHeld := func() bool {
		if held == nil {
			return false
		}
		apiErr := withheldAnswerError(rc)
		if apiErr == nil {
			held.release()
			return false
		}
		held.discard()
		hold.drain(nil)
		sseWriter.WriteError(rc.RedactAPIErrorForCaller(apiErr))
		return true
	}

	// The startup chunk follows exactly the same metering/capture/rendering
	// path as all later chunks. In particular, do not lose usage on it.
	anyChunk := false
	consumeChunk := func(chunk models.StreamChunk) error {
		// The first chunk can be a role alone. A second one shows that the model
		// works, in whatever form it does. A keep-alive sent as data has no choice.
		if (anyChunk && len(chunk.Choices) > 0) || chunkShowsWork(chunk) {
			models.StreamStarted(ctx)
		}
		anyChunk = true
		if streamID == "" && chunk.ID != "" {
			streamID = chunk.ID
		}
		if streamCreated == 0 && chunk.Created != 0 {
			streamCreated = chunk.Created
		}
		if len(chunk.Choices) > 0 && rc.ResolvedModel == "" {
			rc.ResolvedModel = chunk.Model
		}
		// Meter upstream usage but send only billed usage, on the final usage
		// chunk or held finish chunk, according to the client's request.
		if chunk.ProvisionalUsage != nil {
			provisionalUsage = models.MergeUsage(provisionalUsage, chunk.ProvisionalUsage)
		}
		if chunk.Usage != nil {
			lastUsage = models.MergeUsage(lastUsage, chunk.Usage)
			chunk.Usage = nil
		}
		capture.observe(chunk)
		streamed.observe(chunk)
		begun = begun || chunkCarriesOutput(chunk)
		if !clientGetsStreamChunk(chunk) {
			return nil
		}
		release, held := hold.take(chunk)
		for _, c := range release {
			if err := writeChunk(c); err != nil {
				return err
			}
		}
		if !held {
			return writeChunk(chunk)
		}
		return nil
	}
	observeTTFT(*firstChunk, upstreamStart.Add(firstChunkLatency))
	for _, chunk := range append(prefixes, *firstChunk) {
		if err := consumeChunk(chunk); err != nil {
			slog.Warn("error writing first completion stream chunk", "request_id", rc.RequestID, "error", err)
			markShutdownCut(ctx, rc, false)
			finalizeStream(false)
			return
		}
	}

	// failUpstream ends the stream with the upstream's error, once the
	// attempt's outcome is recorded. A held finish chunk goes out before the
	// error event, where it went before, with the billed usage. A held
	// stream's post-plugins run first: what it holds goes out before the
	// error event, or, when the checks refuse it, only their error event.
	failUpstream := func(err error) {
		outcome := streamOutcome{err: err, fromProvider: true}
		lease.Complete(ctx, outcome.err)
		h.recordProviderOutcome(ctx, provider, firstChunkLatency, outcome.err)
		apiErr := outcome.apiError(ctx)
		if apiErr != nil && apiErr.BillingEvidence != nil {
			streamed.generation.Observe(apiErr.BillingEvidence.Generation)
			lastUsage = models.MergeUsage(lastUsage, apiErr.BillingEvidence.Usage)
			streamed.nameTier(apiErr.BillingEvidence.Usage)
		}
		if apiErr == nil {
			finalizeStream(ctx.Err() != nil)
			return
		}
		// Recorded before the post-plugins run, so the request log sees the
		// upstream's failure rather than a 200.
		rc.AddError(apiErr)
		callerErr := rc.RedactAPIErrorForCaller(apiErr)
		if held != nil {
			usage := finalizeStream(false)
			if refuseHeld() {
				return
			}
			writeHeld(usage)
			sseWriter.WriteError(callerErr)
			return
		}
		if !hold.pending() {
			sseWriter.WriteError(callerErr)
			finalizeStream(false)
			return
		}
		writeHeld(finalizeStream(false))
		sseWriter.WriteError(callerErr)
	}

	// endCut ends a stream whose request context ended (the client
	// disconnected, or a server-side timeout fired): drain the channel and
	// run the post-plugins, then write a held finish chunk, best effort, as
	// on a chat stream. Never a [DONE]. A deadline ends it with its
	// gateway_timeout error event, recorded (504) before the post-plugins
	// run (streamDeadlineError); a client that left gets none.
	// The deferred cancelAndDrainStream stops and drains the producer.
	// A server-side timeout counts against the provider; a client that
	// left does not (recordProviderOutcome).
	endCut := func() {
		lease.Complete(ctx, ctx.Err())
		h.recordProviderOutcome(ctx, provider, firstChunkLatency, ctx.Err())
		cutErr := streamDeadlineError(ctx, ctx, rc)
		if cutErr != nil {
			rc.AddError(cutErr)
		}
		markClientCancelled(ctx, rc)
		usage := finalizeStream(true)
		if refuseHeld() {
			return
		}
		writeHeld(usage)
		if cutErr != nil {
			sseWriter.WriteError(rc.RedactAPIErrorForCaller(cutErr))
		}
	}

	for {
		if len(chunks) == 0 {
			sseWriter.Rest()
		}
		select {
		case chunk, ok := <-chunks:
			if !ok {
				// Adapters queue the terminal error before closing chunks. A
				// ready close must not turn that error into a successful [DONE].
				select {
				case err := <-errCh:
					if err != nil {
						failUpstream(err)
						return
					}
				default:
				}
				// An adapter closes chunks when the request's context ends,
				// and a select picks among ready cases at random: a close
				// that is ready with ctx.Done ends the stream as ctx.Done
				// does, not with a [DONE].
				if ctx.Err() != nil {
					endCut()
					return
				}
				// The post-plugins run before [DONE], as on a chat stream, so
				// an output check that refuses the answer the stream sent (the
				// request log assembles it when it keeps bodies) ends the
				// stream with the guardrail's error event.
				lease.Complete(ctx, nil)
				h.recordProviderOutcome(ctx, provider, firstChunkLatency, nil)
				upstreamEnded = true
				usage := finalizeStream(false)
				// A held stream whose answer is refused carries only the
				// guardrail's error event, then the usage chunk when the
				// client asked for usage, then [DONE].
				if !refuseHeld() {
					writeHeld(usage)
					if apiErr := withheldAnswerError(rc); apiErr != nil {
						sseWriter.WriteError(rc.RedactAPIErrorForCaller(apiErr))
					}
				}
				// A client that asked for usage, or for the gateway's
				// metadata, gets it once, right before [DONE], with empty
				// choices (OpenAI's streaming contract).
				if wantsFinalStreamChunk(rc) {
					final := models.CompletionStreamChunkFromChat(*h.buildStreamingMetadataChunk(rc, streamID, streamCreated, metered))
					if data, err := json.Marshal(final); err == nil {
						if err := sseWriter.RelayRaw(data); err != nil {
							slog.Warn("error writing final completion usage chunk",
								"request_id", rc.RequestID,
								"error", err,
							)
						}
					}
				}
				sseWriter.WriteDone()
				return
			}
			observeTTFT(chunk, time.Now())
			if err := consumeChunk(chunk); err != nil {
				slog.Warn("error writing completion stream chunk",
					"request_id", rc.RequestID,
					"error", err,
				)
				markShutdownCut(ctx, rc, false)
				finalizeStream(false)
				return
			}

		case err, ok := <-errCh:
			if !ok {
				errCh = nil
				continue
			}
			if err != nil {
				// Drain any chunks already buffered ahead of the terminal error
				// without blocking if the provider leaves chunks open.
			drainChunks:
				for {
					select {
					case chunk, ok := <-chunks:
						if !ok {
							break drainChunks
						}
						observeTTFT(chunk, time.Now())
						if writeErr := consumeChunk(chunk); writeErr != nil {
							slog.Warn("error writing completion stream chunk",
								"request_id", rc.RequestID,
								"error", writeErr,
							)
							markShutdownCut(ctx, rc, false)
							finalizeStream(false)
							return
						}
					default:
						break drainChunks
					}
				}
				failUpstream(err)
				return
			}

		case <-ctx.Done():
			if outcome := closedStreamOutcome(ctx, errCh); outcome.err != nil && outcome.err != ctx.Err() {
				failUpstream(outcome.err)
				return
			}
			endCut()
			return
		}
	}
}
