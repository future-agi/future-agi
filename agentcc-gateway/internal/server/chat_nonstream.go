package server

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptrace"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	capbudget "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func (h *Handlers) handleNonStream(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, provider providers.Provider, orgCfg *tenant.OrgConfig) {
	served, err := h.runNonStream(ctx, rc, provider, orgCfg)
	h.finishNonStream(ctx, w, rc, served, err)
}

// runNonStream runs a non-streaming chat completion through the pipeline
// (call-order steps 12 to 16) on provider, the provider routing resolved for
// rc, with the org's (or the global) failover and model fallbacks, and leaves
// the result on rc. The synchronous handler and async jobs both run it, so a
// job is routed, gated and billed as its request would have been.
//
// It also returns the provider instance that served the response. Retries can
// switch between the base instance and an org's instance with the same ID,
// so x-agentcc-timeout-ms reads the client timeout of this instance rather
// than one rebuilt from routing metadata.
//
// runners, when given, runs the provider call in place of the pipeline.
func (h *Handlers) runNonStream(ctx context.Context, rc *models.RequestContext, provider providers.Provider, orgCfg *tenant.OrgConfig, runners ...callRunner) (providers.Provider, error) {
	// No attempt runs on an unfixed plan route: routing fixed it already
	// (resolveRoute, AnthropicMessages, and an async job's clone carries it),
	// so this only ever fixes one for a request that reached dispatch without
	// routing, from its state before any attempt (fallback_plan.go).
	h.fixFallbackRoute(rc)
	if rc.Flags.AdmissionDryRun != nil {
		return provider, nil
	}
	run := h.runThroughPipeline
	if len(runners) > 0 {
		run = runners[0]
	}
	// Fix the request's fallback route before any attempt or failover rewrites
	// rc.Request.Model (no-op if routing already fixed it).
	h.fixFallbackRoute(rc)

	// Determine effective failover: org routing config takes priority over global.
	effectiveFailover := h.effectiveFailover(orgCfg)

	if !keepsModelMapProvider(ctx, rc) {
		if fo, of, key := h.chatFailover(ctx, rc, orgCfg, effectiveFailover); fo != nil {
			return h.runNonStreamWithFailover(ctx, rc, fo, effectiveFailover, orgCfg, of, key, run)
		}
	}

	// The request's fallback plan, as admission judged it: resolved on the
	// route routing fixed (fallback_plan.go).
	modelChain := h.effectiveFallbackPlan(rc, rc.FallbackRoute())
	h.allowPassingOver(rc, orgCfg, effectiveFailover, modelChain)

	originalModel := rc.Request.Model
	orgID := rc.Metadata["org_id"]
	servingProvider := provider

	providerCall := func(ctx context.Context, rc *models.RequestContext) error {
		ctx, release := withRequestDeadline(ctx, rc) // the request deadline
		defer release()
		h.planHedge(rc, orgCfg)
		var resp *models.ChatCompletionResponse
		activeProvider := provider
		err := h.retryRoutedCall(ctx, orgCfg, false, models.AttemptPrimary, nil, func(ctx context.Context, kind models.AttemptKind, previous error) error {
			callCtx, _ := answer.NewProviderDoneClock(ctx)
			return h.callProvider(callCtx, h.healthMonitor.CircuitBreakerRegistry(), rc, activeProvider, func() error {
				attemptCtx, attemptCancel, _ := h.withModelAttemptTimeout(callCtx, rc, orgCfg, rc.Model, originalModel)
				defer attemptCancel()
				var err error
				resp, err = h.callChat(attemptCtx, rc, activeProvider, rc.Provider, kind, previous)
				return wrapAttemptTimeout(callCtx, attemptCtx, err)
			})
		})
		// Automatic in-request 429/529/503 failover across remaining Connected Accounts (Truth F3).
		if err != nil && rc.Metadata != nil && rc.Metadata["account_pool_id"] != "" {
			poolExcluded := make(map[string]bool)
			for poolHops := 0; poolHops < 3 && err != nil; poolHops++ {
				nextProv, ok := h.failoverAccountPoolAttempt(ctx, rc, orgID, orgCfg, rc.Model, poolExcluded, err)
				if !ok {
					break
				}
				activeProvider = nextProv
				servingProvider = nextProv
				hold, rlErr := h.admitProviderRateLimit(ctx, rc, rc.Provider, true)
				if rlErr != nil {
					err = rlErr
					break
				}
				resp, err = h.callChat(ctx, rc, activeProvider, rc.Provider, models.AttemptFailover, err)
				if err != nil {
					hold.Rollback()
				} else {
					hold.Attach(rc)
				}
			}
		}
		if err == nil {
			recordServedBy(rc, activeProvider)
			h.pinPromptCacheProvider(rc, rc.Model, rc.Provider)
			rc.Response = resp
			rc.ResolvedModel = resp.Model
			inspectOutput(ctx, rc)
			return nil
		}

		if rejected := routing.DispatchRejection(err); rejected != nil {
			return rejected
		}
		if len(modelChain) == 0 || !shouldTryModelFallback(effectiveFailover, rc, orgCfg, err) {
			h.recordProviderRateLimitRejection(rc, err)
			return err
		}
		// Record the pooled account's own failure (e.g. 401/500/502) before model
		// fallback runs, so a succeeding fallback hop does not overwrite or hide
		// the pooled account's outcome.
		if rc.Metadata != nil && rc.Metadata["account_pool_id"] != "" {
			h.recordAccountPoolOutcome(ctx, rc, err)
		}
		if refusal := h.scheduledRequestedModelRefusal(ctx, rc); refusal != nil {
			return refusal
		}

		lastErr, skipsBefore := err, rc.SkippedHopCount()
		for fbModel := range fallbackTries(rc, modelChain) {
			excluded := make(map[string]bool)
			for ctx.Err() == nil {
				fbProvider, fbProviderID, resolvedModel, ok := h.admitModelFallbackExcluding(ctx, orgID, orgCfg, rc, fbModel, excluded)
				if !ok || excluded[fbProviderID] {
					break
				}
				if isScheduledReplay(ctx) {
					refusal, stop := h.scheduledCandidateRefusal(ctx, rc, fbModel, resolvedModel, fbProviderID)
					if stop {
						return refusal
					}
					if refusal != nil {
						excluded[fbProviderID] = true
						continue
					}
					rc.Flags.UpstreamOverride = models.UpstreamOverride{Logical: fbModel, Upstream: resolvedModel}
					rc.Flags.FallbackAccessGroupModel = fbModel
				}

				rc.Provider = fbProviderID
				rc.Request.Model = resolvedModel

				if inspErr := h.reAdmitChangedInspection(ctx, rc); inspErr != nil {
					return inspErr
				}
				var fbResp *models.ChatCompletionResponse
				fbCallErr := h.retryRoutedCall(ctx, orgCfg, false, fallbackKind(rc), lastErr, func(ctx context.Context, kind models.AttemptKind, previous error) error {
					callCtx, _ := answer.NewProviderDoneClock(ctx)
					return h.callProvider(callCtx, h.healthMonitor.CircuitBreakerRegistry(), rc, fbProvider, func() error {
						attemptCtx, attemptCancel, _ := h.withModelAttemptTimeout(callCtx, rc, orgCfg, fbModel, resolvedModel)
						defer attemptCancel()
						var err error
						fbResp, err = h.callChat(attemptCtx, rc, fbProvider, fbProviderID, kind, previous)
						return wrapAttemptTimeout(callCtx, attemptCtx, err)
					})
				})
				lastErr = fbCallErr
				if fbCallErr == nil {
					servingProvider = fbProvider
					recordServedBy(rc, fbProvider)
					rc.Response = fbResp
					rc.ResolvedModel = fbResp.Model
					rc.Flags.FallbackUsed = true
					rc.Metadata["original_model"] = originalModel
					rc.Metadata["fallback_model"] = resolvedModel
					inspectOutput(ctx, rc)
					return nil
				}
				if refusal := policyRefusal(rc, fbCallErr); refusal != nil {
					return refusal
				}
				if isGatewayToolRequestError(fbCallErr) {
					return fbCallErr
				}
				if !routing.IsCircuitOpen(fbCallErr) && !h.isProviderRateLimitErr(fbCallErr) {
					break
				}
				excluded[fbProviderID] = true
			}
		}

		finalErr := chainError(rc, skipsBefore, err, lastErr)
		h.recordProviderRateLimitRejection(rc, finalErr)
		return finalErr
	}

	err := run(ctx, rc, providerCall)
	return servingProvider, err
}

