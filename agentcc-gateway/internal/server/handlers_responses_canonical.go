package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"strconv"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/futureagi/agentcc-gateway/internal/translation"
)

// handleResponseNonStreamViaCanonical executes a non-streaming /v1/responses
// request through the canonical provider pipeline (runNonStream) and converts
// the resulting ChatCompletionResponse back into OpenAI Responses wire format.
func (h *Handlers) handleResponseNonStreamViaCanonical(
	ctx context.Context,
	w http.ResponseWriter,
	rc *models.RequestContext,
	provider providers.Provider,
	translator translation.InboundTranslator,
	canonicalReq *models.ChatCompletionRequest,
	ownerOrgID string,
	wantsStore bool,
	orgCfg *tenant.OrgConfig,
) {
	rc.Request = canonicalReq
	if apiErr := h.checkRoutedRequest(rc); apiErr != nil {
		models.WriteErrorFromError(w, apiErr)
		return
	}

	_, err := h.runNonStream(ctx, rc, provider, orgCfg)
	canonicalResp := rc.Response

	// An output check that withheld the answer is refused like a pre-stage
	// block, and canonicalResp is never served or stored.
	if err = pipelineErr(rc, err); err != nil {
		err = providerFailure(rc, h.attemptLimitError(w, rc, err))
		h.setAgentccErrorHeaders(w, rc)
		models.WriteErrorFromError(w, err)
		return
	}

	if isConditionalCacheHit(rc) {
		h.writeConditionalCacheHit(w, rc)
		return
	}
	if canonicalResp == nil {
		canonicalResp = rc.Response
	}
	if canonicalResp == nil {
		h.setAgentccErrorHeaders(w, rc)
		models.WriteError(w, models.ErrInternal("no response from provider"))
		return
	}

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

	respBody, marshalErr := translator.ResponseFromCanonical(canonicalResp)
	if marshalErr != nil {
		h.setAgentccErrorHeaders(w, rc)
		models.WriteError(w, models.ErrInternal("failed to format response: "+marshalErr.Error()))
		return
	}

	respBody = redactResponsesBodyWithSecrets(respBody, rc.ProviderSecrets()...)
	stored := false
	if wantsStore && h.responsesStore != nil {
		// Retrieval-only empty binding (internal/responses/store.go): canonical
		// translated responses can be fetched via GET /v1/responses/{id} by the
		// owning org, while previous_response_id continuation remains refused.
		if err := h.rememberResponseErr(ctx, respBody, ownerOrgID, responseContinuation{binding: "", store: true}, true, false); err == nil {
			stored = true
		}
	}
	if !stored {
		respBody = setResponseStore(respBody, false)
		w.Header().Set("X-AgentCC-Response-Stored", "false")
	}

	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	sendAnswer(ctx, w, respBody)
}

