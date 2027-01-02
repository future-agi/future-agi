package routing

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// DefaultFailoverStatusCodes are HTTP status codes that trigger failover. The
// 401 to 404 are a provider that refuses the key, credit, access or model
// (MatchesFailoverStatus): another provider or model can still answer. A 403 for
// content moderation is about the input, so this list does not cover it
// (isModerationRefusal): that takes a list that somebody wrote.
var DefaultFailoverStatusCodes = []int{401, 402, 403, 404, 429, 500, 502, 503, 504}

// Failover handles automatic provider failover on errors.
type Failover struct {
	cfg               config.FailoverConfig
	router            *Router
	retryer           *Retryer
	cbReg             *CircuitBreakerRegistry
	useCircuitBreaker func(string) bool
	// orgBreakers holds BYOK breakers keyed by (org, provider). breakerScope is
	// the org a request-scoped copy records into; empty means no org breaker.
	orgBreakers       *ScopedCircuitBreakerRegistry
	breakerScope      string
	independentHealth func(string) bool
	admit             func(context.Context, string, string) (*ProbeLease, error)
}

type targetExclusion struct{ exhausted error }

func (e *targetExclusion) Error() string { return e.exhausted.Error() }

// ExcludeTarget marks an admission decision and the error to report if no
// eligible target remains. Errors returned by provider calls are not admissions.
func ExcludeTarget(exhausted error) error { return &targetExclusion{exhausted: exhausted} }

func exclusionOf(err error) *targetExclusion {
	var policy *targetExclusion
	if errors.As(err, &policy) {
		return policy
	}
	return nil
}

func isRateLimitExclusion(err error) bool {
	var apiErr *models.APIError
	return errors.As(err, &apiErr) && apiErr != nil && apiErr.Status == http.StatusTooManyRequests
}

// FailoverCallFunc is called for each failover attempt.
// providerID is the provider to use, modelOverride overrides the model name.
type FailoverCallFunc func(ctx context.Context, providerID string, modelOverride string) error

// FailoverResult contains the outcome of a failover execution.
type FailoverResult struct {
	ProviderID       string
	ModelOverride    string
	Attempts         int // attempts that spent max_attempts (each call its circuits admitted); a target its open circuit refused is not one
	AdmittedAttempts int // the same count as Attempts
	OriginalProvider string
	FallbackUsed     bool
	StrategyName     string
	// AttemptRecords is every attempt of the run, in order: each call (the
	// primary, each retry, each failover target), each target its open
	// circuit excluded, and each hop the caller refused. Index counts from 1;
	// the request-level fields (AttemptID, CredentialType, tokens, costs) are
	// the request path's to fill.
	AttemptRecords []models.Attempt
}

// ErrCircuitOpen is the error of an attempt its target's open circuit
// excluded without a call.
var ErrCircuitOpen = errors.New("routing: circuit open")

type preferredProviderKey struct{}

// WithPreferredProvider attaches a sticky preferred provider ID (e.g. from a
// prompt_cache_key affinity pin) to ctx. Failover tries that provider first
// while healthy and its circuit is closed, and falls over normally if it fails.
func WithPreferredProvider(ctx context.Context, providerID string) context.Context {
	if providerID == "" {
		return ctx
	}
	return context.WithValue(ctx, preferredProviderKey{}, providerID)
}

// PreferredProviderFromContext returns any sticky preferred provider ID on ctx.
func PreferredProviderFromContext(ctx context.Context) string {
	if ctx == nil {
		return ""
	}
	id, _ := ctx.Value(preferredProviderKey{}).(string)
	return id
}

// ErrHopSkipped marks a fallback hop the gateway refused before dispatching
// it (the hop's eligibility or its hold). A refused hop is not a provider
// failure: Execute and the retryer recognise it with errors.Is, record no
// breaker result for its target, do not retry it, and keep the previous
// attempt's error as the run's error.
var ErrHopSkipped = errors.New("routing: fallback hop skipped")

// hopSkipped is a refused hop: why and the
// previous attempt's error, which it unwraps to.
type hopSkipped struct {
	reason string
	prev   error
	free   bool // PassOver: it takes none of the run's attempts
}

func (e *hopSkipped) Error() string {
	if e.prev == nil {
		return ErrHopSkipped.Error() + " (" + e.reason + ")"
	}
	return ErrHopSkipped.Error() + " (" + e.reason + ") after: " + e.prev.Error()
}

func (e *hopSkipped) Is(target error) bool { return target == ErrHopSkipped }
func (e *hopSkipped) Unwrap() error        { return e.prev }