// callRunner runs the provider call of a request.
type callRunner func(ctx context.Context, rc *models.RequestContext, call pipeline.ProviderFunc) error

func (h *Handlers) runThroughPipeline(ctx context.Context, rc *models.RequestContext, call pipeline.ProviderFunc) error {
	prepareTextInspection(ctx, rc, chatOperationFor(rc))
	err := h.engine.Process(ctx, rc, call)
	h.recordAccountPoolOutcome(ctx, rc, err)
	return err
}

// runInPipeline is the callRunner of a caller that is in the pipeline already.
func runInPipeline(ctx context.Context, rc *models.RequestContext, call pipeline.ProviderFunc) error {
	return call(ctx, rc)
}

// finishNonStream writes the result of runNonStream (call-order steps 17 to
// 20): served is the instance that served, err is what the pipeline returned.
func (h *Handlers) finishNonStream(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, served providers.Provider, err error) {
	if err != nil {
		h.failChat(w, rc, h.attemptLimitError(w, rc, err)) // past the request deadline
		return
	}

	if rc.Response == nil {
		if apiErr := withheldAnswerError(rc); apiErr != nil {
			h.failChat(w, rc, apiErr)
			return
		}
		h.failChat(w, rc, models.ErrInternal("no response from provider"))
		return
	}

	h.writeChatResponse(ctx, w, rc, true, served)
}

