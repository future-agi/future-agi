package capability

import (
	"context"
	"log/slog"
	"net/http"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Options configure a Core. Zero values take the defaults NewCore states.
type Options struct {
	Registry    *Registry   // required
	Cards       CardSource  // nil: EmptyCards
	Credentials Credentials // nil: no BYOK and no managed credential
	// Ledger is the managed-credit store (OrgLedger.Ledger()); nil fails
	// every managed call closed with 503 managed_billing_unavailable.
	Ledger billing.Ledger
	// SpendGuard admits each managed attempt before its hold; nil admits all.
	SpendGuard SpendGuard
	// MarkupBps is managed.tool_markup_percent in basis points
	// (ManagedConfig.ToolMarkupBps).
	MarkupBps int
	// ProcessingFeeBps is managed.processing_fee_bps, for landed cost.
	ProcessingFeeBps int
	// HoldTTL is how long a managed hold lives (managed.hold_ttl).
	HoldTTL time.Duration
	// AccountMissingRetryAfter is the 503 account_state_missing's
	// Retry-After.
	AccountMissingRetryAfter time.Duration
	// GrantOnlyCredits is managed.grant_only_credits: credit purchase is
	// not installed, so a 402 says an operator grants credit.
	GrantOnlyCredits bool
	// ReserveDefaultUSD is held for a managed call whose SKU has no list
	// price (tools.reserve_default_usd).
	ReserveDefaultUSD float64
	// CacheTTL is tools.cache_ttl_seconds; 0 caches nothing.
	CacheTTL time.Duration
	// MaxCallUSD is the most a managed call may be held at when its SKU
	// carries no max_usd_per_call of its own; a call whose worst case is
	// beyond it is refused at admission. 0 reads as DefaultMaxCallUSD.
	MaxCallUSD float64
	// Timeouts is capabilities.<cap>.timeout_ms (CapabilitiesConfig.Timeout);
	// nil: config.DefaultCapabilityTimeout.
	Timeouts func(capability string) time.Duration
	// SettlementEmitOff is managed.tool_settlement_emit false: a managed
	// call is refused (503 managed_capability_unavailable) rather than
	// served with no settlement record. The zero value emits.
	SettlementEmitOff bool
	// AllowPrivateVendorHosts lets a managed vendor be plain http and on a
	// private or loopback address. It is for the echo test vendors only: the
	// zero value (production) is https, public addresses only.
	AllowPrivateVendorHosts bool
	// PrivateVendorHosts is the same allowance for the named vendors only,
	// keyed "<capability>/<vendor>": the echo test vendors, never a real
	// vendor, so configuring echo does not open the private-address guard for
	// every other vendor.
	PrivateVendorHosts map[string]bool
	// Budget is the late-bound per-run limit; nil: NoBudget.
	Budget Budget
	// SettlementStore optionally backs failed managed capability settlements so
	// they survive transient ledger outages and gateway restarts.
	SettlementStore billing.PendingSettlementStore
	// Now is the clock; nil: time.Now.
	Now func() time.Time
}

// Core is the capability core.
type Core struct {
	opts               Options
	reg                *Registry
	cards              CardSource
	creds              Credentials
	health             *healthBook
	cache              *resultCache
	accrued            *accrual
	pendingSettlements *billing.SettlementRetryQueue
	egress             *http.Transport // the pinned, public-only transport behind every vendor client
	// egressPrivate is the transport behind the vendors in PrivateVendorHosts only.
	egressPrivate *http.Transport
}

// NewCore returns a core over opts.
func NewCore(opts Options) *Core {
	if opts.Registry == nil {
		opts.Registry = NewRegistry()
	}
	if opts.Cards == nil {
		opts.Cards = EmptyCards{}
	}
	if opts.Credentials == nil {
		opts.Credentials = ConfigCredentials{}
	}
	if opts.Budget == nil {
		opts.Budget = NoBudget{}
	}
	if opts.Now == nil {
		opts.Now = time.Now
	}
	if opts.HoldTTL <= 0 {
		opts.HoldTTL = 15 * time.Minute
	}
	var retryQueue *billing.SettlementRetryQueue
	if opts.Ledger != nil {
		retryQueue = billing.NewSettlementRetryQueue(opts.Ledger, billing.SettlementRetryOptions{
			Component: "capability",
			Store:     opts.SettlementStore,
			Now:       opts.Now,
		})
	}
	return &Core{opts: opts, reg: opts.Registry, cards: opts.Cards, creds: opts.Credentials,
		health: newHealthBook(opts.Now), cache: newResultCache(opts.CacheTTL, opts.Now), accrued: newAccrual(opts.Now),
		pendingSettlements: retryQueue,
		egress:             newEgressTransport(opts.AllowPrivateVendorHosts), egressPrivate: newEgressTransport(true)}
}

// StartSettlementReplay loads any persisted failed capability settlements and
// starts background replay until ctx is cancelled or StopSettlementReplay runs.
func (c *Core) StartSettlementReplay(ctx context.Context) {
	if c != nil && c.pendingSettlements != nil {
		c.pendingSettlements.Start(ctx)
	}
}

// StopSettlementReplay stops the background capability settlement replay loop.
func (c *Core) StopSettlementReplay() {
	if c != nil && c.pendingSettlements != nil {
		c.pendingSettlements.Stop()
	}
}

// PendingSettlementCount reports how many failed capability settlements are
// queued awaiting replay.
func (c *Core) PendingSettlementCount() int {
	if c != nil && c.pendingSettlements != nil {
		return c.pendingSettlements.PendingCount()
	}
	return 0
}

// ReplayPendingSettlements immediately attempts to replay every queued failed
// capability settlement and returns the number still pending.
func (c *Core) ReplayPendingSettlements(ctx context.Context) int {
	if c != nil && c.pendingSettlements != nil {
		return c.pendingSettlements.Flush(ctx)
	}
	return 0
}

// DrainSettlements flushes queued capability settlements during graceful
// shutdown, returning the count before and after the drain attempt.
func (c *Core) DrainSettlements(ctx context.Context) (before, remaining int) {
	if c == nil || c.pendingSettlements == nil {
		return 0, 0
	}
	before = c.pendingSettlements.PendingCount()
	if before == 0 {
		return 0, 0
	}
	return before, c.pendingSettlements.Flush(ctx)
}

// Registry is the core's adapter registry.
func (c *Core) Registry() *Registry { return c.reg }

// Serves reports whether capability is registered here.
func (c *Core) Serves(capability string) bool {
	_, ok := c.reg.Spec(capability)
	return ok
}

// EndpointType is the request endpoint type a capability is logged under.
func (c *Core) EndpointType(capability string) string {
	spec, _ := c.reg.Spec(capability)
	return spec.EndpointType
}

// Timeout bounds one call of capability.
func (c *Core) Timeout(capability string) time.Duration {
	if c.opts.Timeouts != nil {
		if d := c.opts.Timeouts(capability); d > 0 {
			return d
		}
	}
	return config.DefaultCapabilityTimeout
}

var installed atomic.Pointer[Core]

// Install makes core the one Do and WorstCaseMicros use; nil uninstalls.
// The wiring installs it once at startup.
func Install(core *Core) { installed.Store(core) }

// Installed is the installed core, or nil.
func Installed() *Core { return installed.Load() }

// Do runs a capability call on the installed core: the only path a vendor
// adapter is called through, from REST handlers and MCP built-ins alike.
func Do(ctx context.Context, rc *models.RequestContext, capability string, req Request) (Result, error) {
	c := Installed()
	if c == nil {
		return Result{}, errNotConfigured(capability)
	}
	return c.Do(ctx, rc, capability, req)
}

// orgOf is the org a request bills to.
func orgOf(rc *models.RequestContext) string {
	if id := rc.Metadata["org_id"]; id != "" {
		return id
	}
	return rc.Metadata["key_org_id"]
}

// Do runs one capability call: select the candidates, admit the call's worst
// case, serve a per-org cache hit, then try each candidate in order, holding
// a managed one first and falling back only as the capability's class and
// the selector's rules allow. Every attempt, BYOK or managed, refused,
// failed or served, is recorded on rc's call record.
//
// Do is not safe for concurrent use on one request context: it writes the
// request's provider, model and metadata. A caller that fans capability
// calls out runs each on its own request context, or one after another.
// Attempt indices (and the holds keyed by them) are allocated under the call
// record's lock all the same, so they never repeat on one request.
func (c *Core) Do(ctx context.Context, rc *models.RequestContext, capability string, req Request) (Result, error) {
	spec, ok := c.reg.Spec(capability)
	if !ok {
		return Result{}, errNotConfigured(capability)
	}
	call := attachCall(rc, capability, req)
	// Named before any refusal, so the request log records every call
	// (it skips a request with no model); a tried vendor refines it.
	rc.Model, rc.ResolvedModel = capability, capability
	cands, why, apiErr := c.selectCandidates(rc, capability, req)
	if apiErr != nil {
		return Result{}, apiErr
	}
	if len(cands) == 0 {
		return Result{}, noCandidate(capability, why)
	}
	// Both admission refusals hold, each checked once, before any hold:
	// units over a SKU's max -> 400 units_out_of_bounds (T2), and an unbounded
	// or over-ceiling worst case -> 400 request_unbounded (T3).
	if apiErr := checkUnits(capability, cands, req); apiErr != nil {
		return Result{}, apiErr
	}
	if apiErr := c.refuseUnbounded(capability, cands, req); apiErr != nil {
		return Result{}, apiErr
	}
	if apiErr := c.opts.Budget.Admit(ctx, rc, capability, c.worstOf(cands, req)); apiErr != nil {
		return Result{}, apiErr
	}
	org := orgOf(rc)
	if res, ok := c.fromCache(rc, call, capability, cands[0], req, org); ok {
		return res, nil
	}

	var tried []models.Attempt
	var prev error
	for i, cand := range cands {
		a := newAttempt(rc, call.nextIndex(rc), i, prev, capability, cand, c.opts.Now())
		rc.Provider, rc.Model, rc.ResolvedModel = cand.vendor, a.Model, a.Model
		holdMicros := int64(0)
		if cand.managed() {
			// Every managed attempt holds before its vendor is called, even
			// at a worst case of 0 micros: the hold is what fails managed
			// billing closed (no ledger, no account, no credit left), and
			// whatever the vendor then bills settles against it
			// (decisions 5 and 6).
			holdMicros = c.worstCase(cand, req)
			refused := c.refuseSettlementOff(capability)
			if refused == nil {
				refused = c.refuseEndpoint(capability, cand)
			}
			if refused == nil {
				refused = c.hold(ctx, org, rc.Metadata["auth_key_id"], a.AttemptID, holdMicros, c.holdTTL(capability))
			}
			if refused != nil {
				refusedAttempt(&a, refused)
				call.addAttempt(a)
				call.tried(cand.card, callBilling{mode: BillingManaged, credentialType: models.CredentialManaged})
				return Result{}, refused
			}
		}
		if cand.card.NoPerfDisclosure {
			markNoPerfDisclosure(rc)
		}
		if cand.managed() {
			// A call cancelled between its hold and the vendor never reached
			// the vendor: the one case a hold is voided.
			if err := ctx.Err(); err != nil {
				a.Outcome, a.ErrorOrigin = models.OutcomeCancelled, models.OriginGateway
				c.void(org, a.AttemptID, settlementOf(rc, org, &a, holdMicros, c.opts.MarkupBps))
				call.addAttempt(a)
				call.tried(cand.card, callBilling{mode: BillingManaged, credentialType: models.CredentialManaged})
				return Result{}, err
			}
		}
		finished := c.settleOnExit(rc, org, a, cand, capability, req, holdMicros)
		started := c.opts.Now()
		models.MarkDispatched(ctx) // the vendor call is sent
		slog.Info("capability: vendor call", "capability", capability, "vendor", cand.vendor, "attempt_id", a.AttemptID,
			"credential_type", string(cand.cred.Type), "fallback", cand.fallback)
		resp, err := cand.adapter.Call(ctx, VendorCall{Capability: capability, Vendor: cand.vendor, Card: cand.card,
			SKU: cand.sku, Credential: cand.cred, Request: req, Client: c.vendorClientAllow(cand.cred, c.allowPrivate(capability, cand.vendor))})
		// A vendor may echo the key it was sent, or one shaped like it, in any
		// body: scrub it before the answer reaches a record, a log or the caller.
		scrub := newKeyScrubber(cand.cred.APIKey, cand.managed())
		err, resp.Body = scrub.err(err), scrub.body(resp.Body)
		latency := c.opts.Now().Sub(started)
		finished()
		if err == nil {
			c.health.success(capability, cand.vendor, latency)
			return c.served(rc, call, capability, cand, req, &a, resp, holdMicros, latency, org), nil
		}
		_, answered := vendorAnswered(err)
		if transient(err) && (answered || !models.EndedByCallerWithin(ctx, c.Timeout(capability))) {
			c.health.failure(capability, cand.vendor) // an input's 4xx says nothing of the vendor
		}
		c.failed(ctx, rc, call, cand, capability, req, &a, err, holdMicros, latency, org)
		tried = append(tried, a)
		prev = err
		if cand.managed() || cand.card.NoDivert || !spec.Class.fallsBack(ctx, err) || i == len(cands)-1 {
			return Result{}, c.failure(capability, err, tried)
		}
	}
	return Result{}, providerUnavailable(capability, tried)
}

// settleOnExit registers the request finalizer that settles an attempt's
// hold at the estimate if the call never finishes it (an adapter panic): the
// vendor was already sent the call, so it is never voided, and every hold is
// settled on every exit path. The returned func marks the call finished,
// after which served or failed settles the hold itself.
func (c *Core) settleOnExit(rc *models.RequestContext, org string, a models.Attempt, cand candidate, capability string,
	req Request, holdMicros int64) (finished func()) {
	if !cand.managed() {
		return func() {}
	}
	var done atomic.Bool
	rc.AddFinalizer(func() {
		if !done.Load() {
			a.Outcome, a.ErrorOrigin = models.OutcomeError, models.OriginGateway
			var b callBilling
			c.finishFailedHold(rc, cand, capability, req, &a, holdMicros, org, false, false, false, &b)
		}
	})
	return func() { done.Store(true) }
}

// refuseSettlementOff is the 503 for a managed attempt when
// managed.tool_settlement_emit is off: nothing is served unbilled.
func (c *Core) refuseSettlementOff(capability string) *models.APIError {
	if c.opts.SettlementEmitOff {
		return managedUnavailable(capability, ReasonSettlementEmitDisabled)
	}
	return nil
}

// failure is the error a failed call returns: the vendor's own 4xx (the
// input's fault) as a provider error, anything else as 503
// capability_provider_unavailable with the attempts.
func (c *Core) failure(capability string, err error, tried []models.Attempt) *models.APIError {
	if ve, ok := vendorAnswered(err); ok && ve.Status >= 400 && ve.Status < 500 && ve.Status != 429 {
		return models.ErrUpstreamProvider(ve.Status, tried[len(tried)-1].ErrorMessage)
	}
	return providerUnavailable(capability, tried)
}

// nextIndex allocates the request's next attempt index (1-based): after
// every attempt already on the request, recorded on this call but not yet
// published, or handed out to an attempt still in flight. Two Do calls
// running at once on one request therefore never share an attempt id, nor
// the hold keyed by it.
func (c *Call) nextIndex(rc *models.RequestContext) int {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.next = max(c.next, rc.AttemptCount()+len(c.attempts)-c.published) + 1
	return c.next
}
