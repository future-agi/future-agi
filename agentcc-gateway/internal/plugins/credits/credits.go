package credits

import (
	"context"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/finalcost"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

// Plugin is the credits pipeline plugin (pre 510, post after cost).
//
// A managed request (billing_mode managed) is held on its org's managed
// credit before it is dispatched: RESERVE at the request's worst-case cost
// (reserve.go), refused with error-402-v1 or failing closed with 503. After
// the call it is settled at what the cost plugin billed, or voided when nothing was
// billed, and a request finalizer voids a hold nothing settled
// (settle.go). The org's hot-path ledger is OrgLedger.
//
// A managed key (key_type managed) keeps its own prepaid balance, checked
// and debited per request (keycredits.go).
type Plugin struct {
	keyStore    *auth.KeyStore
	enabled     bool
	redisCredit RedisCreditBackend // nil = local-only
	unrecorded  sync.Map           // key id -> *atomic.Int64, signed net deltas the store refused (+debit / -refund)
	keyHolds    sync.Map           // key id -> *keyHoldState, in-flight pre-flight holds
	keyHoldSeq  atomic.Uint64
	keyHoldTTL  time.Duration
	maxCallTime time.Duration // SetMaxCallTime

	keyReplayEvery  time.Duration // how often queued key charges are sent again
	keyReplayMu     sync.Mutex    // guards the two below
	keyReplayCancel context.CancelFunc
	keyReplayDone   chan struct{} // nil = not running

	// orgLedger holds managed requests; requireOrgCredits off admits them
	// without a hold (their spend is still settled).
	orgLedger         *OrgLedger
	requireOrgCredits bool

	settlementMu       sync.RWMutex
	settlementStore    billing.PendingSettlementStore
	pendingSettlements *billing.SettlementRetryQueue
	// pendingVoids is in memory only and apart from the settlements: a gateway
	// that reads a spooled record settles it as a spend, and voids must not take
	// a charge's place in a full queue.
	pendingVoids *billing.SettlementRetryQueue

	settings Settings
	// prices, maxOutput and orgMaxTokens are read at call time; nil leaves a
	// model unpriced, its max output unknown and the org's
	// default_max_tokens_estimate unset. Set them before the gateway serves.
	prices       models.PriceLookup
	ownKeyPrices models.PriceLookup // prices for a prepaid key's call on the org's own provider; nil reads prices
	maxOutput    func(providerID, model string) int
	orgMaxTokens func(orgID string) int
	// contextLength is a model's context in tokens, for a request with no
	// endpoint set; nil or 0 is unknown.
	contextLength func(providerID, model string) int
	// noFiles reports that a model takes no files, so that a PDF for it is read for
	// a fee; nil or false is not known.
	noFiles func(providerID, model string) bool
	// late and lateWorker let a call wait for its cost (SetLateCosts).
	late        *LateCosts
	lateWorker  *finalcost.Worker
	lateRunning sync.WaitGroup
	lateWarned  atomic.Int64 // when warnNotWaiting last logged
	// markWrites has a place for each mark that is being written.
	markWrites chan struct{}
	markWarned atomic.Int64 // when warnMark last logged
	// unknownMax is the models whose missing maximum output was logged.
	unknownMax sync.Map
}

// New creates a new credits plugin.
func New(enabled bool, keyStore *auth.KeyStore) *Plugin {
	return &Plugin{
		keyStore:       keyStore,
		enabled:        enabled,
		keyReplayEvery: time.Minute,
		settings:       DefaultSettings(),
	}
}

// SetRedisCredit attaches a Redis-backed credit store for managed keys'
// balances, for multi-replica support.
func (p *Plugin) SetRedisCredit(rc RedisCreditBackend) {
	p.redisCredit = rc
}

// maxWaitingVoids is how many failed voids wait to be sent again. When half of
// that waits, the void of an unconfirmed hold is not queued any more: the rest is
// for holds that surely exist.
const maxWaitingVoids = 10_000

// SetOrgLedger holds managed requests on their org's ledger. With
// requireCredits false they are admitted without a hold and only settled. Call
// SetSettings first: a void is sent again for as long as a hold lives.
func (p *Plugin) SetOrgLedger(l *OrgLedger, requireCredits bool) {
	p.orgLedger = l
	p.requireOrgCredits = requireCredits

	p.settlementMu.Lock()
	prev, prevVoids := p.pendingSettlements, p.pendingVoids
	if l != nil {
		p.pendingVoids = billing.NewSettlementRetryQueue(voidReplayer{l}, billing.SettlementRetryOptions{
			Component: "managed_credits_voids",
			MaxAge:    p.settings.holdTTL(),
			MaxQueue:  maxWaitingVoids,
		})
		p.pendingSettlements = billing.NewSettlementRetryQueue(settlementReplayer{l}, billing.SettlementRetryOptions{
			Component: "managed_credits",
			Store:     p.settlementStore,
		})
	} else {
		p.pendingSettlements, p.pendingVoids = nil, nil
	}
	p.settlementMu.Unlock()
	prev.Stop()
	prevVoids.Stop()
}

// SetSettlementStore attaches a durable backing store for failed org-ledger
// settlements so they survive transient outages and gateway restarts.
func (p *Plugin) SetSettlementStore(store billing.PendingSettlementStore) {
	if p == nil {
		return
	}
	p.settlementMu.Lock()
	p.settlementStore = store
	if p.pendingSettlements != nil {
		p.pendingSettlements.SetStore(store)
	}
	p.settlementMu.Unlock()
}

func (p *Plugin) settlementQueue() *billing.SettlementRetryQueue {
	if p == nil {
		return nil
	}
	p.settlementMu.RLock()
	q := p.pendingSettlements
	p.settlementMu.RUnlock()
	return q
}

func (p *Plugin) voidQueue() *billing.SettlementRetryQueue {
	p.settlementMu.RLock()
	defer p.settlementMu.RUnlock()
	return p.pendingVoids
}

// StartSettlementReplay loads any spooled org-ledger settlements and runs the
// background replay loops, theirs and the prepaid keys', until ctx is cancelled
// or StopSettlementReplay runs.
func (p *Plugin) StartSettlementReplay(ctx context.Context) {
	if q := p.settlementQueue(); q != nil {
		q.Start(ctx)
	}
	p.startKeyReplay(ctx)
	p.voidQueue().Start(ctx)
}

// StopSettlementReplay stops the background settlement replay loops.
func (p *Plugin) StopSettlementReplay() {
	if q := p.settlementQueue(); q != nil {
		q.Stop()
	}
	p.stopKeyReplay(context.Background())
	p.voidQueue().Stop()
}

// PendingSettlementCount reports how many failed org-ledger settlements are
// queued awaiting replay.
func (p *Plugin) PendingSettlementCount() int {
	if q := p.settlementQueue(); q != nil {
		return q.PendingCount()
	}
	return 0
}

// ReplayPendingSettlements immediately attempts to replay every queued failed
// org-ledger settlement and returns the number still pending.
func (p *Plugin) ReplayPendingSettlements(ctx context.Context) int {
	if q := p.settlementQueue(); q != nil {
		return q.Flush(ctx)
	}
	return 0
}

// SetSettings sets the managed.* values the hot path uses.
func (p *Plugin) SetSettings(s Settings) { p.settings = s }

// SetPrices sets the price lookup worst-case estimates read, at call time
// (the gateway's injected Handlers.Deps().Prices).
func (p *Plugin) SetPrices(prices models.PriceLookup) { p.prices = prices }

// SetOwnKeyPrices sets the price lookup a prepaid key's hold reads for a call
// on the org's own provider, which the org's managed credit never pays for.
func (p *Plugin) SetOwnKeyPrices(prices models.PriceLookup) { p.ownKeyPrices = prices }

// SetMaxOutput sets the lookup of a model's max output tokens; 0 is unknown.
func (p *Plugin) SetMaxOutput(fn func(providerID, model string) int) { p.maxOutput = fn }

// SetContextLength sets the lookup of a model's context length; 0 is unknown.
func (p *Plugin) SetContextLength(fn func(providerID, model string) int) { p.contextLength = fn }

// SetNoFiles sets the lookup of the models that take no files.
func (p *Plugin) SetNoFiles(fn func(providerID, model string) bool) { p.noFiles = fn }

// SetOrgMaxTokens sets the lookup of an org's
// managed_models.default_max_tokens_estimate; 0 is unset.
func (p *Plugin) SetOrgMaxTokens(fn func(orgID string) int) { p.orgMaxTokens = fn }

// OrgLedger returns the managed-credit ledger the plugin holds requests on.
func (p *Plugin) OrgLedger() *OrgLedger { return p.orgLedger }

func (p *Plugin) Name() string  { return "credits" }
func (p *Plugin) Priority() int { return 510 } // Run-budget admission is 509; run-budget settlement is 515.

// ShouldSkipOnCacheHit is false: a request reserved before a cache answered
// it must still be voided.
func (p *Plugin) ShouldSkipOnCacheHit() bool { return false }

// orgIDOf is the org a request bills to.
func orgIDOf(rc *models.RequestContext) string {
	if id := rc.Metadata["org_id"]; id != "" {
		return id
	}
	return rc.Metadata["key_org_id"]
}

// isManaged reports whether rc is billed to its org's managed credit. A
// platform-funded key's call or a model-bundle-funded call never is: the bundle
// quota engine already holds and settles it, preventing bundle double-billing.
func isManaged(rc *models.RequestContext) bool {
	return rc.Metadata["billing_mode"] == models.BillingModeManaged && orgIDOf(rc) != "" && !models.PlatformFunded(rc) && !models.BundleFunded(rc)
}

// ownProviderKeyOnly reports whether rc runs only on the caller's own
// provider key, which the vendor bills: a decision call. It never draws a
// managed key's prepaid balance, and an empty balance does not block it. Its
// route sets no managed billing mode, so the org's managed-credit hold and
// settlement (reserve, finishManaged) never take it either; were one ever
// billed to the org's managed credit, it would still be held and settled
// there first, the stricter outcome.
func ownProviderKeyOnly(rc *models.RequestContext) bool {
	return rc.EndpointType == "decision"
}

// ProcessRequest holds a managed request on its org's managed credit, and
// checks a managed key's own balance.
func (p *Plugin) ProcessRequest(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if rc.Flags.AdmissionDryRun != nil {
		return pipeline.ResultContinue()
	}
	if !p.enabled || models.BundleFunded(rc) {
		return pipeline.ResultContinue()
	}
	// A managed request with no bound org would skip the hold (isManaged needs
	// an org): refuse it, so billing never falls back to a header or default org.
	// This runs before the no-spend pass, so a cleanup delete refuses it too.
	if rc.Metadata["billing_mode"] == models.BillingModeManaged && !models.PlatformFunded(rc) && !models.BundleFunded(rc) && orgIDOf(rc) == "" {
		return pipeline.ResultError(errManagedOrgRequired())
	}
	// A call that cannot spend, such as a delete, is neither held nor
	// refused for a balance that has run out.
	if rc.Flags.NoSpend || models.BundleFunded(rc) {
		return pipeline.ResultContinue()
	}
	// Async video jobs manage their own durable hold/settlement in
	// internal/video/lifecycle keyed by "video:<jobID>"; skip the sync hold here.
	if p.orgLedger != nil && isManaged(rc) && rc.EndpointType != "video" {
		if apiErr := p.reserve(ctx, rc); apiErr != nil {
			return pipeline.ResultError(apiErr)
		}
	}
	if ownProviderKeyOnly(rc) {
		return pipeline.ResultContinue()
	}
	return p.checkKeyBalance(ctx, rc)
}

// ProcessResponse settles or voids a managed request's hold; a request it
// settled to the org is never also charged to a managed key. Otherwise it
// debits a managed key's own balance.
func (p *Plugin) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if rc.Flags.AdmissionDryRun != nil {
		return pipeline.ResultContinue()
	}
	if !p.enabled || models.BundleFunded(rc) {
		return pipeline.ResultContinue()
	}
	if p.orgLedger != nil && rc.EndpointType != "video" && p.finishManaged(rc) {
		if rc.Billing.WaitsForCost {
			withoutCost(rc)
		}
		return pipeline.ResultContinue()
	}
	if ownProviderKeyOnly(rc) {
		return pipeline.ResultContinue()
	}
	return p.chargeKey(rc)
}