// planHedge asks hedgePlan (call-order step 13) whether to race the routed
// target against others. hedgePlan returns none in this release, so no plan
// is dispatched.
func (h *Handlers) planHedge(rc *models.RequestContext, orgCfg *tenant.OrgConfig) {
	targets := [1]routing.RoutingTarget{{ProviderID: rc.Provider, ModelOverride: rc.Request.Model}}
	_ = h.hedgePlan(rc, orgCfg, targets[:])
}

// callChat makes one non-stream upstream attempt (call-order steps 14 and
// 15): beginAttempt, rewriteUpstreamRouting, the call, then the attempt's
// finish. prev is the previous attempt's error, nil for the first.
func (h *Handlers) callChat(ctx context.Context, rc *models.RequestContext, p providers.Provider, providerID string, kind models.AttemptKind, prev error) (*models.ChatCompletionResponse, error) {
	if rc.Flags.AdmissionDryRun != nil {
		return nil, nil
	}
	if chain := messagesChainFrom(ctx); chain != nil && !chain.takes(rc, p) {
		return nil, routing.SkipHop(prev, models.ReasonPolicy)
	}
	if err := h.passesOverLackedTool(rc, p, kind, providerID, prev); err != nil {
		return nil, err
	}
	// Mutating rc.Request in place relies on hedgePlan keeping racing off.
	h.settleMessagesThinking(rc, providerID, rc.Request)
	if err := h.uncheckedInputRefusalForProvider(ctx, rc, p, providerID); err != nil {
		return nil, err
	}
	strict := capbudget.RequestAdmission(rc) != nil
	if strict {
		// On a retry or fallback after an earlier managed attempt, clear only
		// the exact server-owned no-training pin so RecheckCapChat does not
		// mask the upstream error before startAttempt refuses the extra attempt.
		if prev != nil && rc.Billing.UpstreamUser != "" {
			openai.ClearManagedNoTrainingPin(rc.Request)
		}
		// First reject plugin/caller additions; then qualify the exact payload
		// after the trusted final rewrite, before any billable attempt exists.
		if err := capbudget.RecheckCapChat(rc); err != nil {
			return nil, err
		}
		h.rewriteUpstreamRouting(rc, p, rc.Request)
		if err := capbudget.RecheckForwardedCapChat(rc); err != nil {
			return nil, err
		}
	}
	attemptCtx, finish, refusal := h.startAttempt(ctx, rc, kind, h.attemptReason(prev), providerID, rc.Request.Model, credentialType(rc), p)
	if refusal != "" { // an attempt past the deadline is never dispatched
		return nil, routing.SkipHop(prev, refusal)
	}
	// The attempt startAttempt just recorded, the request's latest.
	attemptID := latestStreamAttempt(rc)
	if refusal := h.scheduledDispatchRefusal(ctx, rc); refusal != nil {
		return nil, routing.RejectDispatch(refusal)
	}
	if !strict {
		h.rewriteUpstreamRouting(rc, p, rc.Request)
	}
	rc.CredentialSource = credentialSourceOf(p, rc.Metadata["org_id"])
	clearDispatchedWithoutUsage(rc)
	clearCallEnd(rc)
	sent := dispatchTrace{wrote: h.beforeSend(rc)}
	started := time.Now()
	markScheduledDispatch(ctx)
	handed := rc.Request
	var resp *models.ChatCompletionResponse
	var err error
	known := h.passedOver(rc)
	clockedCtx := attemptCtx
	if known != nil {
		err = known
	} else {
		clockedCtx, _ = answer.WithProviderDoneClock(attemptCtx)
		resp, err = h.dispatchChatCompletion(sent.trace(clockedCtx), rc, p, handed)
	}
	if err != nil {
		if routing.IsGatewayToolRefusal(err) {
			recordScheduledToolRefusal(ctx, err)
		}
		err = scheduledUpstreamError(ctx, err)
	}
	// This attempt's outcome and latency, once, for routing and health: on
	// the request's context, so a client that left counts toward nothing,
	// and only for the operator's own instance (recordProviderOutcome).
	// The latency is the provider's: without the gateway's waits and its work on
	// the answer (answer.Elapsed).
	stampProvider(rc, err, providerID)
	if known == nil {
		h.recordProviderOutcome(ctx, p, answer.Elapsed(clockedCtx, started), err)
		h.goneModels.note(rc.Ended.At, h.deprecationNow(), err)
	}
	if err == nil {
		if err = heldBackInput(rc, handed); err != nil {
			resp = nil
		}
	}
	// Record the outcome before post-plugins finalize admission accounting.
	// Do not flag a provider timeout when the provider's response arrived
	// before the deadline and only gateway decode work outlived it.
	if attemptCtx.Err() == context.DeadlineExceeded && (err != nil || !answer.ProviderFinishedInTime(clockedCtx)) {
		rc.Flags.Timeout = true
	}
	// Read before finish, which releases the attempt's context.
	unanswered := resp == nil && sent.unanswered(attemptCtx, err)
	cutOnCredits := unanswered && credentialType(rc) == models.CredentialManaged && errors.Is(models.EndCause(attemptCtx), models.ErrBatchCut)
	if unanswered {
		markCallEnd(rc, callEndAfter(err, attemptCtx))
	}
	if resp == nil {
		finish(nil, nil, err)
	} else {
		finish(resp, resp.Usage, err)
	}
	switch {
	case cutOnCredits:
		rc.UpdateAttempt(attemptID, func(a *models.Attempt) { a.Unanswered = true })
		h.notCharged(rc)
	case unanswered:
		markDispatchedWithoutUsage(rc, attemptID)
		markBundleDispatchedWithoutUsage(rc)
	case resp == nil:
		h.notCharged(rc)
	}
	return resp, err
}