// handleResponseStreamViaCanonical executes a streaming /v1/responses request
// through the canonical provider pipeline (openRoutedChatStream), piping
// canonical StreamChunks through the Responses SSE state machine with full
// parity with handleAnthropicStreamViaCanonical.
func (h *Handlers) handleResponseStreamViaCanonical(
	ctx context.Context,
	w http.ResponseWriter,
	rc *models.RequestContext,
	provider providers.Provider,
	translator translation.InboundTranslator,
	canonicalReq *models.ChatCompletionRequest,
	ownerOrgID string,
	wantsStore bool,
	orgCfg *tenant.OrgConfig,
) {
	rc.Request = canonicalReq
	if apiErr := h.checkRoutedRequest(rc); apiErr != nil {
		models.WriteErrorFromError(w, apiErr)
		return
	}
	if canonicalReq.StreamOptions == nil {
		canonicalReq.StreamOptions = &models.StreamOptions{IncludeUsage: true}
	} else {
		canonicalReq.StreamOptions.IncludeUsage = true
	}

	streamCtx, streamCancel := context.WithCancel(ctx)
	defer streamCancel()

	opened, err := h.openRoutedChatStream(streamCtx, rc, provider, orgCfg)
	if err != nil {
		h.recordAccountPoolOutcome(ctx, rc, err)
		models.WriteErrorFromError(w, providerFailure(rc, h.attemptLimitError(w, rc, err)))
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

	if err = pipelineErr(rc, err); err != nil {
		models.WriteErrorFromError(w, err)
		return
	}

	if rc.Flags.ShortCircuited && rc.Response != nil {
		canonicalResp := rc.Response
		if alias := rc.Metadata["model_alias"]; alias != "" {
			wireResp := *canonicalResp
			wireResp.Model = alias
			canonicalResp = &wireResp
		}
		respBody, marshalErr := translator.ResponseFromCanonical(canonicalResp)
		if marshalErr != nil {
			models.WriteError(w, models.ErrInternal("failed to format response: "+marshalErr.Error()))
			return
		}
		respBody = redactResponsesBodyWithSecrets(respBody, rc.ProviderSecrets()...)
		stored := false
		if wantsStore && h.responsesStore != nil {
			if err := h.rememberResponseErr(ctx, respBody, ownerOrgID, responseContinuation{binding: "", store: true}, true, false); err == nil {
				stored = true
			}
		}
		if !stored {
			respBody = setResponseStore(respBody, false)
			w.Header().Set("X-AgentCC-Response-Stored", "false")
		}
		h.setAgentccHeaders(w, rc)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		sendAnswer(ctx, w, respBody)
		return
	}
	if opened == nil {
		models.WriteError(w, models.ErrInternal("no stream from provider"))
		return
	}
	rawChunkCh, errCh, firstChunk, streamPrefixes := opened.chunks, opened.errors, opened.first, opened.prefixes
	if rawChunkCh == nil || firstChunk == nil {
		models.WriteError(w, models.ErrInternal("no stream from provider"))
		return
	}

	startedChunks := make(chan models.StreamChunk)
	go func() {
		defer close(startedChunks)
		for _, chunk := range append(streamPrefixes, *firstChunk) {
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

	capture := newStreamCapture(rc.Flags.AnswerReaders != 0)
	var held *heldStream
	if holdsTheStream(rc) {
		held = newHeldStream(rc, w, &h.held)
		capture.holdAll(rc, &h.held)
	}
	chunkCh, usageCh := teeStreamUsage(streamCtx, startedChunks, capture)
	if alias := rc.Metadata["model_alias"]; alias != "" {
		chunkCh = rewriteStreamModel(streamCtx, chunkCh, alias)
	}

	streamAttemptID := latestStreamAttempt(rc)
	var terminalEvidence *models.ProviderBillingEvidence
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

	var upstreamEnded, clientWriteFailed bool
	var streamFailure *models.APIError
	var translatorEnded bool
	var stopRead bool
	var upstreamErr error
	settled := false
	settle := func() {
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

	var flushes *streaming.Flusher // the client's, once the stream has started
	// Exact settlement ordering matching handleAnthropicStreamViaCanonical.
	finalize := func(detach bool) {
		flushes.End()
		settle()
		drainUsage()
		markStreamCallEnd(rc, upstreamEnded || translatorEnded || (stopRead && isServerShutdown(ctx)), ctx, opened.ctx, clientWriteFailed, streamFailure)
		applyCanonicalStreamUsageOf(rc, usageCh, streamAttemptID, streamCutShouldBillHold(ctx, upstreamEnded || streamFailure.StreamEnded(), clientWriteFailed))
		applyStreamFailureEvidence(rc, streamAttemptID, terminalEvidence)
		markUnfinishedStream(ctx, rc, streamAttemptID, upstreamEnded, clientWriteFailed)
		checks := checksContext(ctx, held, detach)
		giveChecksTheStreamedAnswer(checks, rc, capture)
		held.beforeChecks(rc, capture.complete())
		h.engine.RunPostPlugins(checks, rc)
		h.recordAccountPoolOutcome(ctx, rc, upstreamErr)
		streamCancel()
		opened.cancel()
	}

	effectiveStore := wantsStore && h.responsesStore != nil
	if !effectiveStore {
		rc.Metadata["responses_store"] = "false"
	}
	eventCh, translatorErrCh := translator.StreamEventsFromCanonical(streamCtx, rc, chunkCh)

	if held != nil {
		w = held
	}
	if !effectiveStore {
		w.Header().Set("X-AgentCC-Response-Stored", "false")
	}
	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "no-cache")
	w.Header().Set("Connection", "keep-alive")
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

	var providerErr *models.APIError
	recordProviderError := func(err error) {
		if err == nil || providerErr != nil {
			return
		}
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
	redactEvent := func(apiErr *models.APIError) []byte {
		return responsesStreamErrorEvent(rc.RedactAPIErrorForCaller(apiErr))
	}
	endProviderFailure := func() {
		if settleHeldStream(held, rc, redactEvent) {
			return
		}
		apiErr := providerErr
		if withheld := withheldAnswerError(rc); withheld != nil {
			apiErr = withheld
		}
		if held != nil {
			w, flusher = held.w, held.flusher
		}
		if _, writeErr := w.Write(redactEvent(apiErr)); writeErr != nil {
			slog.Warn("error writing responses provider error", "request_id", rc.RequestID, "error", writeErr)
			return
		}
		flusher.Flush()
	}

	persistTerminal := func(completed bool, terminalEvent []byte) {
		if !upstreamEnded || !completed || pipelineErr(rc, nil) != nil {
			return
		}
		respJSON := extractResponsesEventResponse(terminalEvent)
		if len(respJSON) == 0 {
			return
		}
		h.rememberResponse(
			redactResponsesBodyWithSecrets(respJSON, rc.ProviderSecrets()...),
			ownerOrgID,
			responseContinuation{binding: "", store: wantsStore},
			true,
			false,
		)
	}

	translatorFailed := false
	var translatorErr *models.APIError
	for {
		if len(eventCh) == 0 {
			flushes.Rest()
		}
		select {
		case <-ctx.Done():
			upstreamErr = ctx.Err()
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
			settleHeldStream(held, rc, redactEvent)
			return

		case event, ok := <-eventCh:
			if !ok {
				eventCh = nil
				break
			}
			isCompleted := bytes.HasPrefix(event, []byte("event: response.completed\n"))
			isIncomplete := bytes.HasPrefix(event, []byte("event: response.incomplete\n"))
			isTerminal := isCompleted || isIncomplete
			if isTerminal || isResponsesDoneMarker(event) {
				drainReadyProviderErrors()
				if providerErr != nil {
					if isTerminal {
						rc.AddError(providerErr)
						finalize(false)
						endProviderFailure()
						return
					}
					continue
				}
				if ctx.Err() != nil {
					continue
				}
				if cut := streamCutError(opened.ctx, rc); cut != nil {
					if isTerminal {
						recordProviderError(cut)
						rc.AddError(cut)
						finalize(false)
						endProviderFailure()
						return
					}
					continue
				}
			}
			if isTerminal && wantsStreamMetadata(rc) {
				upstreamEnded = true
				holdTail(held, len(event))
				finalize(false)
				persistTerminal(isCompleted, event)
				stop, _ := streaming.NewEventReader(bytes.NewReader(event)).Next()
				if _, writeErr := w.Write(responsesWithStreamMetadata(stop, responsesStreamMetadata(rc))); writeErr != nil {
					slog.Warn("error writing translated responses stream", "request_id", rc.RequestID, "error", writeErr)
					return
				}
				flusher.Flush()
				endStream(w, flusher, held, rc, redactEvent)
				return
			}
			if isTerminal {
				stopRead = true
				settle()
			}
			if _, writeErr := w.Write(event); writeErr != nil {
				slog.Warn("error writing translated responses stream", "request_id", rc.RequestID, "error", writeErr)
				clientWriteFailed = true
				finalize(true)
				return
			}
			flushes.Sent(len(event))
			if isTerminal {
				upstreamEnded = ctx.Err() == nil
				upstreamErr = ctx.Err()
				finalize(false)
				persistTerminal(isCompleted, event)
				endStream(w, flusher, held, rc, redactEvent)
				return
			}

		case err, ok := <-translatorErrCh:
			if !ok {
				translatorErrCh = nil
				break
			}
			if err != nil {
				slog.Warn("translator stream error", "request_id", rc.RequestID, models.ErrorTypeAttr(err))
				if !translatorFailed {
					translatorFailed = true
					translatorErr = models.ErrUpstreamProvider(0, "translating the stream: "+err.Error())
					rc.AddError(translatorErr)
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
			drainReadyProviderErrors()
			finalize(false)
			if !settleHeldStream(held, rc, redactEvent) {
				apiErr := providerErr
				if apiErr == nil {
					apiErr = translatorErr
				}
				if withheld := withheldAnswerError(rc); withheld != nil {
					apiErr = withheld
				}
				if held != nil {
					w, flusher = held.w, held.flusher
				}
				if _, writeErr := w.Write(redactEvent(apiErr)); writeErr != nil {
					slog.Warn("error writing responses translator error", "request_id", rc.RequestID, "error", writeErr)
					return
				}
				flusher.Flush()
			}
			return
		}
		if eventCh == nil && errCh == nil && translatorErrCh == nil {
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
				endStream(w, flusher, held, rc, redactEvent)
			}
			return
		}
	}
}

// isResponsesDoneMarker reports whether an SSE frame is a synthesized item/part
// completion marker that must be suppressed when a provider error or deadline
// cut ends the stream before a clean finish.
func isResponsesDoneMarker(event []byte) bool {
	return bytes.HasPrefix(event, []byte("event: response.output_text.done\n")) ||
		bytes.HasPrefix(event, []byte("event: response.refusal.done\n")) ||
		bytes.HasPrefix(event, []byte("event: response.content_part.done\n")) ||
		bytes.HasPrefix(event, []byte("event: response.reasoning_summary_text.done\n")) ||
		bytes.HasPrefix(event, []byte("event: response.reasoning_summary_part.done\n")) ||
		bytes.HasPrefix(event, []byte("event: response.function_call_arguments.done\n")) ||
		bytes.HasPrefix(event, []byte("event: response.output_item.done\n"))
}

// extractResponsesEventResponse parses the top-level "response" JSON object out
// of a Responses SSE event frame (e.g. response.completed).
func extractResponsesEventResponse(event []byte) []byte {
	ev, err := streaming.NewEventReader(bytes.NewReader(event)).Next()
	if err != nil && len(ev.Raw) == 0 {
		return nil
	}
	var payload struct {
		Response json.RawMessage `json:"response"`
	}
	if json.Unmarshal(ev.Data(), &payload) != nil {
		return nil
	}
	return payload.Response
}