// SkipHop is the error of a fallback hop refused for reason
// (models.ReasonPolicy, for one) after
// prev, the previous attempt's error. A skip after a skip keeps the original
// provider error.
func SkipHop(prev error, reason string) error {
	if _, before, ok := SkippedHop(prev); ok {
		prev = before
	}
	return &hopSkipped{reason: reason, prev: prev}
}

// PassOver is the error of a target that is not asked after prev because it lacks a tool
// of the request (refusal, LacksTool). It says nothing about the request and takes none of
// the attempts. When it is the first target, the refusal stands until another one answers.
func PassOver(prev, refusal error) error {
	if prev == nil {
		return refusal
	}
	skipped := SkipHop(prev, models.ReasonPolicy).(*hopSkipped)
	skipped.free = true
	return skipped
}

func isFree(err error) bool {
	var s *hopSkipped
	return errors.As(err, &s) && s.free || !IsHopSkipped(err) && LacksTool(err)
}

// SkippedHop reports whether err is a refused hop and, if so, why and the
// provider error before it.
func SkippedHop(err error) (reason string, prev error, ok bool) {
	var s *hopSkipped
	if errors.As(err, &s) {
		return s.reason, s.prev, true
	}
	return "", nil, false
}

// IsHopSkipped reports whether err is a refused hop.
func IsHopSkipped(err error) bool { return errors.Is(err, ErrHopSkipped) }

// BudgetHopError resolves a skipped-hop error to rc.BudgetHopRefusal when a
// failover run dispatched no target because no target had budget room.
func BudgetHopError(rc *models.RequestContext, err error) error {
	if rc == nil || rc.BudgetHopRefusal == nil {
		return err
	}
	reason, prev, skipped := SkippedHop(err)
	if !skipped || prev != nil {
		return err
	}
	switch reason {
	case models.ReasonSkippedBudget, models.ReasonSkippedInsufficientCredits, models.ReasonPolicy:
		return rc.BudgetHopRefusal
	}
	return err
}

// NewFailover creates a failover handler with optional retry and circuit breaker.
// With no cfg.OnStatusCodes, the default list applies (DefaultFailoverStatusCodes).
func NewFailover(cfg config.FailoverConfig, router *Router, retryer *Retryer, cbReg *CircuitBreakerRegistry) *Failover {
	if cfg.MaxAttempts <= 0 {
		cfg.MaxAttempts = 3
	}

	f := &Failover{
		cfg:     cfg,
		router:  router,
		retryer: retryer,
		cbReg:   cbReg,
	}
	if cbReg.IsEnabled() {
		f.orgBreakers = cbReg.orgBreakers
	}
	return f
}

// WithCircuitBreakerFilter scopes admission and outcome recording per attempt.
// The request-local filter must identify the actual instance used by the call.
func (f *Failover) WithCircuitBreakerFilter(filter func(string) bool) *Failover {
	scoped := *f
	scoped.useCircuitBreaker = filter
	return &scoped
}

// WithOrgCircuitBreakers is WithCircuitBreakerFilter for an org's request:
// attempts the filter rejects (the org's own key) use a breaker for
// (orgID, provider), with the shared thresholds, so one org's failures never
// open the operator breaker or another org's. An empty orgID means none.
func (f *Failover) WithOrgCircuitBreakers(orgID string, filter func(string) bool) *Failover {
	scoped := f.WithCircuitBreakerFilter(filter)
	scoped.breakerScope = orgID
	return scoped
}

// WithIndependentHealth scopes the shared router prefilter for this traversal.
func (f *Failover) WithIndependentHealth(independent func(string) bool) *Failover {
	scoped := *f
	scoped.independentHealth = independent
	return &scoped
}

// WithAdmission resolves the selected candidate and acquires its lease once,
// before the retry group. Only an explicit local refusal skips the attempt.
func (f *Failover) WithAdmission(admit func(context.Context, string) (*ProbeLease, error)) *Failover {
	if admit == nil {
		return f.WithTargetAdmission(nil)
	}
	return f.WithTargetAdmission(func(ctx context.Context, id, _ string) (*ProbeLease, error) {
		return admit(ctx, id)
	})
}

// WithTargetAdmission is WithAdmission with the selected target's model
// override, so admission can distinguish targets that serve a model override
// from targets that inherit the request's current model.
func (f *Failover) WithTargetAdmission(admit func(context.Context, string, string) (*ProbeLease, error)) *Failover {
	scoped := *f
	scoped.admit = admit
	return &scoped
}