// passesOverLackedTool is the error by which a chain leaves p out because it does not have
// the request's custom tools; nil when p can be asked. It is no attempt: nothing is sent
// and nothing is said about p's health. The log has it as skipped.
func (h *Handlers) passesOverLackedTool(rc *models.RequestContext, p providers.Provider, kind models.AttemptKind, providerID string, prev error) error {
	lacks, ok := p.(interface {
		LackedTool(*models.ChatCompletionRequest) error
	})
	if !ok || !rc.Request.UsesCustomTools() {
		return nil
	}
	refusal := lacks.LackedTool(rc.Request)
	if refusal == nil {
		return nil
	}
	h.recordSkippedHop(rc, kind, models.ReasonPolicy, providerID, rc.Request.Model)
	return routing.PassOver(prev, refusal)
}

// dispatchTrace observes, through net/http's client trace, whether an
// upstream call was sent: WroteRequest without an error once the whole
// request was handed to its connection (before the transport's last flush),
// whether that connection was reused, and whether the upstream began to
// answer. Adapters build their requests on the call's context, so the trace
// sees every HTTP request they make for it.
//
// An adapter can send a second request after one that ran nothing
// (models.NextRequest). The marks are the last one's: those of a refused request
// can still come when the next one is under way.
type dispatchTrace struct {
	last      atomic.Pointer[dispatchMarks]
	wrote     func()      // called after each send, on the transport's goroutine; nil for none
	preparing atomic.Bool // the adapter still prepares its request (models.Preparing)
}

type dispatchMarks struct {
	written, reused, answered, attempted atomic.Bool
	wroteAt                              atomic.Pointer[time.Time] // of the latest send, once it is written
	earlier                              atomic.Bool               // a send before the latest was at the upstream
}

// closedConnFails is the time in which a send on a connection that the upstream
// had already closed fails. One that fails later was at the upstream.
const closedConnFails = time.Second

// atUpstream reports whether the latest send was taken by the upstream: it was
// written on a fresh connection, or on a reused one that did not fail at once.
func (m *dispatchMarks) atUpstream() bool {
	at := m.wroteAt.Load()
	return at != nil && (!m.reused.Load() || time.Since(*at) > closedConnFails)
}

// trace returns ctx observed by d.
func (d *dispatchTrace) trace(ctx context.Context) context.Context {
	return d.next(models.WithPreparing(models.WithNextRequest(ctx, d.next), &d.preparing))
}

func (d *dispatchTrace) next(ctx context.Context) context.Context {
	m := &dispatchMarks{}
	// The refused request ran nothing. A send that was lost before it can have run.
	if refused := d.last.Load(); refused != nil && refused.earlier.Load() {
		m.earlier.Store(true)
	}
	d.last.Store(m)
	return httptrace.WithClientTrace(ctx, &httptrace.ClientTrace{
		GetConn: func(string) { // the first send, or an adapter sends again
			m.attempted.Store(true)
			if m.atUpstream() {
				m.earlier.Store(true)
			}
			m.wroteAt.Store(nil)
		},
		GotConn: func(info httptrace.GotConnInfo) { m.reused.Store(info.Reused) },
		WroteRequest: func(info httptrace.WroteRequestInfo) {
			if info.Err == nil {
				m.written.Store(true)
				now := time.Now()
				m.wroteAt.Store(&now)
				if d.wrote != nil {
					d.wrote()
				}
			}
		},
		GotFirstResponseByte: func() { m.answered.Store(true) },
	})
}

