package server

import (
	"context"
	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"maps"
	"net/http"
	"slices"
	"time"
)

// routedStream is the admitted, response-bound stream start shared by chat and
// Messages. The caller owns cancellation only after this function succeeds.
type routedStream struct {
	chunks   <-chan models.StreamChunk
	errors   <-chan error
	first    *models.StreamChunk
	prefixes []models.StreamChunk
	provider providers.Provider
	lease    *routing.ProbeLease
	ctx      context.Context
	cancel   context.CancelFunc

	// firstChunkLatency is how long the serving attempt took to its first
	// chunk: the latency its outcome is recorded with when the stream ends.
	firstChunkLatency time.Duration
}

func (h *Handlers) openRoutedStream(ctx context.Context, rc *models.RequestContext, provider providers.Provider, orgCfg *tenant.OrgConfig, defaultRetry bool) (*routedStream, error) {
	// No attempt runs on an unfixed plan route: routing fixed it already
	// (resolveRoute, AnthropicMessages), so this only ever fixes one for a
	// request that reached dispatch without routing, from its state before
	// any attempt (fallback_plan.go).
	h.fixFallbackRoute(rc)
	var chunks <-chan models.StreamChunk
	var errCh <-chan error
	var firstChunk *models.StreamChunk
	var streamPrefixes []models.StreamChunk
	var servingProvider providers.Provider
	var servingLease *routing.ProbeLease
	var upstreamStreamCancel context.CancelFunc
	var upstreamStreamCtx context.Context // the serving attempt's upstream call (I3: streamCutError)
	// The serving attempt's time to its first chunk.
	var firstChunkLatency time.Duration
	var servingTimeout time.Duration
	var reqCtx context.Context

	effectiveFailover := h.effectiveFailover(orgCfg)

	// openStream makes one stream attempt (call-order steps 14 and 15): it
	// ends when the first chunk arrives or the attempt fails. prev is the
	// previous attempt's error, nil for the first. asked is the id whose own
	// timeout goes first (withModelAttemptTimeout).
	//
	// callCtx bounds an attempt only until its first chunk. The stream itself
	// lives on the request context: failover cancels callCtx as soon as the
	// attempt returns, which would otherwise end the stream after one chunk.
	// The model's own timeout (model_timeouts) bounds that start too, as it
	// bounds a non-stream attempt: a start it cuts is a 504 the failover and
	// the model fallbacks move on from.
	openStream := func(hopCtx context.Context, callProvider providers.Provider, providerID, asked string, kind models.AttemptKind, prev error) error {
		if chain := messagesChainFrom(hopCtx); chain != nil && !chain.takes(rc, callProvider) {
			return routing.SkipHop(prev, models.ReasonPolicy)
		}
		if err := h.passesOverLackedTool(rc, callProvider, kind, providerID, prev); err != nil {
			return err
		}
		models.StreamAgain(hopCtx)
		attemptIdleTimeout := h.streamAttemptIdleTimeout(hopCtx, rc, orgCfg, asked, rc.Request.Model)
		callCtx, cancelModelTimeout, _ := h.withModelAttemptTimeout(hopCtx, rc, orgCfg, asked, rc.Request.Model)
		defer cancelModelTimeout()
		if refusal := h.scheduledDispatchRefusal(callCtx, rc); refusal != nil {
			return routing.RejectDispatch(refusal)
		}
		h.settleMessagesThinking(rc, providerID, rc.Request)
		if err := h.uncheckedInputRefusalForProvider(callCtx, rc, callProvider, providerID); err != nil {
			return err
		}
		beginCtx, finish, refusal := h.startAttempt(callCtx, rc, kind, h.attemptReason(prev), providerID, rc.Request.Model, credentialType(rc), callProvider)
		if refusal != "" { // I3: an attempt past the deadline is never dispatched
			return routing.SkipHop(prev, refusal)
		}
		// The attempt startAttempt just recorded, the request's latest.
		attemptID := latestStreamAttempt(rc)
		h.rewriteUpstreamRouting(rc, callProvider, rc.Request)
		attemptCtx, attemptCancel := streamAttemptContext(ctx, rc) // I3: the deadline cuts a stream that started
		if explicit, ok := models.ExplicitTimeout(callCtx); ok {
			attemptCtx = models.WithExplicitTimeout(attemptCtx, explicit)
		}
		// Preserve the admitted credential without inheriting the short-lived
		// failover context's cancellation after the first chunk.
		attemptCtx = models.CopyInclusiveCredential(attemptCtx, beginCtx)
		attemptCtx, accepted := models.ObserveStreamAcceptance(attemptCtx)
		// Whether the start was sent and answered, observed
		// as a non-stream call is (dispatchTrace).
		clearDispatchedWithoutUsage(rc)
		clearCallEnd(rc)
		sent := dispatchTrace{wrote: h.beforeSend(rc)}
		attemptCtx = sent.trace(attemptCtx)
		// A failed start cancels, but does not join, the provider goroutine.
		// Keep rc.Request as the routing/logging state; no later hop may write
		// the request that this hop is still encoding. Per-hop rewrites also
		// change Extra keys and message headers, so isolate those containers.
		handed := rc.Request
		request := *handed
		request.Extra = maps.Clone(rc.Request.Extra)
		request.Messages = slices.Clone(rc.Request.Messages)
		// This attempt's outcome is recorded once (recordProviderOutcome), on the
		// request's context: a failed start here, a started stream's end by
		// the stream's reader with firstChunkLatency.
		started := time.Now()
		markScheduledDispatch(callCtx)
		var candidateChunks <-chan models.StreamChunk
		var candidateErrCh <-chan error
		var chunk *models.StreamChunk
		var prefixes []models.StreamChunk
		longer := false
		begun := func(ctx context.Context, chunks <-chan models.StreamChunk, errs <-chan error) (err error) {
			candidateChunks, candidateErrCh = chunks, errs
			if chunks != nil {
				chunk, prefixes, longer, err = waitForStreamStart(ctx, attemptCtx, started, chunks, errs, false)
			}
			if err != nil && sent.preparing.Load() {
				if ctx.Err() == context.DeadlineExceeded {
					err = models.ErrEndedBeforeSend(ctx) // as the adapter says a moment later
				} else if attemptCtx.Err() == context.DeadlineExceeded {
					err = models.ErrEndedBeforeSend(attemptCtx)
				}
			}
			return err
		}
		var err error
		known := h.passedOver(rc)
		if known != nil {
			none, why := failedStream(known)
			err = begun(beginCtx, none, why)
		} else {
			err = h.dispatchStreamChatCompletion(beginCtx, attemptCtx, rc, callProvider, &request, begun)
		}
		if candidateChunks == nil {
			attemptCancel()
			err := models.ErrUpstreamProvider(http.StatusBadGateway, "upstream provider returned no stream")
			h.recordProviderOutcome(ctx, callProvider, time.Since(started), err)
			finish(nil, nil, err)
			h.notCharged(rc)
			return err
		}

		// Once waitForManagedStreamStart returns err == nil, real model output
		// has already arrived. Preserve any already-queued terminal error on a
		// saved channel so the stream commits HTTP 200 deterministically and
		// relays buffered output before delivering the error mid-stream.
		if err == nil {
			if queued := pendingStreamOutcome(candidateErrCh); queued != nil {
				saved := make(chan error, 1)
				saved <- queued
				close(saved)
				candidateErrCh = saved
			}
		}
		stampProvider(rc, err, providerID)
		if known == nil {
			h.goneModels.note(rc.Ended.At, h.deprecationNow(), err)
		}
		answered := err
		if err == nil {
			if err = heldBackInput(rc, handed); err != nil {
				chunk = nil
			}
		}
		var usage *models.Usage
		if chunk != nil {
			usage = chunk.Usage
		}
		if usage.NeedsTokenEstimate() && err != nil && accepted.Load() && ctx.Err() == context.Canceled {
			usage = billing.CompleteUsage(usage, estimatedManagedStreamUsage(rc, &streamedOutput{}))
		}
		// A managed start that was sent and got no answer at all (the
		// deadline cut it before any response byte, or the transport failed
		// once the upstream had it) is charged at its own hold, the same class
		// as a non-stream call (markDispatchedWithoutUsage). A start that got
		// an upstream status, or that its caller stopped before any answer,
		// stays void. Read before finish, which
		// releases the attempt's context.
		// The gateway's own shutdown stops a start as its caller does.
		stopped := callerStoppedStream(ctx, false) || isServerShutdown(ctx)
		unanswered := err != nil && usage.NeedsTokenEstimate() && !stopped && sent.unanswered(beginCtx, err)
		// Why a start that was sent ended before its first chunk, including
		// a caller's stop (not charged at the hold, but still why it ended).
		if err != nil && (unanswered || (sent.sent() && stopped)) {
			markCallEnd(rc, callEndAfter(err, attemptCtx, beginCtx))
		}
		finish(chunk, usage, err)
		if unanswered {
			markDispatchedWithoutUsage(rc, attemptID)
		} else if err != nil {
			h.notCharged(rc)
		}
		rc.UpdateAttempt(attemptID, func(a *models.Attempt) { a.StreamCostLookup = accepted.CostLookup() })
		if unanswered || (err != nil && sent.sent() && callerStoppedStream(ctx, false)) {
			markUnfinishedStream(ctx, rc, attemptID, false, false)
		}
		// Bundle-funded streams settle at hold once written upstream if cut by
		// client cancel, timeout, or transport failure before usage arrives.
		if err != nil && usage.NeedsTokenEstimate() && models.BundleFunded(rc) && sent.sent() && (callerStoppedStream(ctx, false) || sent.unanswered(beginCtx, err)) {
			markBundleDispatchedWithoutUsage(rc)
		}
		if err != nil {
			if known == nil {
				h.recordProviderOutcome(attemptCtx, callProvider, time.Since(started)-answer.Waited(attemptCtx, started), answered)
			}
			cancelAndDrainStream(attemptCancel, candidateChunks)
			if longer && err != context.DeadlineExceeded {
				return err
			}
			if reqCtx != nil {
				return wrapAttemptTimeout(reqCtx, callCtx, err)
			}
			return wrapAttemptTimeout(hopCtx, callCtx, err)
		}
		latency := time.Since(started) - answer.Waited(attemptCtx, started)

		if upstreamStreamCancel != nil {
			cancelAndDrainStream(upstreamStreamCancel, chunks)
		}
		upstreamStreamCancel = attemptCancel
		upstreamStreamCtx = attemptCtx
		servingProvider = callProvider
		recordServedBy(rc, callProvider)
		h.pinPromptCacheProvider(rc, rc.Model, providerID)
		firstChunkLatency = latency
		servingTimeout = attemptIdleTimeout
		chunks = candidateChunks
		errCh = candidateErrCh
		firstChunk = chunk
		if chunk != nil && chunk.Model != "" {
			rc.ResolvedModel = chunk.Model // x-agentcc-model-used names the model that served
		}
		streamPrefixes = prefixes
		return nil
	}

	providerCall := func(ctx context.Context, rc *models.RequestContext) error {
		ctx, release := withRequestDeadline(ctx, rc) // I3: a retry backoff ends at the request deadline
		defer release()
		reqCtx = ctx
		originalModel, routedProvider := rc.Request.Model, rc.Provider
		originalOverride := rc.Flags.UpstreamOverride
		originalGroupModel := rc.Flags.FallbackAccessGroupModel
		orgID := rc.Metadata["org_id"]
		h.planHedge(rc, orgCfg)
		h.allowPassingOver(rc, orgCfg, effectiveFailover, h.effectiveFallbackPlan(rc, rc.FallbackRoute()))

		tryModelFallbacks := func(firstErr error) error {
			if rejected := routing.DispatchRejection(firstErr); rejected != nil {
				return rejected
			}
			if !shouldTryModelFallback(effectiveFailover, rc, orgCfg, firstErr) {
				h.recordProviderRateLimitRejection(rc, firstErr)
				return firstErr
			}

			// The request's fallback plan, as admission judged it: resolved
			// on the route routing fixed (fallback_plan.go), never on
			// rc.Request.Model, which a provider failover has rewritten to a
			// target's model_override.
			modelChain := h.effectiveFallbackPlan(rc, rc.FallbackRoute())
			if len(modelChain) > 0 {
				if refusal := h.scheduledRequestedModelRefusal(ctx, rc); refusal != nil {
					return refusal
				}
			}

			lastErr, skipsBefore := firstErr, rc.SkippedHopCount()
			for fbModel := range fallbackTries(rc, modelChain) {
				fallbackModel := fbModel
				excluded := make(map[string]bool)
				for ctx.Err() == nil {
					fbProvider, fbProviderID, resolvedModel, ok := h.admitModelFallbackExcluding(ctx, orgID, orgCfg, rc, fallbackModel, excluded)
					if !ok || excluded[fbProviderID] {
						break
					}
					if isScheduledReplay(ctx) {
						refusal, stop := h.scheduledCandidateRefusal(ctx, rc, fallbackModel, resolvedModel, fbProviderID)
						if stop {
							return refusal
						}
						if refusal != nil {
							excluded[fbProviderID] = true
							continue
						}
						rc.Flags.UpstreamOverride = models.UpstreamOverride{Logical: fallbackModel, Upstream: resolvedModel}
						rc.Flags.FallbackAccessGroupModel = fallbackModel
					}

					rc.Provider = fbProviderID
					rc.Request.Model = resolvedModel
					if inspErr := h.reAdmitChangedInspection(ctx, rc); inspErr != nil {
						return inspErr
					}
					fbHold, fbLease, admitErr := h.admitDirectProvider(ctx, h.healthMonitor.CircuitBreakerRegistry(), rc, fbProviderID, fbProvider)
					if admitErr != nil {
						lastErr = admitErr
						if routing.IsCircuitOpen(admitErr) || h.isProviderRateLimitErr(admitErr) {
							excluded[fbProviderID] = true
							continue
						}
						break
					}
					err := h.retryLeasedCall(ctx, orgCfg, false, fallbackKind(rc), lastErr, fbLease, func(ctx context.Context, kind models.AttemptKind, previous error) error {
						return openStream(ctx, fbProvider, fbProviderID, fallbackModel, kind, previous)
					})
					if err == nil {
						fbHold.Attach(rc)
						servingLease = fbLease
						rc.Flags.FallbackUsed = true
						rc.Metadata["original_model"] = originalModel
						rc.Metadata["fallback_model"] = resolvedModel
						return nil
					}
					fbHold.Rollback()
					lastErr = err
					if refusal := policyRefusal(rc, err); refusal != nil {
						rc.Request.Model = originalModel
						return refusal
					}
					if isGatewayToolRequestError(err) {
						rc.Request.Model = originalModel
						return err
					}
					if !routing.IsCircuitOpen(err) && !h.isProviderRateLimitErr(err) {
						break
					}
					excluded[fbProviderID] = true
				}
			}

			rc.Request.Model = originalModel
			finalErr := chainError(rc, skipsBefore, firstErr, lastErr)
			h.recordProviderRateLimitRejection(rc, finalErr)
			return finalErr
		}

		// The failover chatFailover chose: with of, a customer key's over its
		// org's own providers (target ids map to the org's instances).
		if fo, of, key := h.chatFailover(ctx, rc, orgCfg, effectiveFailover); fo != nil && !keepsModelMapProvider(ctx, rc) {
			hops := newFailoverHops(rc, of)
			// One attempt on p, the instance providerID names (targetID is the
			// failover's own id for it).
			attempt := func(callCtx context.Context, providerID, targetID string, p providers.Provider, model string) error {
				kind, admitted := hops.next(h, rc, orgCfg, providerID, model, p)
				if !admitted {
					return hops.lastErr
				}
				rc.Request.Model = model
				var started time.Time
				if of != nil {
					started = time.Now()
				}
				asked := ""
				if providerID == routedProvider && model == originalModel {
					asked = rc.Model
				}
				err := openStream(callCtx, p, providerID, asked, kind, hops.lastErr)
				hops.lastErr = err
				if of != nil {
					of.record(callCtx, targetID, started, err)
				}
				return err
			}
			modelFor := func(modelOverride string) string {
				if modelOverride != "" {
					return modelOverride
				}
				return originalModel
			}
			var result *routing.FailoverResult
			var err error
			if of != nil {
				// A customer key over its org's own providers: target ids map
				// to the org's instances, whose breakers are the org failover's.
				result, err = h.executeOrgFailover(ctx, rc, fo, of, key, func(callCtx context.Context, targetID string, modelOverride string) error {
					model := modelFor(modelOverride)
					p, providerID, err := of.target(h, targetID, model)
					if err != nil {
						return err
					}
					return attempt(callCtx, providerID, targetID, p, model)
				})
			} else {
				// The gateway's failover (key is rc.Model): an org's override
				// instance gets a breaker of its own per (org, provider)
				// (executeProviderFailover).
				result, err = h.executeProviderFailover(h.withScheduledTargetGroups(ctx, rc), rc, fo, orgCfg, func(callCtx context.Context, providerID string, p providers.Provider, modelOverride string) error {
					if modelOverride != "" {
						rc.Flags.UpstreamOverride = models.UpstreamOverride{Logical: rc.Model, Upstream: modelOverride}
						rc.Flags.FallbackAccessGroupModel = ""
					} else {
						rc.Flags.UpstreamOverride = originalOverride
						rc.Flags.FallbackAccessGroupModel = originalGroupModel
					}
					return attempt(callCtx, providerID, providerID, p, modelFor(modelOverride))
				}, &servingLease)
			}
			if err != nil {
				return tryModelFallbacks(err)
			}
			if result != nil {
				rc.Provider = of.recorded(result.ProviderID)
				if result.ModelOverride != "" {
					rc.Request.Model = result.ModelOverride
				}
				if result.FallbackUsed {
					rc.Flags.FallbackUsed = true
					rc.Metadata["original_provider"] = of.recorded(result.OriginalProvider)
					rc.Metadata["fallback_provider"] = of.recorded(result.ProviderID)
				}
				if result.StrategyName != "" {
					rc.Metadata["routing_strategy"] = result.StrategyName
				}
				if of != nil {
					of.stampStrategy(rc)
				}
			}
			return nil
		}

		directHold, directLease, admitErr := h.admitDirectProvider(ctx, h.healthMonitor.CircuitBreakerRegistry(), rc, rc.Provider, provider)
		if admitErr != nil {
			return tryModelFallbacks(admitErr)
		}
		if err := h.retryLeasedCall(ctx, orgCfg, defaultRetry, models.AttemptPrimary, nil, directLease, func(ctx context.Context, kind models.AttemptKind, previous error) error {
			return openStream(ctx, provider, rc.Provider, rc.Model, kind, previous)
		}); err != nil {
			directHold.Rollback()
			return tryModelFallbacks(err)
		}
		directHold.Attach(rc)
		servingLease = directLease
		return nil
	}

	err := providerCall(ctx, rc)
	if err != nil {
		if upstreamStreamCancel != nil {
			upstreamStreamCancel()
		}
		return nil, err
	}
	if servingTimeout > 0 && models.StreamLimitTimeout(ctx) > servingTimeout {
		models.StreamSetTimeout(ctx, servingTimeout)
	}
	models.StreamStarted(ctx)
	return &routedStream{chunks: chunks, errors: errCh, first: firstChunk, prefixes: streamPrefixes, provider: servingProvider, lease: servingLease, ctx: upstreamStreamCtx, cancel: upstreamStreamCancel, firstChunkLatency: firstChunkLatency}, nil
}