// circuitBreakerFor returns the breaker that admits an attempt on providerID
// by its scope, or nil when the attempt has none: the operator's breaker for
// the provider, or the org's for its own key.
func (f *Failover) circuitBreakerFor(providerID string) *CircuitBreaker {
	if !f.cbReg.IsEnabled() {
		return nil
	}
	if f.useCircuitBreaker == nil || f.useCircuitBreaker(providerID) {
		// The provider's own breaker: BreakerKey with no model is the provider.
		return f.cbReg.Get(BreakerKey(providerID, "", ""))
	}
	if f.breakerScope == "" || f.orgBreakers == nil {
		return nil
	}
	return f.orgBreakers.Get(f.breakerScope, providerID)
}

// attemptBreakers returns the breakers of one attempt on providerID for
// model, asking the request's filter once. scope admits the attempt as
// circuitBreakerFor says. perModel is the model's own circuit on the
// operator's instance (BreakerKey with no endpoint), which admits the attempt
// too and takes its result, so one failing model does not refuse the
// provider's others; an attempt on an org's own key has none, and its result
// goes to scope.
func (f *Failover) attemptBreakers(providerID, model string) (scope, perModel *CircuitBreaker) {
	if !f.cbReg.IsEnabled() {
		return nil, nil
	}
	if f.useCircuitBreaker == nil || f.useCircuitBreaker(providerID) {
		return f.cbReg.Get(BreakerKey(providerID, "", "")), f.cbReg.Get(BreakerKey(providerID, model, ""))
	}
	if f.breakerScope == "" || f.orgBreakers == nil {
		return nil, nil
	}
	return f.orgBreakers.Get(f.breakerScope, providerID), nil
}

// Settings returns f's failover config and retryer, so a router of an org's
// own can keep the global failover behaviour while selecting differently.
func (f *Failover) Settings() (config.FailoverConfig, *Retryer) {
	return f.cfg, f.retryer
}

// Breakers returns f's circuit breaker registry, nil when it has none.
func (f *Failover) Breakers() *CircuitBreakerRegistry {
	if f == nil {
		return nil
	}
	return f.cbReg
}

// IsEnabled returns true if failover is enabled and a router is available.
func (f *Failover) IsEnabled() bool {
	return f != nil && f.cfg.Enabled && f.router != nil
}

// ShouldFailover returns true if the error should trigger a failover
// attempt: the failover list names its status (MatchesFailoverStatus), it is a
// provider timeout and on_timeout is set, or the provider has no such tool (LacksTool).
func (f *Failover) ShouldFailover(err error) bool {
	if LacksTool(err) {
		return true
	}
	if err == nil || DispatchRejection(err) != nil || IsGatewayToolRefusal(err) {
		return false
	}

	codes := f.cfg.OnStatusCodes
	if len(codes) == 0 && !isModerationRefusal(err) {
		codes = DefaultFailoverStatusCodes
	}
	if MatchesFailoverStatus(codes, err) {
		return true
	}
	return f.cfg.OnTimeout && isProviderTimeout(err)
}

// Execute runs the failover loop, trying providers until one succeeds or all
// fail. On failure it returns no result, only the run's error: the request
// path records each attempt itself as it ends.
func (f *Failover) Execute(ctx context.Context, model string, call FailoverCallFunc) (*FailoverResult, error) {
	res, _, err := f.executeObserved(ctx, model, call, nil, false)
	return res, err
}

// ExecuteStream transfers the successful attempt's lease to the stream consumer.
func (f *Failover) ExecuteStream(ctx context.Context, model string, call FailoverCallFunc) (*FailoverResult, *ProbeLease, error) {
	return f.executeObserved(ctx, model, call, nil, true)
}

func (f *Failover) ExecuteObserved(ctx context.Context, model string, call FailoverCallFunc, onExclude func(models.Attempt)) (*FailoverResult, error) {
	res, _, err := f.executeObserved(ctx, model, call, onExclude, false)
	return res, err
}