// sent reports whether a request was written, other than one that ran nothing.
func (d *dispatchTrace) sent() bool {
	m := d.last.Load()
	return m != nil && (m.written.Load() || m.earlier.Load())
}

// unanswered reports whether a call that ended with err on ctx (its attempt's
// context, read before the attempt's finish releases it) was sent and ended
// without an answer from the upstream, so what it used is unknown: the caller
// left or a timeout cut it, or the transport failed after a send that was at the
// upstream (atUpstream; a reused idle connection the upstream had closed fails
// at once, without the upstream having taken the request). An answer that began
// counts as sent: the connection can break before WroteRequest is seen.
// An upstream status (a refusal, a 5xx, its own 408 or 504) is an answer, and
// a call never written (a wait for an upstream slot, a refused dial) was never
// dispatched.
func (d *dispatchTrace) unanswered(ctx context.Context, err error) bool {
	m := d.last.Load()
	if err == nil || m == nil || !d.sent() && !m.answered.Load() {
		return false
	}
	outcome, class, origin := routing.AttemptResult(ctx, err)
	switch {
	case outcome == models.OutcomeCancelled:
		return true
	case outcome == models.OutcomeTimeout:
		return origin == models.OriginGateway
	case class == models.ErrClassNetwork, class == models.ErrClassUnknown:
		return m.answered.Load() || m.earlier.Load() || m.atUpstream()
	}
	return false
}

// isNonChatUnanswered reports whether a failed non-chat attempt may have been
// executed by the upstream (post-dispatch timeout, client cancel, transport
// break after write, or HTTP 200 unreadable body) rather than cleanly rejected
// pre-send or with a definitive upstream error status. Must be read before
// finish() releases attemptCtx.
func (d *dispatchTrace) isNonChatUnanswered(attemptCtx context.Context, err error) bool {
	if err == nil {
		return false
	}
	var apiErr *models.APIError
	_ = errors.As(err, &apiErr)
	if isDecisionProviderRejected(apiErr) {
		return false
	}
	if d.unanswered(attemptCtx, err) {
		return true
	}
	m := d.last.Load()
	if m != nil && m.answered.Load() {
		return true
	}
	if m != nil && m.attempted.Load() {
		return false
	}
	return true
}

// markDispatchedWithoutUsage marks attemptID, an attempt that was sent and
// ended without usage, so the credits plugin charges it at its own hold
// (credits chargeAtHold) rather than voiding it or billing a visible-text
// estimate, whatever the request's later attempts do
// (Attempt.DispatchedWithoutUsage), and marks the request, whose latest
// attempt it is (usage_unreadable). On the caller's own credentials only the
// attempt is marked (Attempt.Unanswered), for the call's maximum and its run.
func markDispatchedWithoutUsage(rc *models.RequestContext, attemptID string) {
	rc.UpdateAttempt(attemptID, func(a *models.Attempt) {
		a.Unanswered = true
		if a.CredentialType == models.CredentialManaged {
			a.DispatchedWithoutUsage = true
		}
	})
	if credentialType(rc) == models.CredentialManaged {
		rc.SetMetadata(usageUnreadableMetadataKey, creditsplugin.UsageDispatchedWithoutUsage)
	}
}

// clearDispatchedWithoutUsage drops an earlier attempt's request mark when
// another attempt is sent: the request's mark speaks for its latest attempt,
// while each earlier attempt keeps its own (Attempt.DispatchedWithoutUsage).
func clearDispatchedWithoutUsage(rc *models.RequestContext) {
	if rc.Metadata[usageUnreadableMetadataKey] == creditsplugin.UsageDispatchedWithoutUsage {
		rc.DeleteMetadata(usageUnreadableMetadataKey)
	}
}

