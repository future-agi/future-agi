package server

import (
	"context"
	"errors"
	"log/slog"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func (h *Handlers) handleStream(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, provider providers.Provider, orgCfg *tenant.OrgConfig) {
	if _, ok := w.(http.Flusher); !ok {
		models.WriteError(w, models.ErrInternal("streaming not supported by server"))
		return
	}

	opened, err := h.openRoutedChatStream(ctx, rc, provider, orgCfg)
	if err != nil {
		h.recordAccountPoolOutcome(ctx, rc, err)
		h.failChat(w, rc, h.attemptLimitError(w, rc, err))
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

	// A pre-plugin answered (a cache hit) and an output check withheld it.
	if apiErr := withheldAnswerError(rc); apiErr != nil {
		h.failChat(w, rc, apiErr)
		return
	}

	if rc.Flags.ShortCircuited && rc.Response != nil {
		// Short-circuited (e.g., cache hit) - return as JSON even if stream was requested.
		h.writeChatResponse(ctx, w, rc, false, nil)
		return
	}

	if opened == nil {
		h.failChat(w, rc, models.ErrInternal("no stream from provider"))
		return
	}
	chunks, errCh, firstChunk, streamPrefixes := opened.chunks, opened.errors, opened.first, opened.prefixes
	servingProvider, upstreamStreamCtx := opened.provider, opened.ctx

	if chunks == nil {
		h.failChat(w, rc, models.ErrInternal("no stream from provider"))
		return
	}

	// Set Prism headers after pre-plugins have run but before the streaming
	// body starts (call-order steps 18 and 19).
	h.idempotencyFinish(rc, http.StatusOK, w.Header(), nil)
	h.setAgentccHeadersForProvider(w, rc, servingProvider)

	// Set up streaming guardrail checker if enabled.
	var streamChecker *guardrails.StreamGuardrailChecker
	if h.streamGuardrailCfg.Enabled && h.guardrailEngine != nil && h.guardrailEngine.PostCount() > 0 {
		// The rules run under the policy the guardrail plugin runs them
		// under: the organization's with the key's overrides on top
		// (guardrails.RulePolicy), and the request's X-Guardrail-Policy only
		// when its key has allow_policy_override
		// (guardrails.PermittedRequestPolicy). So the checker blocks, and the
		// stream is held, for exactly the rules the plugin would block.
		streamChecker = guardrails.NewStreamChecker(
			h.guardrailEngine, h.streamGuardrailCfg,
			guardrails.RulePolicy(h.tenantStore, h.policyStore, rc.Metadata),
			guardrails.PermittedRequestPolicy(rc.Metadata), rc.Request, rc.Metadata,
		).WithCallerMetadataKeys(rc.CustomMetadataKeys)
	}

	// A stream that a blocking check on the answer reads is held until the
	// checks have passed the whole answer (heldStream): the client gets its
	// chunks, as they came, only then, and none of a blocked answer.
	checkerBlocks := streamChecker.Blocks()
	var held *heldStream
	if chatStreamHolds(rc, streamChecker, checkerBlocks) {
		if held = newHeldStream(rc, w, &h.held); held != nil {
			w = held
		}
	}
	sseWriter := streaming.NewSSEWriter(w, inLine(upstreamStreamCtx, rc, held))
	sseWriter.WriteHeaders()

	// Create a cancellable context for stream guardrail checks.
	// Cancelling this ensures spawned guardrail goroutines are stopped on exit.
	streamCtx, streamCancel := context.WithCancel(ctx)
	defer streamCancel()
	// checkerCtx is the context the streaming checker's checks run on. On a
	// held stream it is one the request's end does not cancel (as
	// checksContext gives the post-plugins): a check cut off by the request's
	// deadline, or a client gone, fails, and under fail_open (off by default) a
	// failed check would pass text the client then gets unread. Each check
	// keeps its own timeout.
	checkerCtx := streamCtx
	if held != nil || streamChecker.Redacts() {
		checkerCtx = context.WithoutCancel(ctx)
	}
	// Only the check at the end of a held stream waits for its turn: the relay does not
	// stop for the others.
	lastCheckCtx := checkerCtx
	if held != nil {
		lastCheckCtx = checksContext(ctx, held, false)
	}

	// Track the last usage from stream chunks so we can populate rc.Response
	// after the stream completes (providers send usage in the final chunk).
	var lastUsage *models.Usage
	var provisionalUsage *models.Usage
	var streamID string
	var streamCreated int64
	var streamed streamedOutput
	// Freeze the owning attempt before consuming its terminal/error events.
	streamAttemptID := latestStreamAttempt(rc)

	// The answer the stream sends, assembled for the request log and for an
	// output check that reads it at the stream's end, whether or not the log
	// keeps bodies. The streaming checker reads the stream's text itself for
	// the config file's rules. So with it on, an organization's check needs
	// the assembly, and in stop mode the rules need it when the answer holds
	// more than text (captureForRules; finalizeStream drops the assembly of a
	// text answer).
	readers := rc.Flags.AnswerReaders
	if streamChecker != nil {
		readers &^= models.AnswerReadByRules
	}
	captureForRules := streamChecker.Stops() && rc.Flags.AnswerReaders != 0 && !h.captureStreamContent && readers == 0
	capture := newStreamCapture(h.captureStreamContent || readers != 0 || captureForRules)
	if held != nil {
		capture.holdAll(rc, &h.held)
	}
	// heldErr is the refusal of a held stream whose whole answer the checks
	// could not read (refuseUnreadHeldChat), set by finalizeStream.
	var heldErr *models.APIError
	// upstreamEnded is set when the upstream closed its stream while the
	// request was still live. Any other end (the caller gone, the deadline,
	// an upstream error, a guardrail stop, a client write error) is a cut.
	var upstreamEnded bool
	// clientWriteFailed is set when a write to the client failed: with no
	// deadline passed, the caller stopped the stream (callerStoppedStream).
	var clientWriteFailed bool
	// streamFailure is the error the stream failed with (failStream), for
	// why it ended (markStreamCallEnd).
	var streamFailure *models.APIError
	// upstreamErr is what the serving attempt's upstream ended with: its
	// error, the deadline's cut, or nil for a stream it finished. A stream
	// the streaming checker stopped ended on the gateway's side, not the
	// provider's. The attempt's outcome is recorded once, here, with its time
	// to first chunk (routed_stream.go recorded a failed start): never for a
	// caller that stopped the stream.
	var upstreamErr error
	redactionFlushed := false
	var flushRedaction func()
	defer func() {
		if !callerStoppedStream(ctx, clientWriteFailed) && !isServerShutdown(ctx) {
			// The request's deadline-ms bounds the upstream call's context, not ctx.
			callCtx := ctx
			if errors.Is(models.EndCause(opened.ctx), models.ErrRequestTimeLimit) {
				callCtx = opened.ctx
			}
			opened.lease.Complete(callCtx, upstreamErr)
			h.recordProviderOutcome(callCtx, servingProvider, opened.firstChunkLatency, upstreamErr)
		} else {
			opened.lease.Abandon()
		}
	}()

	// finalizeStream populates rc.Response with accumulated usage and runs
	// post-plugins (cost, credits, logging, otel, prometheus). Must be called
	// before every return from the streaming loop. When detach is true, uses
	// a background context so post-plugins run even after client disconnect.
	// It returns the stream's final chunk (empty choices, the billed usage,
	// the metadata when asked for), or nil when the client gets none: it
	// asked for neither usage nor metadata (wantsFinalStreamChunk), or the
	// request's context ended (detach). usage is the usage the client sees,
	// the one billed: the upstream's, or the estimate when the upstream sent
	// none (relayedStreamUsage: a managed or budgeted key's stream, or any
	// stream that relayed output; nil when neither is known). A
	// managed stream cut before the upstream reported its usage, for a reason
	// that is not its caller's stop, is charged at its hold instead
	// (markDispatchedWithoutUsage): the visible text misses hidden reasoning
	// and output not yet delivered. A stream its caller stopped keeps the
	// estimate of what was received, unless its cost could be asked for
	// (credits waitForCost).
	finalizeStream := func(detach bool) (final *models.StreamChunk, usage *models.Usage) {
		sseWriter.End()
		if flushRedaction != nil {
			flushRedaction()
			sseWriter.End()
		}
		effectiveUsage := lastUsage
		if effectiveUsage == nil && provisionalUsage != nil {
			effectiveUsage = provisionalUsage
		}
		effectiveUsage = streamed.atTier(effectiveUsage)
		bindStreamEvidence(rc, streamAttemptID, streamed.generation, effectiveUsage)
		markStreamCallEnd(rc, upstreamEnded, ctx, upstreamStreamCtx, clientWriteFailed, streamFailure)
		if callerStoppedStream(ctx, clientWriteFailed) {
			rc.SetMetadata("stream_outcome", "cancelled")
		}
		markUnfinishedStream(ctx, rc, streamAttemptID, upstreamEnded, clientWriteFailed)
		// Bundle-funded streams stopped, cut mid-stream, or reaching clean EOF
		// without complete usage settle at hold so hidden reasoning tokens
		// cannot leak free.
		if effectiveUsage.NeedsTokenEstimate() {
			markBundleDispatchedWithoutUsage(rc)
		}
		metered := h.meteredStreamUsage(ctx, rc, streamAttemptID, effectiveUsage, &streamed, upstreamEnded || streamFailure.StreamEnded(), clientWriteFailed)
		rc.Response = &models.ChatCompletionResponse{
			ID:               streamID,
			Object:           "chat.completion",
			Created:          streamCreated,
			Model:            rc.ResolvedModel,
			Usage:            metered,
			UpstreamProvider: streamed.provider,
		}
		// The checker has read a text answer: the rules do not read it again.
		// In disclaimer mode, or when only text was streamed and no org-level
		// answer readers need the assembly, skip re-running post-stage rules
		// even when bodies are captured for the request log so log status and
		// guardrail_results stay identical with and without body logging.
		if captureForRules && !capture.hasMoreThanText() {
			capture.drop()
			capture = nil
		}
		if streamChecker != nil && !rc.Flags.StreamGuardrailBlocked && readers == 0 && (!streamChecker.Stops() || !capture.hasMoreThanText()) {
			rc.Flags.NoAnswerToCheck = true
		}
		checks := checksContext(ctx, held, detach)
		capture.giveTo(checks, rc.Response)
		heldErr = refuseUnreadHeldChat(rc, held, capture)
		if streamChecker.Redacts() {
			checks = guardrails.WithStreamRulesChecked(checks)
		}
		h.engine.RunPostPlugins(checks, rc)
		h.recordAccountPoolOutcome(ctx, rc, upstreamErr)
		h.recordGenerationFor(rc)
		if detach {
			return nil, billedUsage(rc, metered)
		}
		if wantsFinalStreamChunk(rc) {
			final = h.buildStreamingMetadataChunk(rc, streamID, streamCreated, metered)
		}
		return final, billedUsage(rc, metered)
	}

	// For a client that did not ask for usage, each choice's finish chunk
	// waits for the upstream's end and goes out with the billed usage
	// (finishHold). send writes every other chunk as it comes.
	hold := newFinishHold(rc)
	send := func(chunk models.StreamChunk) error {
		release, held := hold.take(chunk)
		for _, c := range release {
			if err := sseWriter.RelayChunk(c); err != nil {
				return err
			}
		}
		if held {
			return nil
		}
		return sseWriter.RelayChunk(chunk)
	}
	flushRedaction = func() {
		if redactionFlushed || streamChecker == nil || !streamChecker.Redacts() {
			return
		}
		redactionFlushed = true
		if result := streamChecker.Finish(lastCheckCtx); result.Blocked {
			if !rc.Flags.StreamGuardrailBlocked {
				markStreamBlocked(rc, result)
			}
			return
		}
		streamChecker.StoreMatches(rc)
		// What a held stream writes here stays in the gateway, so it has a turn too.
		defer answer.CheckTurn(checksContext(ctx, held, false), 0)()
		for _, chunk := range streamChecker.Flush() {
			capture.observe(chunk)
			if !clientGetsStreamChunk(chunk) {
				continue
			}
			if err := send(chunk); err != nil {
				slog.Warn("error writing redacted stream tail", "request_id", rc.RequestID, "error", err)
			}
		}
	}

	writeHeld := func(usage *models.Usage) {
		for _, c := range hold.drain(usage) {
			if err := sseWriter.RelayChunk(c); err != nil {
				slog.Warn("error writing held stream finish chunk",
					"request_id", rc.RequestID,
					"error", err,
				)
				return
			}
		}
	}
	// heldRefusal is the error a held stream ends with instead of its
	// answer, once its post-plugins have run, or nil when the answer goes
	// out: blockErr (the streaming checker's block), heldErr, or the error
	// of an output check that withheld the answer.
	heldRefusal := func(blockErr *models.APIError) *models.APIError {
		switch {
		case blockErr != nil:
			return blockErr
		case heldErr != nil:
			return heldErr
		}
		return withheldAnswerError(rc)
	}
	// refuseHeld ends a held stream that is refused: none of its answer goes
	// out (what it holds and the finish chunks finishHold keeps are
	// dropped), only apiErr's error event.
	refuseHeld := func(apiErr *models.APIError) {
		held.discard()
		hold.drain(nil)
		sseWriter.WriteError(brokenStream(rc, rc.RedactAPIErrorForCaller(apiErr)))
	}
	// checkHeldTail runs the streaming checker's final check on a held
	// stream that the checker holds and that ends before the provider's
	// stream does (an upstream error, the deadline, a client gone). The
	// checker checks every check_interval characters, so the text after its
	// last check has not been read yet; released unread, it would hand the
	// client a blocked answer's tail. It returns the checker's block
	// (markStreamBlocked, so it is called before finalizeStream runs the
	// post-plugins), or nil when the checker passes the whole of what the
	// stream read, or the stream is not held by the checker. A disclaimer is
	// not added to a stream that failed.
	checkHeldTail := func() *models.APIError {
		if held == nil || !checkerBlocks {
			return nil
		}
		if res := streamChecker.Finish(lastCheckCtx); res.Blocked {
			return markStreamBlocked(rc, res)
		}
		return nil
	}
	// failStream ends the stream with apiErr's error event and no [DONE]
	// (an upstream error, the deadline). The post-plugins run first: the
	// error event says whether the call was charged (brokenStream). A held
	// finish chunk goes out before it, where it went before, with the billed
	// usage. A held stream is checked first, the streaming checker's final check and then its post-plugins:
	// what it holds goes out before the error event, or, when the checks
	// refuse it, only their error event.
	failStream := func(apiErr *models.APIError) {
		streamFailure = apiErr
		// The event names the cause class; the recorded failure is as it was.
		event := rc.RedactAPIErrorForCaller(withErrorClass(apiErr))
		// The error channel can win a select race against its queued evidence
		// chunk. The adapter carries the same evidence on the error as well.
		if apiErr.BillingEvidence != nil {
			streamed.generation.Observe(apiErr.BillingEvidence.Generation)
			lastUsage = models.MergeUsage(lastUsage, apiErr.BillingEvidence.Usage)
			streamed.nameTier(apiErr.BillingEvidence.Usage)
			if provider := apiErr.BillingEvidence.Generation.Provider; provider != "" {
				streamed.provider = provider
			}
		}
		detach := ctx.Err() != nil
		if held != nil {
			blockErr := checkHeldTail()
			_, usage := finalizeStream(detach)
			if refusal := heldRefusal(blockErr); refusal != nil {
				refuseHeld(refusal)
				return
			}
			held.release()
			writeHeld(usage)
			sseWriter.WriteError(brokenStream(rc, event))
			return
		}
		_, usage := finalizeStream(detach)
		writeHeld(usage)
		sseWriter.WriteError(brokenStream(rc, event))
	}
	// stopStream ends the stream the streaming checker stopped mid-stream,
	// with its error event (markStreamBlocked) and no [DONE]: as failStream
	// does, except that a held stream sends none of its answer.
	stopStream := func(apiErr *models.APIError) {
		if held == nil {
			failStream(apiErr)
			return
		}
		finalizeStream(false)
		refuseHeld(apiErr)
	}
	// failUpstream ends the stream an upstream error, or the deadline's cut
	// of its upstream call, ended mid-stream: failStream, with the failure
	// recorded first (rc.AddError), so the post-plugins and the request log
	// see the request failed (a 502 for a dropped upstream, a 504 for the
	// deadline) rather than a 200.
	failUpstream := func(apiErr *models.APIError) {
		rc.AddError(apiErr)
		failStream(apiErr)
	}

	var terminalErr *models.APIError
	var pendingDisclaimer string
	for {
		if len(chunks) == 0 {
			sseWriter.Rest()
		}
		// After observing a terminal error, consume queued chunks before
		// settlement. Their identity and usage precede that error upstream.
		// Never wait for more data once the ready queue is exhausted.
		if firstChunk == nil && terminalErr != nil {
			select {
			case chunk, ok := <-chunks:
				if ok {
					firstChunk = &chunk
				}
			default:
			}
			if firstChunk == nil {
				failUpstream(terminalErr)
				return
			}
		}
		if firstChunk != nil {
			chunk := *firstChunk
			if len(streamPrefixes) > 0 {
				chunk, streamPrefixes = streamPrefixes[0], streamPrefixes[1:]
			} else {
				firstChunk = nil
			}
			if streamID == "" && chunk.ID != "" {
				streamID = chunk.ID
			}
			if streamCreated == 0 && chunk.Created != 0 {
				streamCreated = chunk.Created
			}
			if len(chunk.Choices) > 0 && rc.ResolvedModel == "" {
				rc.ResolvedModel = chunk.Model
			}
			if chunk.ProvisionalUsage != nil {
				provisionalUsage = models.MergeUsage(provisionalUsage, chunk.ProvisionalUsage)
			}
			if chunk.Usage != nil {
				lastUsage = models.MergeUsage(lastUsage, chunk.Usage)
				chunk.Usage = nil // metered, never forwarded (see the loop below)
			}
			size := streamed.observe(chunk)

			if streamChecker != nil {
				sseWriter.Rest()
				res := streamChecker.ProcessChunk(checkerCtx, chunk)
				if res.Blocked {
					stopStream(markStreamBlocked(rc, res))
					return
				}
				if res.Disclaimer != "" && pendingDisclaimer == "" {
					pendingDisclaimer = res.Disclaimer
				}
				if streamChecker.Redacts() {
					if len(res.Chunks) == 0 {
						sseWriter.Withheld(size)
						continue
					}
					for _, safeChunk := range res.Chunks {
						capture.observe(safeChunk)
						if !clientGetsStreamChunk(safeChunk) {
							continue
						}
						if err := send(safeChunk); err != nil {
							clientWriteFailed = true
							if opened != nil && opened.cancel != nil {
								opened.cancel()
							}
							go func() {
								for range chunks {
								}
							}()
							finalizeStream(true)
							return
						}
					}
					continue
				}
			}
			capture.observe(chunk)

			if !clientGetsStreamChunk(chunk) {
				continue
			}
			if err := send(chunk); err != nil {
				slog.Warn("error writing stream chunk",
					"request_id", rc.RequestID,
					"error", err,
				)
				clientWriteFailed = true
				if opened != nil && opened.cancel != nil {
					opened.cancel()
				}
				go func() {
					for range chunks {
					}
				}()
				finalizeStream(true)
				return
			}
			continue
		}

		select {
		case chunk, ok := <-chunks:
			if !ok {
				// Adapters queue the terminal error before closing chunks. A
				// ready close must not turn that error into a successful [DONE]
				// or a generic gateway_timeout when the upstream already failed.
				select {
				case err := <-errCh:
					if err != nil {
						apiErr, isAPI := err.(*models.APIError)
						if !isAPI {
							apiErr = models.ErrInternal(err.Error())
						}
						upstreamErr = apiErr
						failUpstream(apiErr)
						return
					}
				default:
				}
				if streamCutError(upstreamStreamCtx, rc) != nil {
					// The deadline cut the stream; the provider closed it
					// without an error. Never a [DONE] for a cut answer.
					upstreamErr = streamCutError(upstreamStreamCtx, rc)
					failUpstream(streamCutError(upstreamStreamCtx, rc))
					return
				}
				if errors.Is(ctx.Err(), context.Canceled) {
					// The adapter closed the stream because the client left,
					// and this close was read before the request's end. The
					// stream ends as the request's end ends it (the ctx.Done
					// case below, which records the cancel), not as the
					// upstream's end. The channel is closed, so nothing is
					// left to drain.
					chunks = nil
					continue
				}
				// A close the request's end caused (the adapter stops on it)
				// is a cut, not the upstream's end.
				upstreamEnded = ctx.Err() == nil
				// Stream complete — run final guardrail check. answered is
				// set once the checker ended the stream with its error or
				// its disclaimer. A block's error event follows the held
				// finish chunk, when there is one, as it did before.
				answered := false
				var blockErr *models.APIError
				if streamChecker != nil {
					if res := streamChecker.Finish(lastCheckCtx); res.Blocked {
						blockErr = markStreamBlocked(rc, res)
						if held == nil && !hold.pending() {
							sseWriter.WriteError(brokenStream(rc, rc.RedactAPIErrorForCaller(blockErr)))
							blockErr = nil
						}
						answered = true
					} else if disclaimer := res.Disclaimer; disclaimer != "" || pendingDisclaimer != "" {
						streamChecker.StoreMatches(rc)
						if disclaimer == "" {
							disclaimer = pendingDisclaimer
						}
						pendingDisclaimer = ""
						disclaimerChunk := models.StreamChunk{
							Choices: []models.StreamChoice{
								{Delta: models.Delta{Content: &disclaimer}},
							},
						}
						sseWriter.RelayChunk(disclaimerChunk)
						answered = true
					} else {
						streamChecker.StoreMatches(rc)
					}
				}
				metadataChunk, usage := finalizeStream(false)
				if held != nil {
					// The checks have read the whole answer. A refused one
					// ends with only the guardrail's error event, then the
					// usage chunk when the client asked for usage, then
					// [DONE]; a passing one goes out as it came.
					if refusal := heldRefusal(blockErr); refusal != nil {
						refuseHeld(refusal)
						if metadataChunk != nil {
							if err := sseWriter.RelayChunk(*metadataChunk); err != nil {
								slog.Warn("error writing final stream metadata chunk",
									"request_id", rc.RequestID,
									"error", err,
								)
							}
						}
						sseWriter.WriteDone()
						return
					}
					held.release()
				}
				writeHeld(usage)
				if blockErr != nil {
					sseWriter.WriteError(brokenStream(rc, rc.RedactAPIErrorForCaller(blockErr)))
				}
				if !answered {
					// The output checks the post-plugins ran on the assembled
					// answer (a static rule, or an org's check) refused it:
					// the stream ends with that guardrail's error. This
					// stream was not held, so no check that refuses it was
					// expected to block.
					if apiErr := withheldAnswerError(rc); apiErr != nil {
						sseWriter.WriteError(brokenStream(rc, rc.RedactAPIErrorForCaller(apiErr)))
					}
				}
				if metadataChunk != nil {
					if err := sseWriter.RelayChunk(*metadataChunk); err != nil {
						slog.Warn("error writing final stream metadata chunk",
							"request_id", rc.RequestID,
							"error", err,
						)
					}
				}
				sseWriter.WriteDone()
				return
			}
			if streamID == "" && chunk.ID != "" {
				streamID = chunk.ID
			}
			if streamCreated == 0 && chunk.Created != 0 {
				streamCreated = chunk.Created
			}
			if len(chunk.Choices) > 0 && rc.ResolvedModel == "" {
				rc.ResolvedModel = chunk.Model
			}
			// A provider's usage is metered here and never forwarded, on
			// whatever chunk it rides: its usage chunk, its finish chunk (the
			// Anthropic adapter), Bedrock Converse's metadata chunk (one
			// empty choice and the usage), or every chunk (Gemini's
			// cumulative usageMetadata). The client gets the billed usage
			// once, from the gateway: on the final chunk when it asked
			// (wantsFinalStreamChunk), else on the held finish chunk.
			if chunk.ProvisionalUsage != nil {
				provisionalUsage = models.MergeUsage(provisionalUsage, chunk.ProvisionalUsage)
			}
			if chunk.Usage != nil {
				lastUsage = models.MergeUsage(lastUsage, chunk.Usage)
				chunk.Usage = nil
			}
			size := streamed.observe(chunk)

			// Run streaming guardrail check.
			if streamChecker != nil {
				sseWriter.Rest()
				res := streamChecker.ProcessChunk(checkerCtx, chunk)
				if res.Blocked {
					stopStream(markStreamBlocked(rc, res))
					return
				}
				if res.Disclaimer != "" && pendingDisclaimer == "" {
					pendingDisclaimer = res.Disclaimer
				}
				if streamChecker.Redacts() {
					if len(res.Chunks) == 0 {
						sseWriter.Withheld(size)
						continue
					}
					for _, safeChunk := range res.Chunks {
						capture.observe(safeChunk)
						if !clientGetsStreamChunk(safeChunk) {
							continue
						}
						if err := send(safeChunk); err != nil {
							slog.Warn("error writing stream chunk",
								"request_id", rc.RequestID, "error", err)
							clientWriteFailed = true
							if opened != nil && opened.cancel != nil {
								opened.cancel()
							}
							go func() {
								for range chunks {
								}
							}()
							finalizeStream(true)
							return
						}
					}
					continue
				}
			}
			capture.observe(chunk)

			// A chunk with no choice (the upstream's usage chunk) is metered
			// above and not sent.
			if !clientGetsStreamChunk(chunk) {
				continue
			}
			if err := send(chunk); err != nil {
				slog.Warn("error writing stream chunk",
					"request_id", rc.RequestID,
					"error", err,
				)
				clientWriteFailed = true
				if opened != nil && opened.cancel != nil {
					opened.cancel()
				}
				go func() {
					for range chunks {
					}
				}()
				finalizeStream(true)
				return
			}

		case err, ok := <-errCh:
			if !ok {
				errCh = nil
				continue
			}
			if err != nil {
				apiErr, isAPI := err.(*models.APIError)
				if !isAPI {
					apiErr = models.ErrInternal(err.Error())
				}
				upstreamErr = apiErr
				terminalErr = apiErr
				errCh = nil
			}

		case <-ctx.Done():
			// If the upstream already queued a terminal error (e.g. a 429) on
			// errCh before the deadline fired, keep that provider outcome rather
			// than overwriting it with a generic gateway_timeout.
			if outcome := closedStreamOutcome(ctx, errCh); outcome.err != nil && outcome.err != ctx.Err() {
				apiErr := outcome.apiError(ctx)
				upstreamErr = apiErr
				failUpstream(apiErr)
				return
			}
			// A server-side timeout counts against the provider; a client that
			// left does not (recordProviderOutcome).
			upstreamErr = ctx.Err()
			// The request's context ended before the upstream's stream did:
			// the client disconnected, or a server-side timeout fired while
			// it may still be reading (x-agentcc-request-timeout,
			// x-agentcc-timeout, the org's or the model's timeout, the
			// ceiling). streamCancel() in defer will stop guardrail
			// goroutines. Drain remaining chunks to unblock the provider
			// goroutine.
			if chunks != nil {
				go func() {
					for range chunks {
					}
				}()
			}
			// A deadline ends the stream with its gateway_timeout error event
			// (streamDeadlineError), recorded first, so the post-plugins see
			// the 504; a client that left gets none, nobody is reading.
			cutErr := streamDeadlineError(ctx, upstreamStreamCtx, rc)
			if cutErr != nil {
				streamFailure = cutErr
				rc.AddError(cutErr)
			}
			// Run post-plugins synchronously with detached context to avoid
			// data race with defer rc.Release() in the caller. A held finish
			// chunk is then written, best effort, with the billed usage: a
			// client still reading gets the finish_reason it got live before
			// the hold; for a client that is gone the write fails. The stream
			// ends there, never with [DONE]: after the deadline's error event,
			// or with nothing for a client that left; when it is held and the
			// checks refuse it, with only their error event (written best
			// effort too). A held stream gets the streaming checker's final
			// check first (checkHeldTail).
			blockErr := checkHeldTail()
			_, usage := finalizeStream(true)
			if held != nil {
				if refusal := heldRefusal(blockErr); refusal != nil {
					refuseHeld(refusal)
					return
				}
				held.release()
			}
			writeHeld(usage)
			if cutErr != nil {
				sseWriter.WriteError(brokenStream(rc, rc.RedactAPIErrorForCaller(cutErr)))
			}
			return
		}
	}
}

// chatStreamHolds says whether a chat stream is held (heldStream): an
// organization's check on the answer would block it, a rule in the config
// file at the post stage would (and no streaming checker reads the stream
// for the rules instead), or the streaming checker stops streams
// (checkerBlocks, checker.Blocks()). In disclaimer mode the checker does
// not block, and the stream is not held for its rules.
func chatStreamHolds(rc *models.RequestContext, checker *guardrails.StreamGuardrailChecker, checkerBlocks bool) bool {
	if rc.Flags.AnswerBlockers&models.AnswerReadByOrg != 0 || checkerBlocks {
		return true
	}
	return checker == nil && rc.Flags.AnswerBlockers&models.AnswerReadByRules != 0
}

// refuseUnreadHeldChat is called right before the post-plugins of a held
// chat stream. When the checks cannot read its whole answer (it went over
// maxHeldStreamBytes, the assembly dropped a choice, or a tool call is cut off
// or cannot be told from another), the guardrail plugin refuses it if one of
// its checks would block (heldStream.beforeChecks), and nil is returned; when only the streaming checker held
// it, it is refused here, as the checker's own block is, and the refusal is
// returned. nil when the checks can read it, the checker has refused it, or
// the stream is not held.
func refuseUnreadHeldChat(rc *models.RequestContext, held *heldStream, capture *streamCapture) *models.APIError {
	if held == nil || rc.Flags.StreamGuardrailBlocked || (!held.over && capture.complete()) {
		return nil
	}
	if rc.Flags.AnswerBlockers != 0 {
		held.beforeChecks(rc, capture.complete())
		return nil
	}
	reason := answerPartlyRead
	if held.over {
		reason = answerOverHoldBound
	}
	apiErr := models.ErrGuardrailBlocked("answer_unavailable",
		"Request blocked by guardrail: the streaming guardrail checks the model's answer, and "+reason)
	rc.Flags.GuardrailTriggered = true
	rc.Flags.AnswerRefused = true
	rc.SetMetadata("guardrail_action", "blocked")
	rc.SetMetadata("answer_unavailable", reason)
	rc.AddError(apiErr)
	return apiErr
}

// markStreamBlocked records that the streaming guardrail checker stopped the
// stream, so its log entry carries that status (403) and the guardrail
// action, and returns the error event the client gets (stream_blocked).
// Called before finalizeStream runs the post-plugins.
func markStreamBlocked(rc *models.RequestContext, res *guardrails.StreamCheckResult) *models.APIError {
	code := "stream_blocked"
	if res.AnswerUnavailable {
		code = "answer_unavailable"
		rc.MarkAnswerUnavailable(res.Message)
	}
	apiErr := models.ErrGuardrailBlocked(code, res.Message)
	res.StoreBlock(rc)
	rc.Flags.AnswerRefused = true
	rc.AddError(apiErr)
	return apiErr
}

func waitForFirstStreamChunk(ctx context.Context, chunks <-chan models.StreamChunk, errCh <-chan error) (*models.StreamChunk, error) {
	first, _, err := awaitCanonicalStreamStart(ctx, chunks, errCh)
	return first, err
}

func cancelAndDrainStream(cancel context.CancelFunc, chunks <-chan models.StreamChunk) {
	if cancel != nil {
		cancel()
	}
	if chunks == nil {
		return
	}
	go func() {
		for range chunks {
		}
	}()
}

// streamedOutput counts what a stream has sent the client, so a stream that
// ends without the upstream's usage chunk can still be billed, retaining the
// upstream provider identity.
type streamedOutput struct {
	chars      int
	provider   string
	generation models.GenerationEvidence
	tier       string // the service tier that the last chunk to name one named
}

// atTier is u with the service tier that the stream named.
func (o *streamedOutput) atTier(u *models.Usage) *models.Usage {
	if u == nil || o.tier == "" {
		return u
	}
	named := *u // the provider may still hold u
	named.ServiceTier = o.tier
	return &named
}

// nameTier takes the service tier of u, the usage of the error that ended the stream.
func (o *streamedOutput) nameTier(u *models.Usage) {
	if u != nil && u.ServiceTier != "" {
		o.tier = u.ServiceTier
	}
}

// observe says how much text chunk has.
func (o *streamedOutput) observe(chunk models.StreamChunk) (size int) {
	if tier := chunk.AnsweredTier(); tier != "" {
		o.tier = tier
	}
	o.generation.Observe(models.GenerationFromResponse(&chunk))
	if chunk.UpstreamProvider != "" {
		o.provider = chunk.UpstreamProvider
	}
	for _, c := range chunk.Choices {
		if c.Delta.Content != nil {
			size += len(*c.Delta.Content)
		}
		if c.Delta.ReasoningContent != nil {
			size += len(*c.Delta.ReasoningContent)
		}
		size += c.Delta.CallBytes()
	}
	o.chars += size
	return size
}

// meteredStreamUsage is the usage a stream of chat chunks (chat,
// completions) is billed on, once it has ended: the reported one, completed
// with the estimate of what was received (relayedStreamUsage) where the
// upstream measured nothing. nil means that neither is known. A stream cut
// before the upstream reported its usage, for a reason that is not its
// caller's stop, is marked for its hold (markDispatchedWithoutUsage).
func (h *Handlers) meteredStreamUsage(ctx context.Context, rc *models.RequestContext, attemptID string, reported *models.Usage, o *streamedOutput, upstreamEnded, clientWriteFailed bool) *models.Usage {
	if streamCutShouldBillHold(ctx, upstreamEnded, clientWriteFailed) && reported.NeedsTokenEstimate() {
		markDispatchedWithoutUsage(rc, attemptID)
	}
	metered := reported
	if metered.NeedsTokenEstimate() {
		metered = billing.CompleteUsage(metered, relayedStreamUsage(rc, reported, o, h.keyBudgeted(rc)))
	}
	if metered == nil {
		return nil
	}
	if metered.TotalTokens == 0 {
		// Split reports may measure both dimensions without sending a
		// total. Match Messages: settle and return their sum, without
		// mutating the provider's shared usage object.
		usage := *metered
		usage.TotalTokens = usage.PromptTokens + usage.CompletionTokens
		metered = &usage
	}
	if metered.Estimated {
		rc.Metadata["usage_estimated"] = "true"
	}
	return metered
}

// estimatedStreamUsage bills a managed stream that ended before the
// upstream reported usage — the client disconnected, the upstream failed, or
// a guardrail cut it off. The upstream has still charged for the prompt and
// for what it generated, so the request is billed on an estimate (prompt
// tokens from the messages, output at ~4 characters a token) rather than not
// at all. A managed stream cut that way for a reason that is not its
// caller's stop settles at its hold instead (markDispatchedWithoutUsage); the
// estimate stays its token counts. A managed stream its caller stopped, or
// the upstream ended without usage, keeps the estimate. A
// budgeted key's stream on the org's own provider (BYOK) is
// estimated the same way, so the key's budget moves when a
// client drops each stream before its usage chunk. Any other stream is
// estimated only when it relayed output without any usage
// (relayedStreamUsage).
func estimatedStreamUsage(rc *models.RequestContext, o *streamedOutput, budgetedKey bool) *models.Usage {
	if (rc.Metadata["billing_mode"] != billingManaged && !budgetedKey) || rc.Request == nil {
		return nil
	}
	return o.atTier(billing.EstimateUsage(rc.SentRequest(), o.chars))
}

// relayedStreamUsage is the estimate a stream that ended without the
// upstream's complete usage is billed on: a managed or budgeted key's
// stream's (estimatedStreamUsage), or, for any other stream that relayed
// output but got no usage at all (an upstream reports usage only in its last
// event, so a stream cut at its deadline, by the upstream or by a client
// that left has none), the same estimate of its prompt and of the output
// relayed. The provider bills that output, so the stream is priced rather
// than logged with no tokens. Two reports the line's adapters send where
// public's send none count as none: an object only carrying media evidence
// (Gemini's chunks without usageMetadata, usageOnlyCarriesMedia), and a
// stream-start report whose output count is still to come (Anthropic's and
// Bedrock's message_start, models.Usage.OutputPending), which keeps its
// measured prompt and is completed with the output estimate. Another key's
// stream that relayed nothing, or that got any other usage report, partial
// or not, keeps what it got.
func relayedStreamUsage(rc *models.RequestContext, reported *models.Usage, o *streamedOutput, budgetedKey bool) *models.Usage {
	if estimate := estimatedStreamUsage(rc, o, budgetedKey); estimate != nil {
		return estimate
	}
	if o.chars == 0 || rc.Request == nil {
		return nil
	}
	if reported != nil && !usageOnlyCarriesMedia(reported) && !reported.OutputPending() {
		return nil
	}
	return o.atTier(billing.EstimateUsage(rc.SentRequest(), o.chars))
}

// usageOnlyCarriesMedia reports a usage object that exists only to carry
// media evidence (gemini attachMedia): it measured no count and no cost.
func usageOnlyCarriesMedia(u *models.Usage) bool {
	return u != nil && u.Media != nil && !u.HasPromptTokens() && !u.HasCompletionTokens() && !u.HasReportedCost() &&
		u.CompletionTokenFloor() == 0 && u.PromptTokens == 0 && u.CompletionTokens == 0 && u.TotalTokens == 0
}

// estimatedManagedStreamUsage preserves the managed-only callers' contract.
func estimatedManagedStreamUsage(rc *models.RequestContext, o *streamedOutput) *models.Usage {
	return estimatedStreamUsage(rc, o, false)
}

// callerStoppedStream reports whether a stream ended because its caller
// stopped it: the client went away, so the request's
// context was cancelled (a timeout ends it with DeadlineExceeded instead), or
// a write to the client failed while no deadline had passed. Such a stream
// is charged on what was received, the visible-text estimate, unless its cost
// could be asked for (credits waitForCost).
func callerStoppedStream(ctx context.Context, clientWriteFailed bool) bool {
	if isServerShutdown(ctx) {
		return false
	}
	switch err := ctx.Err(); {
	case errors.Is(err, context.Canceled):
		return true
	case errors.Is(err, context.DeadlineExceeded):
		return false
	}
	return clientWriteFailed
}

// streamCutShouldBillHold reports whether a stream that ended before the
// upstream reported its usage should be settled at its attempt's hold instead
// of the visible-text estimate: true for upstream or deadline cuts, false when
// the upstream finished cleanly, the caller stopped it, or our own shutdown
// cut the stream.
func streamCutShouldBillHold(ctx context.Context, upstreamEnded, clientWriteFailed bool) bool {
	return !upstreamEnded && !callerStoppedStream(ctx, clientWriteFailed) && !isServerShutdown(ctx)
}