func (f *Failover) executeObserved(ctx context.Context, model string, call FailoverCallFunc, onExclude func(models.Attempt), transfer bool) (*FailoverResult, *ProbeLease, error) {
	excluded := make(map[string]bool)
	res := &FailoverResult{}
	var lastErr error       // the run's error: the latest provider failure
	var prevErr error       // what triggered the next attempt, for its reason
	var lastExclusion error // exhaustion error from ExcludeTarget if no candidate runs

	preferred := PreferredProviderFromContext(ctx)
	attempt, tried := 0, 0
	for attempt < f.cfg.MaxAttempts {
		if err := ctx.Err(); err != nil {
			if lastErr != nil {
				return nil, nil, lastErr
			}
			return nil, nil, err
		}
		var result *RoutingResult
		var err error
		if preferred != "" && !excluded[preferred] {
			result, err = f.router.SelectPreferred(model, preferred, excluded)
		} else if f.independentHealth != nil {
			result, err = f.router.SelectForScope(model, excluded, false, f.independentHealth)
		} else if len(excluded) == 0 {
			result, err = f.router.Select(model)
		} else {
			result, err = f.router.SelectExcluding(model, excluded)
		}
		if err != nil {
			if lastErr != nil {
				return nil, nil, lastErr
			}
			if lastExclusion != nil {
				return nil, nil, lastExclusion
			}
			var refusal *models.APIError
			if errors.As(err, &refusal) {
				return nil, nil, err
			}
			if errors.Is(prevErr, ErrCircuitOpen) {
				return nil, nil, models.ErrServiceUnavailable(fmt.Sprintf("every provider tried for model %q has an open circuit and is unavailable", model))
			}
			if len(excluded) > 0 || f.router.TargetCount(model) > 0 {
				return nil, nil, models.ErrServiceUnavailable(fmt.Sprintf("all providers for model %q are unavailable", model))
			}
			return nil, nil, err
		}

		target := result.Target
		targetModel := target.ModelFor(model)
		if res.OriginalProvider == "" {
			res.OriginalProvider = target.ProviderID
		}
		kind := models.AttemptPrimary
		if tried > 0 {
			kind = models.AttemptFailover
		}
		tried++

		var cbLease, recLease, extraModelLease *ProbeLease
		if f.admit != nil {
			lease, admitErr := f.admit(ctx, target.ProviderID, target.ModelOverride)
			if admitErr != nil {
				if ex := exclusionOf(admitErr); ex != nil {
					if ex.exhausted != nil {
						if lastExclusion == nil || isRateLimitExclusion(ex.exhausted) || !isRateLimitExclusion(lastExclusion) {
							lastExclusion = ex.exhausted
						}
					}
					a := res.record(ctx, kind, AttemptReason(prevErr), target.ProviderID, targetModel, time.Now(), ErrCircuitOpen)
					if onExclude != nil {
						onExclude(a)
					}
					prevErr = ErrCircuitOpen
					excluded[target.ProviderID] = true
					continue
				}
				if IsCircuitOpen(admitErr) {
					a := res.record(ctx, kind, AttemptReason(prevErr), target.ProviderID, targetModel, time.Now(), ErrCircuitOpen)
					if onExclude != nil {
						onExclude(a)
					}
					prevErr = ErrCircuitOpen
					excluded[target.ProviderID] = true
					continue
				}
				return nil, nil, admitErr
			}
			recLease = lease
			if f.cbReg.IsEnabled() && (f.useCircuitBreaker == nil || f.useCircuitBreaker(target.ProviderID)) {
				if modelCB := f.cbReg.Get(BreakerKey(target.ProviderID, targetModel, "")); modelCB != nil {
					var ok bool
					extraModelLease, ok = modelCB.Acquire()
					if !ok {
						recLease.Abandon()
						a := res.record(ctx, kind, AttemptReason(prevErr), target.ProviderID, targetModel, time.Now(), ErrCircuitOpen)
						if onExclude != nil {
							onExclude(a)
						}
						prevErr = ErrCircuitOpen
						excluded[target.ProviderID] = true
						continue
					}
				}
			}
		} else {
			cb, modelCB := f.attemptBreakers(target.ProviderID, targetModel)
			var ok bool
			cbLease, ok = cb.Acquire()
			if !ok {
				a := res.record(ctx, kind, AttemptReason(prevErr), target.ProviderID, targetModel, time.Now(), ErrCircuitOpen)
				if onExclude != nil {
					onExclude(a)
				}
				prevErr = ErrCircuitOpen
				excluded[target.ProviderID] = true
				continue
			}
			var modelLease *ProbeLease
			modelLease, ok = modelCB.Acquire()
			if !ok {
				cbLease.Abandon()
				a := res.record(ctx, kind, AttemptReason(prevErr), target.ProviderID, targetModel, time.Now(), ErrCircuitOpen)
				if onExclude != nil {
					onExclude(a)
				}
				prevErr = ErrCircuitOpen
				excluded[target.ProviderID] = true
				continue
			}
			recLease = modelLease
			if recLease == nil {
				recLease = cbLease
				cbLease = nil
			}
		}

		attempt++
		targetCtx := ctx
		if after := moveOn(ctx); after != nil && attempt < f.cfg.MaxAttempts && f.hasAnother(model, target.ProviderID, excluded) {
			targetCtx = WithMoveOn(ctx, func(err error) bool { return f.ShouldFailover(err) || after(err) })
		}
		callErr := f.callTarget(targetCtx, res, kind, prevErr, target, targetModel, call)
		excluded[target.ProviderID] = true

		if isFree(callErr) {
			attempt--
		}
		if _, before, skipped := SkippedHop(callErr); skipped {
			recLease.Abandon()
			extraModelLease.Abandon()
			cbLease.Abandon()
			if lastErr == nil {
				lastErr = before
				if lastErr == nil {
					lastErr = callErr
				}
			}
			if ctx.Err() != nil {
				return nil, nil, lastErr
			}
			continue
		}

		if callErr == nil {
			cbLease.Abandon()
			res.ProviderID = target.ProviderID
			res.ModelOverride = target.ModelOverride
			res.Attempts = attempt
			res.AdmittedAttempts = attempt
			res.FallbackUsed = tried > 1
			res.StrategyName = result.StrategyName
			if transfer {
				return res, JoinProbeLeases(recLease, extraModelLease), nil
			}
			recLease.Complete(ctx, nil)
			extraModelLease.Complete(ctx, nil)
			return res, nil, nil
		}

		recLease.Complete(ctx, callErr)
		extraModelLease.Complete(ctx, callErr)
		cbLease.Abandon()

		lastErr, prevErr = callErr, callErr

		if !f.ShouldFailover(callErr) {
			return nil, nil, callErr
		}

		if ctx.Err() != nil {
			return nil, nil, lastErr
		}
	}

	if lastErr == nil {
		if lastExclusion != nil {
			return nil, nil, lastExclusion
		}
		if errors.Is(prevErr, ErrCircuitOpen) {
			return nil, nil, models.ErrServiceUnavailable(fmt.Sprintf("every provider tried for model %q has an open circuit", model))
		}
	}
	return nil, nil, lastErr
}