// runNonStreamWithFailover runs the request through fo, the failover
// chatFailover chose: with of, the customer key's over its org's own
// providers, whose target ids map to the org's instances (of.target) and
// whose errors move down the model fallback chain only as effective, the
// failover in force for the org, decides; without, the gateway's failover
// over its providers, which tries the chain on any error. key is the model
// fo's router knows the request by.
func (h *Handlers) runNonStreamWithFailover(ctx context.Context, rc *models.RequestContext, fo, effective *routing.Failover, orgCfg *tenant.OrgConfig, of *orgFailover, key string, run callRunner) (providers.Provider, error) {
	originalModel, routedProvider := rc.Request.Model, rc.Provider
	originalOverride := rc.Flags.UpstreamOverride
	originalGroupModel := rc.Flags.FallbackAccessGroupModel
	orgID := rc.Metadata["org_id"]
	var servingProvider providers.Provider

	// Wrap the failover loop inside engine.Process so pre-plugins run once,
	// then the failover retries only the provider call, then post-plugins run once.
	providerCall := func(ctx context.Context, rc *models.RequestContext) error {
		ctx, release := withRequestDeadline(ctx, rc) // a retry backoff ends at the request deadline
		defer release()
		h.planHedge(rc, orgCfg)
		h.allowPassingOver(rc, orgCfg, effective, h.effectiveFallbackPlan(rc, rc.FallbackRoute()))
		hops := newFailoverHops(rc, of)
		schedAttempted := false
		// One attempt on p, the instance providerID names (targetID is the
		// failover's own id for it).
		attempt := func(ctx context.Context, providerID, targetID string, p providers.Provider, model string) error {
			kind := models.AttemptPrimary
			if !isScheduledReplay(ctx) {
				var admitted bool
				kind, admitted = hops.next(h, rc, orgCfg, providerID, model, p)
				if !admitted {
					return hops.lastErr
				}
			} else if schedAttempted {
				kind = models.AttemptFailover
			} else {
				schedAttempted = true
			}

			// Reset for this attempt.
			rc.Provider = providerID
			rc.Response = nil
			rc.ResolvedModel = ""
			rc.Request.Model = model
			if isScheduledReplay(ctx) {
				if model != originalModel {
					rc.Flags.UpstreamOverride = models.UpstreamOverride{Logical: rc.Model, Upstream: model}
					rc.Flags.FallbackAccessGroupModel = ""
				} else {
					rc.Flags.UpstreamOverride = originalOverride
					rc.Flags.FallbackAccessGroupModel = originalGroupModel
				}
			}

			var started time.Time
			if of != nil {
				started = time.Now()
			}
			// The model's own timeout (model_timeouts) bounds each attempt,
			// as on the plain path: an attempt it cuts is a 504 the failover
			// and the model fallbacks move on from.
			asked := ""
			if providerID == routedProvider && model == originalModel {
				asked = rc.Model
			}
			attemptCtx, attemptCancel, _ := h.withModelAttemptTimeout(ctx, rc, orgCfg, asked, model)
			defer attemptCancel()
			resp, err := h.callChat(attemptCtx, rc, p, providerID, kind, hops.lastErr)
			err = wrapAttemptTimeout(ctx, attemptCtx, err)
			hops.lastErr = err
			if of != nil {
				of.record(ctx, targetID, started, err)
			}
			if err != nil {
				return err
			}
			servingProvider = p
			recordServedBy(rc, p)
			rc.Response = resp
			rc.ResolvedModel = resp.Model
			inspectOutput(ctx, rc)
			return nil
		}
		modelFor := func(modelOverride string) string {
			if modelOverride != "" {
				return modelOverride
			}
			return originalModel
		}
		var foResult *routing.FailoverResult
		var err error
		if of != nil {
			// A customer key over its org's own providers: target ids map to
			// the org's instances, whose breakers are the org failover's.
			foResult, err = h.executeOrgFailover(ctx, rc, fo, of, key, func(ctx context.Context, targetID string, modelOverride string) error {
				model := modelFor(modelOverride)
				p, providerID, err := of.target(h, targetID, model)
				if err != nil {
					return err
				}
				return attempt(ctx, providerID, targetID, p, model)
			})
		} else {
			// The gateway's failover (key is rc.Model): an org's override
			// instance gets a breaker of its own per (org, provider), the
			// operator's instance keeps the operator's (executeProviderFailover).
			foResult, err = h.executeProviderFailover(h.withScheduledTargetGroups(ctx, rc), rc, fo, orgCfg, func(ctx context.Context, providerID string, p providers.Provider, modelOverride string) error {
				return attempt(ctx, providerID, providerID, p, modelFor(modelOverride))
			})
		}

		if err != nil && of != nil && !shouldTryModelFallback(effective, rc, orgCfg, err) {
			h.recordProviderRateLimitRejection(rc, err)
			return err
		}
		if err != nil {
			if isGatewayToolRequestError(err) {
				return err
			}
			if trigger, decided := requestFallbackDecision(rc, orgCfg, err); decided && !trigger {
				h.recordProviderRateLimitRejection(rc, err)
				return err
			}
			// Provider failover exhausted — try the model fallback plan. It is
			// resolved on the route routing fixed (fallback_plan.go), never on
			// rc.Request.Model, which the failover has rewritten to a target's
			// model_override.
			if rejected := routing.DispatchRejection(err); rejected != nil {
				return rejected
			}
			modelChain := h.effectiveFallbackPlan(rc, rc.FallbackRoute())
			if len(modelChain) > 0 {
				if refusal := h.scheduledRequestedModelRefusal(ctx, rc); refusal != nil {
					return refusal
				}
			}

			lastErr, skipsBefore := err, rc.SkippedHopCount()
			for fbModel := range fallbackTries(rc, modelChain) {
				excluded := make(map[string]bool)
				for ctx.Err() == nil {
					// Resolve and admit the fallback model: org providers first, then
					// the global registry, in the request's billing mode.
					fbProvider, fbProviderID, resolvedModel, ok := h.admitModelFallbackExcluding(ctx, orgID, orgCfg, rc, fbModel, excluded)
					if !ok || excluded[fbProviderID] {
						break
					}
					if isScheduledReplay(ctx) {
						refusal, stop := h.scheduledCandidateRefusal(ctx, rc, fbModel, resolvedModel, fbProviderID)
						if stop {
							return refusal
						}
						if refusal != nil {
							excluded[fbProviderID] = true
							continue
						}
						rc.Flags.UpstreamOverride = models.UpstreamOverride{Logical: fbModel, Upstream: resolvedModel}
						rc.Flags.FallbackAccessGroupModel = fbModel
					}

					rc.Provider = fbProviderID
					rc.Request.Model = resolvedModel

					if inspErr := h.reAdmitChangedInspection(ctx, rc); inspErr != nil {
						return inspErr
					}
					var fbResp *models.ChatCompletionResponse
					callCtx, _ := answer.NewProviderDoneClock(ctx)
					fbCallErr := h.callProvider(callCtx, h.healthMonitor.CircuitBreakerRegistry(), rc, fbProvider, func() error {
						attemptCtx, attemptCancel, _ := h.withModelAttemptTimeout(callCtx, rc, orgCfg, fbModel, resolvedModel)
						defer attemptCancel()
						var err error
						fbResp, err = h.callChat(attemptCtx, rc, fbProvider, fbProviderID, fallbackKind(rc), lastErr)
						return wrapAttemptTimeout(callCtx, attemptCtx, err)
					})
					lastErr = fbCallErr
					if fbCallErr == nil {
						servingProvider = fbProvider
						recordServedBy(rc, fbProvider)
						rc.Response = fbResp
						rc.ResolvedModel = fbResp.Model
						rc.Flags.FallbackUsed = true
						rc.Metadata["original_model"] = originalModel
						rc.Metadata["fallback_model"] = resolvedModel
						inspectOutput(ctx, rc)
						return nil
					}
					if refusal := policyRefusal(rc, fbCallErr); refusal != nil {
						return refusal
					}
					if isGatewayToolRequestError(fbCallErr) {
						return fbCallErr
					}
					if !routing.IsCircuitOpen(fbCallErr) && !h.isProviderRateLimitErr(fbCallErr) {
						break
					}
					excluded[fbProviderID] = true
				}
			}

			finalErr := chainError(rc, skipsBefore, err, lastErr)
			h.recordProviderRateLimitRejection(rc, finalErr)
			return finalErr
		}

		// Record failover metadata.
		if foResult.FallbackUsed {
			rc.Flags.FallbackUsed = true
			rc.Metadata["failover_original_provider"] = of.recorded(foResult.OriginalProvider)
		}
		rc.Metadata["failover_attempts"] = fmt.Sprintf("%d", foResult.Attempts)
		if foResult.StrategyName != "" {
			rc.Metadata["routing_strategy"] = foResult.StrategyName
		}
		if of != nil {
			of.stampStrategy(rc)
		}
		return nil
	}

	err := run(ctx, rc, providerCall)
	return servingProvider, err
}

// failoverHops tells the attempts of one provider-failover run apart: a call
// to the provider tried last is a retry, a call to another is a failover hop,
// which must be admitted first (call-order step 14).
type failoverHops struct {
	prevProvider string
	lastErr      error // the previous attempt's error
	// routed is the provider the route judged, when an org failover runs
	// the request (orgFailover.routedProvider): a first attempt its strategy
	// sends elsewhere is admitted as a hop is.
	routed string
	// judged is the target routing judged, when newFailoverHops built the
	// run (OME-1057): the provider, the model sent and the routed model
	// (rc.RoutedModel, rc.RoutedSent) admission held the request to. A
	// failover's strategy selects its own first target, on rc.Model's
	// targets, so a first attempt on any other provider, or as any other
	// model, is admitted as a hop is, by the full routed check; every
	// attempt is booked under the model it is judged as.
	judged *judgedTarget
}

// judgedTarget is the target routing judged for a failover run.
type judgedTarget struct {
	provider, model, routed, routedSent string
}

// newFailoverHops is the hop tracker of a failover run, gateway or org, that
// starts from the target routing judged for rc (OME-1057).
func newFailoverHops(rc *models.RequestContext, of *orgFailover) failoverHops {
	j := &judgedTarget{provider: rc.Provider, routed: rc.RoutedModel, routedSent: rc.RoutedSent}
	if rc.Request != nil {
		j.model = rc.Request.Model
	}
	return failoverHops{routed: of.routedProvider(rc), judged: j}
}