// hasAnother reports whether the router could pick a target for model after
// providerID: one that is healthy and not excluded.
func (f *Failover) hasAnother(model, providerID string, excluded map[string]bool) bool {
	for _, id := range f.router.PickableTargets(model, false, f.independentHealth) {
		if id != providerID && !excluded[id] {
			return true
		}
	}
	return false
}

// callTarget calls one target, through the retryer when it is enabled, and
// records each try: the first as kind, every later one as a retry. prevErr
// is the error before the first try. It returns the last try's error.
func (f *Failover) callTarget(ctx context.Context, res *FailoverResult, kind models.AttemptKind, prevErr error, target RoutingTarget, targetModel string, call FailoverCallFunc) error {
	// Create per-attempt timeout if configured so later attempts get full time.
	attemptCtx := ctx
	if f.cfg.PerAttemptTimeout > 0 {
		var cancel context.CancelFunc
		attemptCtx, cancel = context.WithTimeout(ctx, f.cfg.PerAttemptTimeout)
		defer cancel()
	}

	var started time.Time
	tries := 0
	try := func() error {
		started = time.Now()
		tryCtx := f.retryer.TryContext(attemptCtx, tries)
		tries++
		return call(tryCtx, target.ProviderID, target.ModelOverride)
	}
	onTry := func(n int, err error) {
		k := kind
		if n > 0 {
			k = models.AttemptRetry
		}
		res.record(attemptCtx, k, AttemptReason(prevErr), target.ProviderID, targetModel, started, err)
		prevErr = err
	}

	// Call the provider (with retry if configured).
	_, err := f.retryer.ExecuteObserved(attemptCtx, try, onTry)
	return err
}

// record builds the attempt that started at started and ended with err,
// appends it while the run is under models.MaxAttempts, and returns it.
func (r *FailoverResult) record(ctx context.Context, kind models.AttemptKind, reason, providerID, model string, started time.Time, err error) models.Attempt {
	outcome, class, origin := AttemptResult(ctx, err)
	if skipReason, _, ok := SkippedHop(err); ok {
		reason = skipReason
	}
	a := models.Attempt{
		Index:        len(r.AttemptRecords) + 1,
		Kind:         kind,
		Reason:       reason,
		Provider:     providerID,
		Model:        model,
		StatusCode:   AttemptStatus(err),
		Outcome:      outcome,
		ErrorClass:   class,
		ErrorOrigin:  origin,
		ErrorMessage: AttemptErrorMessage(err),
		StartedAt:    started,
	}
	if outcome != models.OutcomeSkipped && outcome != models.OutcomeCircuitOpen {
		a.LatencyMs = time.Since(started).Milliseconds()
	}
	if len(r.AttemptRecords) < models.MaxAttempts {
		r.AttemptRecords = append(r.AttemptRecords, a)
	}
	return a
}