// isJudged reports whether model on providerID is the target routing judged.
func (f *failoverHops) isJudged(providerID, model string) bool {
	return f.judged != nil && f.judged.provider != "" && providerID == f.judged.provider && model == f.judged.model
}

// book records on rc the model the attempt about to send model on
// providerID is judged and booked under: the judged target's routed model,
// or, for another model (a target's model_override), that model.
func (f *failoverHops) book(rc *models.RequestContext, providerID, model string) {
	if f.judged == nil {
		return
	}
	if model == f.judged.model {
		rc.RoutedModel, rc.RoutedSent = f.judged.routed, f.judged.routedSent
		return
	}
	noteHopModel(rc, hopRouted(rc, providerID, model, ""), model)
}

// hopNames are the names a failover attempt sending model is judged on: none
// new for the model routing judged or the requested model under its other
// provider-prefixed/bare spelling (its provider is still judged), else model,
// a target's model_override.
func (f *failoverHops) hopNames(rc *models.RequestContext, providerID, model string) []string {
	if f.judged != nil && model == f.judged.model {
		return nil
	}
	if routed := hopRouted(rc, providerID, model, ""); routed != "" {
		return []string{routed}
	}
	return nil
}

// next returns the kind of the attempt about to be made on model at
// providerID, and whether it may be made. A refused hop is not dispatched: it
// is recorded as a skipped attempt (as a skipped hop, apart from the
// attempts, when it would change the request's billing mode), and lastErr
// becomes the hop-skipped sentinel wrapping the previous attempt's error,
// which the caller returns to Failover.Execute. Execute neither retries the
// hop nor records a breaker result for it, and keeps the previous error as
// the run's. selected carries the already-resolved instance into admission;
// provider IDs alone cannot distinguish global and org wire formats.
func (f *failoverHops) next(h *Handlers, rc *models.RequestContext, orgCfg *tenant.OrgConfig, providerID, model string, selected ...providers.Provider) (models.AttemptKind, bool) {
	kind := models.AttemptPrimary
	switch {
	case f.prevProvider == "":
		first := f.routed != "" && providerID != f.routed
		if f.judged != nil {
			first = !f.isJudged(providerID, model)
		}
		if first && !f.admit(h, rc, orgCfg, kind, providerID, model, selected...) {
			return kind, false
		}
	case providerID == f.prevProvider:
		kind = models.AttemptRetry
	default:
		kind = models.AttemptFailover
		if !f.admit(h, rc, orgCfg, kind, providerID, model, selected...) {
			return kind, false
		}
	}
	f.prevProvider = providerID
	f.book(rc, providerID, model)
	return kind, true
}

// admit admits a hop of kind to model on providerID, or records why not and
// makes lastErr the hop-skipped sentinel. A hop that would change the
// request's billing mode goes to the skipped-hop record (mixed_billing.go);
// any other admission refusal is recorded as a skipped attempt.
func (f *failoverHops) admit(h *Handlers, rc *models.RequestContext, orgCfg *tenant.OrgConfig, kind models.AttemptKind, providerID, model string, selected ...providers.Provider) bool {
	if reason := h.mixedBillingRefusal(rc, credentialType(rc)); reason != "" {
		h.recordCrossModeSkip(rc, kind, reason, providerID, model)
		f.lastErr = routing.SkipHop(f.lastErr, reason)
		return false
	}
	// The full routed check on the hop's model and provider (OME-1057),
	// before its eligibility verdict and hold.
	if err := h.hopPolicyRefusal(rc, providerID, f.hopNames(rc, providerID, model)...); err != nil {
		h.recordSkippedHop(rc, kind, models.ReasonPolicy, providerID, model)
		f.lastErr = routing.SkipHop(f.lastErr, models.ReasonPolicy)
		return false
	}
	if reason := h.admitProviderHop(rc, orgCfg, providerID, model, selected...); reason != "" {
		h.recordSkippedHop(rc, kind, reason, providerID, model)
		f.lastErr = routing.SkipHop(f.lastErr, reason)
		return false
	}
	return true
}
