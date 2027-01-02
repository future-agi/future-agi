package budget

import (
	"cmp"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"log/slog"
	"math"
	"net/http"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// RedisBudgetBackend is an optional interface for Redis-backed budget counters.
// When set, the plugin uses Redis as the primary store and falls back to
// local in-memory counters when Redis is unavailable.
type RedisBudgetBackend interface {
	RecordSpend(org, level, key, period, model string, cost float64) (float64, bool)
	GetSpend(org, level, key, period string) (float64, map[string]float64, bool)
	GetSpends(org string, levels []budgetpkg.SpendLevel) []budgetpkg.SpendReading
	Available() bool
}

// Plugin enforces hierarchical spend budgets as a pipeline plugin.
// Priority 90: runs after auth (100) and RBAC (95).
type Plugin struct {
	nativePolicy NativePolicyPreparer // injected before serving; nil refuses native quotes
	capStore     *redisstate.CapHoldStore
	capStates    sync.Map
	trackerHolds sync.Map // *models.RequestContext -> []*budgetpkg.Reservation
	orgHolds     sync.Map // *models.RequestContext -> *orgBudgetReservation
	owedHolds    owedHolds
	tracker      *budgetpkg.Tracker
	pricing      *PricingLookup
	enabled      bool
	tenantStore  *tenant.Store
	redisBudget  RedisBudgetBackend // nil = local-only
	orgCounters  sync.Map           // orgID -> *orgHierarchyCounters
	now          func() time.Time   // the clock; time.Now outside tests
	countsSince  time.Time          // when this gateway began to count

	// estimate is the worst-case cost of a call (SetAdmissionEstimator).
	estimate    Estimator
	maxCallTime time.Duration // SetMaxCallTime
	defaultHold float64       // SetDefaultHold

	unpricedWarned     warnOnce     // models warnUnpriced named
	notCountedWarned   warnOnce     // models warnNotCountedNodeWide named
	unpricedAlertCount atomic.Int64 // total requests hitting cost_source=unpriced in budget metering

	// seedHold is set from RequireSpendSeed until MarkSpendSeeded: the
	// start-up spend seed has not read the recorded spend of every budget
	// yet, so the blocking org budget levels whose spend it has not read, and
	// those levels of the node's own budgets (nodeSeedHold), fail closed.
	// lateOrgs holds the orgs in the spend summary whose config had not
	// arrived when it was seeded (HoldLateOrg), until their own seed
	// (ReleaseLateOrg).
	seedHold atomic.Pointer[seedHold]
	lateOrgs sync.Map // orgID -> struct{}
	// seedStatus is what the hold reports (SpendSeedHold, SpendSeedMetrics):
	// since when it holds and why the seed last failed.
	seedStatus spendSeedStatus
}

// HoldLateOrg keeps an org held after SpendSeedRead and MarkSpendSeeded: the
// org has recorded spend but its config had not arrived when the summary was
// seeded, so its levels are seeded later. ReleaseLateOrg lifts it. Budgets
// whose spend was read for the org on its own are not held.
func (p *Plugin) HoldLateOrg(orgID string) { p.lateOrgs.Store(orgID, struct{}{}) }

// ReleaseLateOrg lifts HoldLateOrg once the org is seeded or given up on.
func (p *Plugin) ReleaseLateOrg(orgID string) { p.lateOrgs.Delete(orgID) }

func (p *Plugin) seedHeld(orgID, period string) bool {
	h := p.seedHold.Load()
	if h.unread(orgID, period) {
		return true
	}
	_, late := p.lateOrgs.Load(orgID)
	return late && !h.ownRead(orgID, period)
}

// unseededBudget is the refusal of a call held to an org budget level that
// blocks past its limit while its seed is still pending, unless the org sets
// budgets.fail_mode=open. A warn or throttle level is not held: it never
// refuses a call for its spend. The message names the level only, never
// spend; the metadata asks for a retry, as the other transient
// budget_state_unavailable refusals do.
func (p *Plugin) unseededBudget(c orgLevelCheck) *models.APIError {
	if c.action != tenant.BudgetActionBlock || !p.seedHeld(c.orgID, c.period) {
		return nil
	}
	if p.tenantStore != nil {
		if orgCfg := p.tenantStore.Get(c.orgID); orgCfg != nil && orgCfg.BudgetsFailMode() == "open" {
			return nil
		}
	}
	return seedHoldRefusal(c.level, c.key)
}

// nodeSeedHold is the refusal of a call held to one of the node's own budget
// levels (the node tracker, budgets: in the gateway's config) while the
// start-up spend seed is pending: the seed reads those levels' spend too
// (seedNodeTracker), so until then their counters start from zero. Only a
// level that blocks (hard) over a period not read yet is held
// (budgetpkg.Tracker.SeedHeldLevel); a call from an org that sets
// budgets.fail_mode=open is not, as for its own levels.
func (p *Plugin) nodeSeedHold(rc *models.RequestContext, id identity) *models.APIError {
	hold := p.seedHold.Load()
	if hold == nil {
		return nil
	}
	if orgID := rc.Metadata[tenant.MetadataKeyOrgID]; orgID != "" && p.tenantStore != nil {
		if orgCfg := p.tenantStore.Get(orgID); orgCfg != nil && orgCfg.BudgetsFailMode() == "open" {
			return nil
		}
	}
	level, key, held := p.tracker.SeedHeldLevel(func(period string) bool { return hold.unread("", period) }, id.team, id.users, id.keyName, []string{id.model, rc.Model}, id.tags)
	if !held {
		return nil
	}
	return seedHoldRefusal(level, key)
}

// seedHoldRefusal is the 503 budget_state_unavailable of a budget level held
// until the spend seed succeeds. The message names the level only, never
// spend; the metadata asks for a retry, as the other transient
// budget_state_unavailable refusals do, under a reason of its own: the budget
// is there and will be checked (the app sends no such call another way).
func seedHoldRefusal(level, key string) *models.APIError {
	name := "org budget"
	if level != "org" {
		name = fmt.Sprintf("%s '%s' budget", level, key)
	}
	return models.ErrLimit(http.StatusServiceUnavailable, models.ErrTypeServer, "budget_state_unavailable",
		"The "+name+" cannot be checked right now: this gateway has not yet read the spend recorded this period. Retry shortly.",
		models.PaymentMeta{RemedyHint: "retry", Reason: models.ReasonSpendNotRead, RetryAfterSec: 5})
}

// maxUnpricedWarnings bounds each warn-once set so a caller cycling through
// model names cannot grow it without limit.
const maxUnpricedWarnings = 1024

// SetRedisBudget attaches a Redis-backed store for per-org (tenant) budgets
// across replicas. Config-file global levels stay pod-local unless
// ShareGlobalBudgets is also called.
func (p *Plugin) SetRedisBudget(rb RedisBudgetBackend) {
	p.redisBudget = rb
	if store, ok := rb.(interface {
		CapHolds() *redisstate.CapHoldStore
	}); ok {
		p.capStore = store.CapHolds()
	}
}

// ShareGlobalBudgets makes the config-file global levels read and write the
// Redis ledger that durable video reservations and settlements use, so
// ordinary and video spend count against one ceiling across replicas. If a
// ledger read fails, ordinary requests are checked against this replica's
// local counters; video creation fails closed with 503. Startup-only, after
// SetRedisBudget. The gateway calls it only when video generation is enabled.
func (p *Plugin) ShareGlobalBudgets() {
	if p.tracker != nil && p.redisBudget != nil {
		p.tracker.SetGlobalBudgetBackend(p.redisBudget)
	}
}

func budgetStoreUnavailable() pipeline.PluginResult {
	return pipeline.ResultError(&models.APIError{Status: http.StatusServiceUnavailable, Type: models.ErrTypeServer, Code: "budget_store_unavailable", Message: "Durable video budget accounting required"})
}

// PricingLookup provides model pricing for independent cost calculation.
type PricingLookup struct {
	pricing map[string]modelPricing
	custom  map[string]config.CustomPricing // the operator's own entries in pricing
}

type modelPricing struct {
	inputPerMTok  float64
	outputPerMTok float64
}

// NewPricingLookup creates a pricing lookup from custom pricing config.
func NewPricingLookup(custom map[string]config.CustomPricing) *PricingLookup {
	p := &PricingLookup{pricing: defaultPricing(), custom: custom}
	for model, cp := range custom {
		p.pricing[model] = modelPricing{
			inputPerMTok:  cp.InputPerMTok,
			outputPerMTok: cp.OutputPerMTok,
		}
	}
	return p
}

func (p *PricingLookup) calculateCost(model string, promptTokens, completionTokens int) (float64, bool) {
	mp, ok := p.pricing[model]
	if !ok {
		return 0, false
	}
	pt := promptTokens
	if pt < 0 {
		pt = 0
	}
	ct := completionTokens
	if ct < 0 {
		ct = 0
	}
	cost := float64(pt)*mp.inputPerMTok/1_000_000 + float64(ct)*mp.outputPerMTok/1_000_000
	return cost, true
}

// New creates a new budget plugin.
func New(tracker *budgetpkg.Tracker, pricing *PricingLookup, enabled bool, tenantStore *tenant.Store) *Plugin {
	return &Plugin{
		tracker:     tracker,
		pricing:     pricing,
		enabled:     enabled,
		tenantStore: tenantStore,
		now:         time.Now,
		countsSince: time.Now().UTC(),
		defaultHold: config.DefaultBudgetHoldUSD,
	}
}

func (p *Plugin) clock() time.Time {
	if p.now == nil {
		return time.Now().UTC()
	}
	return p.now().UTC()
}

func (p *Plugin) Name() string  { return "budget" }
func (p *Plugin) Priority() int { return 40 } // After auth (20), RBAC (30), the quota (33), guardrails (34) and the cache (35).

// PostPriority records spend after credits (510) has settled the request, so
// the budget counts what credits charged: credits can replace the cost
// plugin's price, as when it charges a managed call that was sent and left
// without usage at its hold (credits chargeAtHold), and rewrites the cost
// metadata this plugin reads. Nothing credits did not rewrite changes: the
// cost plugin's price is read as before.
func (p *Plugin) PostPriority() int { return 511 }

// orgBudgetCounter tracks spend within a period for a single budget level.
type orgBudgetCounter struct {
	mu               sync.Mutex
	totalSpend       float64
	modelSpend       map[string]float64
	heldSpend        int64 // micro-dollars, as the shared ledger holds them: a sum of floats need not return to 0
	modelHeld        map[string]int64
	largest          int64 // the most one call was recorded at since the start, in micro-dollars; a new period keeps it (unpricedHold)
	unpricedBooked   bool  // an unpriced call booked conservative spend in this period
	periodStart      time.Time
	doubts           budgetpkg.Doubts // SeedDoubt
	warnedThresholds map[string]struct{}

	// The level's throttle (K9): the wall-clock minute and the requests
	// admitted in it past the limit. Guarded by orgHierarchyCounters.throttleMu.
	throttleWindow time.Time
	throttleCount  int
}

// orgHierarchyCounters holds per-level counters for a single org.
type orgHierarchyCounters struct {
	mu         sync.Mutex // protects map creation only
	reserveMu  sync.Mutex // serializes check-and-reserve across levels of this org; nothing waits for Redis under it
	throttleMu sync.Mutex // guards every counter's throttle window
	org        *orgBudgetCounter
	teams      map[string]*orgBudgetCounter
	users      map[string]*orgBudgetCounter
	keys       map[string]*orgBudgetCounter
	tags       map[string]*orgBudgetCounter
	// requestTags are the counters of LevelRequestTag.
	requestTags map[string]*orgBudgetCounter
}

func newOrgHierarchyCounters() *orgHierarchyCounters {
	return &orgHierarchyCounters{
		teams: make(map[string]*orgBudgetCounter),
		users: make(map[string]*orgBudgetCounter),
		keys:  make(map[string]*orgBudgetCounter),
		tags:  make(map[string]*orgBudgetCounter),

		requestTags: make(map[string]*orgBudgetCounter),
	}
}

func (h *orgHierarchyCounters) getOrCreateCounter(level, key string) *orgBudgetCounter {
	h.mu.Lock()
	defer h.mu.Unlock()

	switch level {
	case "org":
		if h.org == nil {
			h.org = &orgBudgetCounter{modelSpend: make(map[string]float64)}
		}
		return h.org
	case "team":
		if _, ok := h.teams[key]; !ok {
			h.teams[key] = &orgBudgetCounter{modelSpend: make(map[string]float64)}
		}
		return h.teams[key]
	case "user":
		if _, ok := h.users[key]; !ok {
			h.users[key] = &orgBudgetCounter{modelSpend: make(map[string]float64)}
		}
		return h.users[key]
	case "key":
		if _, ok := h.keys[key]; !ok {
			h.keys[key] = &orgBudgetCounter{modelSpend: make(map[string]float64)}
		}
		return h.keys[key]
	case "tag":
		if _, ok := h.tags[key]; !ok {
			h.tags[key] = &orgBudgetCounter{modelSpend: make(map[string]float64)}
		}
		return h.tags[key]
	case LevelRequestTag:
		if _, ok := h.requestTags[key]; !ok {
			h.requestTags[key] = &orgBudgetCounter{modelSpend: make(map[string]float64)}
		}
		return h.requestTags[key]
	}
	return nil
}

// ProcessRequest checks all applicable budgets before the provider call.
func (p *Plugin) ProcessRequest(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	// A platform-funded key's calls are not counted against the org's gateway
	// budgets or its strict daily caps, so none of these checks refuse them
	// and no cap is reserved (finishCaps then finds no cap state); its own USD
	// cap still applies (keyscope).
	if models.PlatformFunded(rc) || models.BundleFunded(rc) {
		return pipeline.ResultContinue()
	}
	// A call that cannot spend, such as a delete, is not refused, and no cap
	// is reserved for it: a key out of budget can still clean up.
	if rc.Flags.NoSpend {
		return pipeline.ResultContinue()
	}
	if err := p.reserveCaps(ctx, rc); err != nil {
		return pipeline.ResultError(err)
	}
	// Global budget check.
	if p.enabled && p.tracker != nil {
		id := extractIdentity(rc)

		// Until the start-up seed has read the spend recorded this period, a
		// blocking node level fails closed instead of counting from zero.
		if err := p.nodeSeedHold(rc, id); err != nil {
			return pipeline.ResultError(err)
		}

		var est float64
		longPrompt := false
		if p.estimate != nil && isChat(rc) && rc.Request != nil {
			if e := p.estimate(ctx, rc, Attempt{Provider: rc.Provider, NamedOutput: true}); e.State == Estimated && e.USD > 0 {
				est, longPrompt = e.USD, e.LongPrompt
			}
		}

		p.startTrackerHolds(rc)
		// Through an alias, the model named is held to its own per-model
		// budget too (OME-1005): both must pass.
		result, hold := p.tracker.ReserveBudgetUsersRouted(ctx, id.team, id.users, id.keyName, rc.Model, id.model, id.tags, est)
		if requested := rc.Model; requested != id.model && requested != "" {
			result = asRequested(result, id.model, requested)
		}

		if result.Remaining >= 0 {
			rc.Metadata["budget_remaining"] = fmt.Sprintf("%.2f", result.Remaining)
		}
		if len(result.Warnings) > 0 {
			rc.Metadata["budget_warning"] = "true"
		}
		// A store outage is never reported as an exhausted budget. Ordinary
		// requests were checked against local counters; video needs the ledger.
		if result.StoreUnavailable && rc.EndpointType == "video" {
			hold.Release()
			return budgetStoreUnavailable()
		}

		if !result.Allowed {
			rc.Metadata["budget_blocked_by"] = result.BlockedBy
			if est > 0 {
				budget := result.BlockedBy
				if strings.HasPrefix(budget, "user:") {
					budget = "user" // the caller's value, which can be an e-mail address
				}
				slog.Info("budget: call refused", "request_id", rc.RequestID, "budget", budget, "model", id.model,
					"estimate_usd", est, "prompt_tokens", billing.EstimateInputTokens(rc.Request))
			}
			stampRefusal(rc, result.BlockedLevel, result.BlockedPeriod, result.BlockedPeriodStart, tenant.BudgetActionBlock)
			if result.OnEstimate {
				return pipeline.ResultError(trackerEstimateBlock(trackerScope(result.BlockedBy), result.BlockMsg, est, result.Left, longPrompt, result.BlockedPeriod, result.BlockedPeriodStart, p.clock()))
			}
			return pipeline.ResultError(trackerBudgetBlock(trackerScope(result.BlockedBy), result.BlockMsg, result.BlockedPeriod, result.BlockedPeriodStart, p.clock()))
		}

		if hold != nil {
			p.addTrackerHold(rc, hold)
		}
	}

	if rc.EndpointType == "video" && p.enabled && p.tracker != nil {
		scopes := p.videoScopes(rc)
		if len(scopes) > 0 && (p.redisBudget == nil || !p.redisBudget.Available()) {
			return budgetStoreUnavailable()
		}
		data, _ := json.Marshal(scopes)
		rc.Metadata[models.MetadataVideoGlobalScopes] = string(data)
	}
	// Per-org hierarchical budget check.
	if p.tenantStore != nil {
		orgID := rc.Metadata[tenant.MetadataKeyOrgID]
		if orgID != "" {
			orgCfg, isProvider, customProviders := p.tenantStore.GetWithProviderIndex(orgID)
			if orgCfg != nil && orgCfg.Budgets != nil && orgCfg.Budgets.Enabled {
				if err := p.checkOrgHierarchicalBudgets(ctx, orgCfg, isProvider, customProviders, orgID, rc); err != nil {
					return pipeline.ResultError(err)
				}
			}
		}
	}

	return pipeline.ResultContinue()
}

// stampRefusal writes contract K1's metadata on a budget refusal, over any
// value the caller sent: the level, its period and period start (RFC 3339
// UTC) and the action that refused.
func stampRefusal(rc *models.RequestContext, level, period string, start time.Time, action string) {
	rc.Metadata["budget_exceeded_level"] = level
	rc.Metadata["budget_period"] = period
	rc.Metadata["budget_period_start"] = budgetpkg.FormatPeriodStart(start)
	rc.Metadata["budget_action"] = action
}

// levelThrottle is a throttle level past its limit, waiting for a slot.
type levelThrottle struct {
	counter *orgBudgetCounter
	level   string // as K1 names it
	period  string
	start   time.Time
	rpm     int
	message string
}

// orgLevelCheck is one level's budget check.
type orgLevelCheck struct {
	orgID, level, key, period string
	// counted is the counter it is held to, when that is not named as the level.
	counted         string
	limit           float64
	action          string
	rpm             int
	warn            float64
	thresholds      []float64
	perModel        map[string]float64
	isProvider      func(string) bool
	customProviders []string

	// admit is budgets.admission_estimate: the level reads the ledger fail
	// closed and a block level counts an estimated worst case against what
	// is left.
	admit    bool
	estimate CallEstimate // set when a level blocks
	ledger   budgetpkg.SpendReading
}

func (c orgLevelCheck) blocks() bool { return c.action == tenant.BudgetActionBlock }

// counter is the name of the counter the level is held to.
func (c orgLevelCheck) counter() string { return cmp.Or(c.counted, c.level) }

// enforcedLevel reports whether lc has a limit to hold calls to: its own, or
// one for a model where the budget says that it holds alone.
func enforcedLevel(lc *tenant.BudgetLevelConfig) bool {
	if lc == nil {
		return false
	}
	if lc.Limit > 0 {
		return true
	}
	if !lc.HoldsPerModelAlone() {
		return false
	}
	for _, limit := range lc.PerModel {
		if limit > 0 {
			return true
		}
	}
	return false
}

// checkOrgHierarchicalBudgets checks all per-org budget levels and returns an error if blocked.
func (p *Plugin) checkOrgHierarchicalBudgets(ctx context.Context, orgCfg *tenant.OrgConfig, isProvider func(string) bool, customProviders []string, orgID string, rc *models.RequestContext) *models.APIError {
	budgets := orgCfg.Budgets
	hc := p.getOrgHierarchy(orgID)
	id := extractIdentity(rc)
	now := p.clock()

	defaultPeriod := budgets.DefaultPeriod
	if defaultPeriod == "" {
		defaultPeriod = "monthly"
	}
	warnThreshold := budgets.WarnFraction()

	var checks []orgLevelCheck
	// Org-level budget (backward compat: use OrgLimit if set).
	if budgets.OrgLimit > 0 {
		checks = append(checks, orgLevelCheck{
			orgID: orgID, level: "org", period: orgBudgetPeriod(budgets), limit: budgets.OrgLimit,
			action: budgets.OrgBudgetAction(), rpm: budgets.OrgThrottleRPM(), warn: warnThreshold,
			thresholds: budgets.WarnFractions(),
			admit:      budgets.AdmissionEstimate,
		})
	}
	level := func(name, counted, key string, lc *tenant.BudgetLevelConfig) {
		if !enforcedLevel(lc) {
			return
		}
		period := lc.Period
		if period == "" {
			period = defaultPeriod
		}
		checks = append(checks, orgLevelCheck{
			orgID: orgID, level: name, counted: counted, key: key, period: period, limit: lc.Limit,
			action: lc.LevelAction(), rpm: lc.LevelThrottleRPM(),
			warn: lc.LevelWarnFraction(warnThreshold), thresholds: lc.LevelWarnFractions(warnThreshold),
			perModel: lc.PerModel, isProvider: isProvider, customProviders: customProviders,
			admit: budgets.AdmissionEstimate,
		})
	}
	if id.team != "" {
		level("team", "", id.team, budgets.Teams[id.team])
	}
	// The request's user and the key's owner (K4).
	for _, user := range id.users {
		level("user", "", user, budgets.Users[user])
	}
	// Key name, gateway key ID, and key prefix.
	for _, keyKey := range id.keyKeys() {
		level("key", "", keyKey, budgets.Keys[keyKey])
	}
	for _, tagKey := range id.tagKeys() {
		level(levelTag, "", tagKey, budgets.Tags[tagKey])
	}
	if len(budgets.Tags) > 0 {
		for _, tagKey := range RequestTagKeys(rc) {
			if lc := budgets.Tags[tagKey]; lc.HoldsRequestTags() {
				level(levelTag, LevelRequestTag, tagKey, lc)
			}
		}
	}

	// Read before the lock, and only when it is needed: it reads the whole
	// request, and one large body must not hold up the org's other calls.
	var estimate CallEstimate
	if budgets.AdmissionEstimate || slices.ContainsFunc(checks, orgLevelCheck.blocks) {
		estimate = p.callEstimate(ctx, rc, Attempt{Provider: rc.Provider, FullOutput: budgets.AdmissionEstimate, DenseText: budgets.AdmissionEstimate})
	}
	if budgets.AdmissionEstimate {
		if err := requireEstimate(rc, estimate); err != nil {
			return err
		}
	}

	// Also before the lock: a Redis round trip under it would cap the org's
	// whole throughput. Spend recorded after this read is not missed, as
	// ReserveHold compares the limit with the ledger's spend at that moment.
	p.readLedger(orgID, checks)

	res, lowestRemaining, err := p.reserveLocally(ctx, hc, rc, checks, estimate, budgets.AdmissionEstimate, now)
	if err != nil {
		return err
	}
	if res != nil {
		if err := p.shareOrgHolds(rc, res, now); err != nil {
			return err
		}
	}

	if lowestRemaining >= 0 {
		rc.Metadata["org_budget_remaining"] = fmt.Sprintf("%.2f", lowestRemaining)
	}

	return nil
}

// readLedger reads what the shared ledger has for each of checks. Without a
// ledger, or while it is down, the readings stay unanswered.
func (p *Plugin) readLedger(orgID string, checks []orgLevelCheck) {
	if len(checks) == 0 || p.redisBudget == nil || !p.redisBudget.Available() {
		return
	}
	levels := make([]budgetpkg.SpendLevel, len(checks))
	for i, c := range checks {
		levels[i] = budgetpkg.SpendLevel{Level: c.counter(), Key: redisKeyPart(c.key), Period: c.period}
	}
	for i, reading := range p.redisBudget.GetSpends(orgID, levels) {
		checks[i].ledger = reading
	}
}

// reserveLocally checks every level and holds the call's cost at the blocking
// ones in this replica, as one step: a burst of concurrent calls cannot pass a
// hard budget together. The reservation is nil when no level blocks.
func (p *Plugin) reserveLocally(ctx context.Context, hc *orgHierarchyCounters, rc *models.RequestContext, checks []orgLevelCheck, estimate CallEstimate, admit bool, now time.Time) (*orgBudgetReservation, float64, *models.APIError) {
	lowestRemaining := -1.0
	var throttled []levelThrottle
	var holds []*orgHold

	hc.reserveMu.Lock()
	defer hc.reserveMu.Unlock()

	for _, c := range checks {
		c.estimate = estimate
		if err := p.checkLevel(hc, rc, &lowestRemaining, &throttled, &holds, now, c); err != nil {
			return nil, 0, err
		}
	}

	// Every level admitted the request: take the throttle slots it needs.
	if len(throttled) > 0 {
		if err := p.takeThrottleSlots(hc, rc, throttled, now); err != nil {
			return nil, 0, err
		}
	}
	if len(holds) == 0 {
		return nil, lowestRemaining, nil
	}
	return p.placeOrgHolds(ctx, rc, holds, estimate, admit), lowestRemaining, nil
}

// bookedModel is the model a level with the limits perModel books rc's spend
// under: the fallback model when fallback serves the request, otherwise the
// routed model or the requested one (BookingModelWithProviders).
func bookedModel(rc *models.RequestContext, perModel map[string]float64, isProvider func(string) bool) string {
	if rc.FallbackModel != "" {
		return budgetpkg.CanonicalModelWithProviders(rc.FallbackModel, isProvider)
	}
	return budgetpkg.BookingModelWithProviders(perModel, rc.Model, rc.RoutedModel, isProvider)
}

// checkLevel checks one budget level, including its per-model sub-budgets:
// past the limit a block level refuses now, a throttle level is listed for a
// throttle slot, a warn level only warns.
func (p *Plugin) checkLevel(hc *orgHierarchyCounters, rc *models.RequestContext, lowestRemaining *float64, throttled *[]levelThrottle, holds *[]*orgHold, now time.Time, c orgLevelCheck) *models.APIError {
	// The seed reads no per-model spend for these levels.
	if c.limit > 0 {
		if err := p.unseededBudget(c); err != nil {
			return err
		}
	}
	bc := hc.getOrCreateCounter(c.counter(), c.key)
	// Held before spent: a call that settles between the two is then in both,
	// never in neither.
	held, modelHeld := bc.currentHeld(c.period, now)
	spend, modelSpend, ledgerOK := p.mergeLedger(bc, c.ledger, c.period, now)
	if c.admit && !ledgerOK && c.blocks() {
		return ledgerUnreadableRefusal(c.level, c.key)
	}

	strict := false
	var holdAmt int64
	if c.blocks() {
		strict = c.estimate.strict(c.admit)
		holdAmt = p.levelHold(rc, bc, c.estimate.Model, p.holdAmount(c.estimate), c.admit)
		if unpricedOnOwnKey(rc, c.estimate) {
			holdAmt = unpricedHold(bc, c.limit, 0)
		}
	}
	refusalLevel := budgetpkg.RefusalLevel(c.level, c.key)
	period := budgetpkg.RefusalPeriod(c.period)
	start := budgetpkg.PeriodStart(period, now)

	note := func(remaining float64) {
		if remaining < 0 {
			remaining = 0
		}
		if *lowestRemaining < 0 || remaining < *lowestRemaining {
			*lowestRemaining = remaining
		}
	}
	past := func(message string, onEstimate bool) *models.APIError {
		switch c.action {
		case tenant.BudgetActionBlock:
			rc.Metadata["org_budget_blocked"] = "true"
			stampRefusal(rc, refusalLevel, period, start, tenant.BudgetActionBlock)
			if onEstimate {
				return orgEstimateBlock(orgScope(c.level, c.key), message, c.estimate.LongPrompt, period, start, now)
			}
			return orgBudgetBlock(orgScope(c.level, c.key), message, period, start, now)
		case tenant.BudgetActionThrottle:
			for _, t := range *throttled {
				if t.counter == bc {
					return nil
				}
			}
			*throttled = append(*throttled, levelThrottle{
				counter: bc, level: refusalLevel, period: period, start: start, rpm: c.rpm,
				message: fmt.Sprintf("%s; throttled to %d requests a minute", message, c.rpm),
			})
		}
		return nil
	}

	if c.limit > 0 {
		note(c.limit - spend)
		if c.level == "org" {
			rc.Metadata["org_budget_remaining"] = fmt.Sprintf("%.2f", math.Max(c.limit-spend, 0))
		}
		if spend >= c.limit*c.warn {
			rc.Metadata["org_budget_warning"] = "true"
		}
		if crossed := bc.claimWarningThresholds(c.level, c.key, period, now, spend, c.limit, c.thresholds); len(crossed) > 0 {
			appendBudgetWarnings(rc, crossed)
		}
		switch judgeHold(c.limit, spend, held, holdAmt, strict) {
		case limitSpent:
			msg := spentMessage(c.level, c.key, "", spend, c.limit, c.period) +
				unpricedSpentNote(c.blocks() && unpricedOnOwnKey(rc, c.estimate), bc.hasUnpricedBooked(c.period, now))
			if err := past(msg, false); err != nil {
				return err
			}
		case overWorstCase:
			if err := past(worstCaseMessage(c.level, c.key, c.estimate.USD, c.limit-spend), true); err != nil {
				return err
			}
		case holdsFull:
			return holdsFullRefusal(rc, c.level, c.key, c.period, c.limit, now)
		}
	}

	// Check per-model limits: the model named and, through an alias, the
	// model it is routed to (OME-1005), whose limit its spend is booked
	// against (SpendModel). Both must pass.
	if rc.Model != "" && c.perModel != nil {
		seenCanonical := make(map[string]bool, 2)
		for _, model := range rc.PolicyModels() {
			cm := budgetpkg.CanonicalModelWithProviders(model, c.isProvider)
			if seenCanonical[cm] {
				continue
			}
			seenCanonical[cm] = true
			modelLimit, ok := perModelLimit(c.perModel, cm, c.isProvider)
			if !ok || modelLimit <= 0 {
				continue
			}
			ms := canonicalModelSpend(modelSpend, cm, c.isProvider)
			mh := canonicalModelHeld(modelHeld, cm, c.isProvider)
			note(modelLimit - ms)
			if ms >= modelLimit*c.warn {
				rc.Metadata["org_budget_warning"] = "true"
			}
			// A refusal on the routed model names the requested one, as
			// routed, never the routed target (OME-1057).
			named := "model '" + rc.Model + "'"
			if model != rc.Model {
				named += " as routed"
			}
			switch judgeHold(modelLimit, ms, mh, holdAmt, strict) {
			case limitSpent:
				msg := spentMessage(c.level, c.key, named, ms, modelLimit, c.period) +
					unpricedSpentNote(c.blocks() && unpricedOnOwnKey(rc, c.estimate), bc.hasUnpricedBooked(c.period, now))
				if err := past(msg, false); err != nil {
					return err
				}
			case overWorstCase:
				if err := past(worstCaseMessage(c.level, c.key, c.estimate.USD, modelLimit-ms)+" ("+named+" per-model budget)", true); err != nil {
					return err
				}
			case holdsFull:
				return holdsFullRefusal(rc, c.level, c.key, c.period, modelLimit, now)
			}
		}
	}

	if c.blocks() {
		h := &orgHold{
			counter: bc, orgID: c.orgID, level: c.level, counted: c.counter(), key: c.key, period: c.period,
			limit: max(c.limit, 0), perModel: c.perModel, isProvider: c.isProvider, customProviders: c.customProviders,
		}
		h.model = h.bookedModel(rc)
		if p.redisBudget != nil && len(c.customProviders) > 0 && h.model != "" && h.modelLimit() > 0 {
			h.legacyAliases = legacyModelAliases(h.model, c.customProviders, modelSpend, c.isProvider, rc.Model, rc.RoutedModel, rc.FallbackModel)
		}
		*holds = append(*holds, h)
	}

	return nil
}

// asRequested is the global check of the model a routing override sent the
// request to (routed) as the caller sees it: a refusal by routed's own
// per-model budget names the model the caller asked for (requested), as
// routed, never the routed target, as the other OME-1005 refusals do
// (OME-1057). BlockedBy, read only by the audit log, keeps the routed name.
func asRequested(r budgetpkg.CheckResult, routed, requested string) budgetpkg.CheckResult {
	name := budgetpkg.NodeModel(routed)
	if r.Allowed || !strings.HasSuffix(r.BlockedBy, ":model:"+name) {
		return r
	}
	r.BlockMsg = strings.ReplaceAll(r.BlockMsg, "model '"+name+"'", "model '"+requested+"' as routed")
	return r
}

// mergeChecks is the verdict of two global budget checks of one request
// (the requested and the routed model, OME-1005): refused when either
// refuses, with the first refusal's reason; the lower remaining; both
// checks' warnings.
func mergeChecks(a, b budgetpkg.CheckResult) budgetpkg.CheckResult {
	out := a
	if a.Allowed && !b.Allowed {
		out = b
		out.Warnings = a.Warnings
	}
	if b.Remaining >= 0 && (out.Remaining < 0 || b.Remaining < out.Remaining) {
		out.Remaining = b.Remaining
	}
	for _, w := range b.Warnings {
		if !slices.Contains(out.Warnings, w) {
			out.Warnings = append(out.Warnings, w)
		}
	}
	out.StoreUnavailable = a.StoreUnavailable || b.StoreUnavailable
	return out
}

// budgetThrottled is the 429 a call can retry past: the budget refuses it now
// and is not exhausted. action is the level's own.
func budgetThrottled(rc *models.RequestContext, level, period string, start time.Time, action, message string, retryAfterSec int) *models.APIError {
	rc.Metadata["org_budget_throttled"] = "true"
	stampRefusal(rc, level, period, start, action)
	return &models.APIError{
		Status:        http.StatusTooManyRequests,
		Type:          models.ErrTypeRateLimit,
		Code:          "budget_throttled",
		Message:       message,
		RetryAfterSec: retryAfterSec,
	}
}

// takeThrottleSlots admits the request through every throttle level it is
// past (contract K9): each admits rpm requests per wall-clock minute. When
// one has no slot left the request gets 429 budget_throttled with Retry-After
// (the seconds to that level's next minute) and no level's slot is taken.
// Slots are counted per gateway replica.
func (p *Plugin) takeThrottleSlots(hc *orgHierarchyCounters, rc *models.RequestContext, throttled []levelThrottle, now time.Time) *models.APIError {
	window := now.Truncate(time.Minute)
	hc.throttleMu.Lock()
	defer hc.throttleMu.Unlock()
	for _, t := range throttled {
		used := t.counter.throttleCount
		if !t.counter.throttleWindow.Equal(window) {
			used = 0
		}
		if used >= t.rpm {
			retry := int(math.Ceil(window.Add(time.Minute).Sub(now).Seconds()))
			if retry < 1 {
				retry = 1
			}
			return budgetThrottled(rc, t.level, t.period, t.start, tenant.BudgetActionThrottle, t.message, retry)
		}
	}
	for _, t := range throttled {
		if !t.counter.throttleWindow.Equal(window) {
			t.counter.throttleWindow, t.counter.throttleCount = window, 0
		}
		t.counter.throttleCount++
	}
	return nil
}

// getCounterSpend returns current spend for a counter, resetting if period expired.
func (p *Plugin) getCounterSpend(bc *orgBudgetCounter, period string, now time.Time) (float64, map[string]float64) {
	bc.mu.Lock()
	defer bc.mu.Unlock()

	bc.roll(period, now)
	ms := make(map[string]float64, len(bc.modelSpend))
	for m, s := range bc.modelSpend {
		ms[m] = s
	}
	return bc.totalSpend, ms
}

// startTrackerHolds lets the request hold from here on; before, CheckHop only
// reads. Until then the request may be handed to a copy (an async job), which
// would count its hold as another call's. The holds of an earlier run of the
// plugin go first.
func (p *Plugin) startTrackerHolds(rc *models.RequestContext) {
	p.releaseTrackerHolds(rc)
	p.trackerHolds.Store(rc, []*budgetpkg.Reservation(nil))
	rc.AddFinalizer(func() {
		p.releaseTrackerHolds(rc)
	})
}

// addTrackerHold keeps hold until the request ends. If it has ended already,
// hold goes back at once.
func (p *Plugin) addTrackerHold(rc *models.RequestContext, hold *budgetpkg.Reservation) {
	holds, started := p.trackerHoldsOf(rc)
	if !started {
		hold.Release()
		return
	}
	p.trackerHolds.Store(rc, append(holds, hold))
}

// trackerHoldsOf are the tracker's holds of the request, and whether it may
// hold (startTrackerHolds).
func (p *Plugin) trackerHoldsOf(rc *models.RequestContext) ([]*budgetpkg.Reservation, bool) {
	v, started := p.trackerHolds.Load(rc)
	holds, _ := v.([]*budgetpkg.Reservation)
	return holds, started
}

func (p *Plugin) releaseTrackerHolds(rc *models.RequestContext) {
	if v, ok := p.trackerHolds.LoadAndDelete(rc); ok {
		for _, hold := range v.([]*budgetpkg.Reservation) {
			hold.Release()
		}
	}
}

// ProcessResponse records actual spend against all applicable budgets.
func (p *Plugin) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	defer p.releaseTrackerHolds(rc)
	defer p.releaseOrgHolds(rc)
	p.finishCaps(rc) // no cap state for a platform-funded call: it returns at once
	// A platform-funded key's spend is logged with its cost and counted by
	// its own USD cap, never in the org, key-name, user or global counters.
	if models.PlatformFunded(rc) || models.BundleFunded(rc) {
		return pipeline.ResultContinue()
	}
	// Durable video settlement reconciles both global and tenant reservations.
	if rc.Metadata[models.MetadataVideoSettlement] == models.VideoSettlementDirect {
		return pipeline.ResultContinue()
	}
	if rc.Billing.WaitsForCost {
		return pipeline.ResultContinue() // Book counts it
	}
	cost, priced := p.calculateCost(rc)
	if !priced {
		cost = p.unpricedSpend(rc)
		p.warnUnpriced(rc)
	}

	// The org's own counters record a cost only the response states, since the
	// org chose the provider. The node-wide tracker does not: one org's
	// provider could state a cost that uses up a budget every org shares.
	nodeWide := p.enabled && p.tracker != nil
	if nodeWide && rc.Metadata["cost_fallback"] == "response" {
		if _, nodeWide = p.operatorCost(rc); !nodeWide {
			p.warnNotCountedNodeWide(rc)
		}
	}

	// Global budget tracking.
	if nodeWide {
		if cost > 0 {
			id := extractIdentity(rc)
			nodeSpendOf(rc, id).record(p.tracker, cost)
			p.releaseTrackerHolds(rc)

			result := p.tracker.CheckBudgetUsers(id.team, id.users, id.keyName, id.model, id.tags)
			// As at admission: the requested model's own budget too.
			if requested := rc.Model; requested != id.model && requested != "" {
				result = mergeChecks(result, p.tracker.CheckBudgetUsers(id.team, id.users, id.keyName, requested, id.tags))
			}
			if result.Remaining >= 0 {
				rc.Metadata["budget_remaining"] = fmt.Sprintf("%.2f", result.Remaining)
			}
			if len(result.Warnings) > 0 {
				rc.Metadata["budget_warning"] = "true"
			}
		}
	}

	// Per-org spend: every org's org level, whether or not its budgets are
	// on or set, so a budget set partway through a period is checked against
	// the period's spend so far; each level its budgets configure.
	// Cached usage belongs to the provider call that filled the cache.
	if cost > 0 && p.tenantStore != nil && !rc.Flags.CacheHit {
		if orgID := rc.Metadata[tenant.MetadataKeyOrgID]; orgID != "" {
			var budgets *tenant.BudgetsConfig
			orgCfg, isProvider, _ := p.tenantStore.GetWithProviderIndex(orgID)
			if orgCfg != nil {
				budgets = orgCfg.Budgets
			}
			p.recordOrgHierarchicalSpend(budgets, isProvider, orgID, rc, cost)
			if !priced {
				p.markUnpricedLevels(orgID, spendLevels(budgets, isProvider, rc))
			}
		}
	}

	return pipeline.ResultContinue()
}

func chatAccountingUsage(rc *models.RequestContext) *models.Usage {
	if rc == nil || rc.EndpointType == "embedding" {
		return nil
	}
	return rc.UsageForAccounting()
}

// orgBudgetPeriod is the period the org level counts over: the org's
// org_period, else its default_period, else monthly (also for an org with no
// budgets section).
func orgBudgetPeriod(budgets *tenant.BudgetsConfig) string {
	if budgets != nil {
		if budgets.OrgPeriod != "" {
			return budgets.OrgPeriod
		}
		if budgets.DefaultPeriod != "" {
			return budgets.DefaultPeriod
		}
	}
	return "monthly"
}

// recordOrgHierarchicalSpend records cost against the org level (budgets
// may be nil, on or off: the org level is always counted) and, when the org
// has a budgets section, against each level it configures, on or off, so
// switching budgets on enforces the period's spend so far. Response
// metadata is written only for an org whose budgets are on.
func (p *Plugin) recordOrgHierarchicalSpend(budgets *tenant.BudgetsConfig, isProvider func(string) bool, orgID string, rc *models.RequestContext, cost float64) {
	p.recordLevels(orgID, spendLevels(budgets, isProvider, rc), cost)
	if budgets == nil {
		return
	}
	if budgets.Enabled && budgets.OrgLimit > 0 {
		orgCounter := p.getOrgHierarchy(orgID).getOrCreateCounter("org", "")
		orgCounter.mu.Lock()
		remaining := budgets.OrgLimit - orgCounter.totalSpend
		orgCounter.mu.Unlock()
		if remaining < 0 {
			remaining = 0
		}
		rc.Metadata["org_budget_remaining"] = fmt.Sprintf("%.2f", remaining)
	}
	if budgets.Enabled {
		p.evaluateOrgSpendWarnings(budgets, orgID, rc, p.clock())
	}
}

// spendLevel is a budget level that a call's cost is recorded against.
type spendLevel struct {
	Level  string `json:"level"`
	Key    string `json:"key,omitempty"`
	Period string `json:"period"`
	Model  string `json:"model,omitempty"`
}

// recordLevels records cost against each of levels, in its current period.
func (p *Plugin) recordLevels(orgID string, levels []spendLevel, cost float64) {
	hc := p.getOrgHierarchy(orgID)
	now := p.clock()
	for _, l := range levels {
		p.recordToCounterWithRedis(hc.getOrCreateCounter(l.Level, l.Key), orgID, l.Level, l.Key, l.Model, cost, l.Period, now)
	}
}

// markUnpricedLevels records that conservative spend from an unpriced call
// contributed to each counter in its current period, so later exhaustion
// refusals can explain why the budget was used up.
func (p *Plugin) markUnpricedLevels(orgID string, levels []spendLevel) {
	hc := p.getOrgHierarchy(orgID)
	now := p.clock()
	for _, l := range levels {
		hc.getOrCreateCounter(l.Level, l.Key).markUnpricedBooked(l.Period, now)
	}
}

// spendLevels are the levels that rc's cost is recorded against
// (recordOrgHierarchicalSpend).
func spendLevels(budgets *tenant.BudgetsConfig, isProvider func(string) bool, rc *models.RequestContext) []spendLevel {
	levels := []spendLevel{{Level: "org", Period: orgBudgetPeriod(budgets), Model: rc.SpendModel()}}
	if budgets == nil {
		return levels
	}
	id := extractIdentity(rc)
	defaultPeriod := budgets.DefaultPeriod
	if defaultPeriod == "" {
		defaultPeriod = "monthly"
	}

	record := func(level, key string, lc *tenant.BudgetLevelConfig) {
		if lc == nil {
			return
		}
		period := lc.Period
		if period == "" {
			period = defaultPeriod
		}
		levels = append(levels, spendLevel{Level: level, Key: key, Period: period, Model: bookedModel(rc, lc.PerModel, isProvider)})
	}

	if id.team != "" && budgets.Teams != nil {
		record("team", id.team, budgets.Teams[id.team])
	}
	// The request's user and the key's owner, each charged once (K4).
	if budgets.Users != nil {
		for _, user := range id.users {
			record("user", user, budgets.Users[user])
		}
	}
	if budgets.Keys != nil {
		for _, keyKey := range id.keyKeys() {
			record("key", keyKey, budgets.Keys[keyKey])
		}
	}
	if budgets.Tags != nil {
		for _, tagKey := range id.tagKeys() {
			record(levelTag, tagKey, budgets.Tags[tagKey])
		}
		for _, tagKey := range RequestTagKeys(rc) {
			record(LevelRequestTag, tagKey, budgets.Tags[tagKey])
		}
	}
	return levels
}

// recordToCounter adds cost to a counter, resetting if period expired.
// When a Redis backend is available, it writes through to Redis as well.
func (p *Plugin) recordToCounter(bc *orgBudgetCounter, model string, cost float64, period string, now time.Time) {
	if bc == nil {
		return
	}
	bc.mu.Lock()
	defer bc.mu.Unlock()

	bc.roll(period, now)
	// Recorded as the shared ledger records it, so the ledgers agree.
	cost = models.SpendUSD(cost)
	bc.totalSpend += cost
	bc.largest = max(bc.largest, models.SpendMicros(cost))
	if model != "" {
		bc.modelSpend[model] += cost
	}
}

// recordToCounterWithRedis writes spend to both local and Redis.
func (p *Plugin) recordToCounterWithRedis(bc *orgBudgetCounter, orgID, level, key, model string, cost float64, period string, now time.Time) {
	// Always write to local counter.
	p.recordToCounter(bc, model, cost, period, now)

	// Write-through to Redis if available.
	if p.redisBudget != nil {
		p.redisBudget.RecordSpend(orgID, level, redisKeyPart(key), period, model, cost)
	}
}

// getCounterSpendWithRedis reads the shared Redis ledger and this gateway's
// local counter and checks against the larger of the two, per total and per
// model; without Redis it is the local counter. The local counter is written
// on every call, so it never reads less than this gateway recorded: when the
// ledger stops taking writes (a noeviction Redis at its memory cap refuses
// them while reads still answer) the budget still trips instead of admitting
// calls on a stale ledger. Other replicas' spend is only in Redis, so Redis
// wins whenever it holds more.
func (p *Plugin) getCounterSpendWithRedis(bc *orgBudgetCounter, orgID, level, key, period string, now time.Time) (float64, map[string]float64) {
	total, perModel, _ := p.getCounterSpendLedger(bc, orgID, level, key, period, now)
	return total, perModel
}

// getCounterSpendLedger is getCounterSpendWithRedis with whether the shared
// ledger answered: false when Redis is attached but down or unreadable, so
// the spend is the local counter alone. True without Redis, which is
// local-only by design.
func (p *Plugin) getCounterSpendLedger(bc *orgBudgetCounter, orgID, level, key, period string, now time.Time) (float64, map[string]float64, bool) {
	var reading budgetpkg.SpendReading
	if p.redisBudget != nil && p.redisBudget.Available() {
		reading.Total, reading.PerModel, reading.OK = p.redisBudget.GetSpend(orgID, level, redisKeyPart(key), period)
	}
	return p.mergeLedger(bc, reading, period, now)
}

// mergeLedger is getCounterSpendLedger for a ledger reading taken before.
func (p *Plugin) mergeLedger(bc *orgBudgetCounter, reading budgetpkg.SpendReading, period string, now time.Time) (float64, map[string]float64, bool) {
	local, localModels := p.getCounterSpend(bc, period, now)
	if !reading.OK {
		return local, localModels, p.redisBudget == nil
	}
	merged := make(map[string]float64, len(reading.PerModel)+len(localModels))
	for m, s := range reading.PerModel {
		merged[m] = s
	}
	for m, s := range localModels {
		if s > merged[m] {
			merged[m] = s
		}
	}
	return max(local, reading.Total), merged, true
}

// InvalidateOrg is called on every change to an org's config (main.go's
// onOrgConfigChange). A change of config, its removal included, does not
// change what the org spent this period, and the org level is counted for
// every org, so the counters are kept: each resets at its own period start,
// and a level's limit, action and period are read from the config on every
// request. There is one small set of counters per org that sends traffic.
func (p *Plugin) InvalidateOrg(string) {}

func (p *Plugin) getOrgHierarchy(orgID string) *orgHierarchyCounters {
	if v, ok := p.orgCounters.Load(orgID); ok {
		return v.(*orgHierarchyCounters)
	}
	hc := newOrgHierarchyCounters()
	actual, _ := p.orgCounters.LoadOrStore(orgID, hc)
	return actual.(*orgHierarchyCounters)
}

// calculateCost is the cost of a served call. priced is false when the call
// was billable and no price resolves for it: not in the cost plugin, whose
// price is read first, and not in the budget's own table.
func (p *Plugin) calculateCost(rc *models.RequestContext) (cost float64, priced bool) {
	// A legacy prepaid key's request the cache answered made no upstream
	// call, and credits never debits the key for it (credits chargeKey), so
	// the budget records the nothing the key was debited, not the cached
	// usage priced by the cost plugin (a semantic hit) or from its own table
	// (an exact hit). The key is told apart as credits managedKey does.
	if rc.Flags.CacheHit && rc.Metadata["key_type"] == "managed" && rc.Metadata["auth_key_id"] != "" {
		return 0, true
	}

	// Try reading from metadata first (if cost plugin already ran).
	costStr, hasCost := rc.Metadata["cost"]
	if rc.Metadata["cost_fallback"] == "response" {
		if cost, ok := p.operatorCost(rc); ok {
			return cost, true
		}
	}
	if costStr != "" {
		if cost, err := strconv.ParseFloat(costStr, 64); err == nil {
			return cost, true
		}
	}

	// A managed request the cache answered made no upstream call and is not
	// billable: the cost plugin prices no managed hit (cost FinalizeRequest;
	// it is skipped outright on an exact hit) and credits voids its hold, so
	// the budget records the nothing credits charged, never the cached usage
	// priced from its own table.
	if rc.Flags.CacheHit && rc.Metadata["billing_mode"] == models.BillingModeManaged {
		return 0, true
	}

	// Calculate independently from usage data.
	usage := chatAccountingUsage(rc)
	if usage == nil {
		// Only a chat answer carries its usage here; for any other call the
		// cost plugin says whether it had a price.
		return 0, rc.Response != nil || rc.Flags.CacheHit || rc.Metadata["cost_source"] != string(models.CostSourceUnpriced)
	}

	model := rc.ResolvedModel
	if model == "" {
		model = rc.Model
	}

	// A price of 0 leaves no cost behind; it is a price all the same.
	priced = isFreeCatalogueTokenRequest(rc, hasCost) || rc.Flags.CacheHit ||
		usage.PromptTokens+usage.CompletionTokens <= 0
	if p.pricing == nil {
		if !priced {
			slog.Warn("budget: no pricing table available")
		}
		return 0, priced
	}

	tableCost, ok := p.pricing.calculateCost(model, usage.PromptTokens, usage.CompletionTokens)
	if !ok {
		// Try the other model name.
		if model == rc.ResolvedModel && rc.Model != "" {
			tableCost, ok = p.pricing.calculateCost(rc.Model, usage.PromptTokens, usage.CompletionTokens)
		}
	}
	return tableCost, ok || priced
}

// operatorCost prices rc, whose cost only its response states (cost_fallback
// "response"), at the operator's own price for the model that served it: a
// cost_tracking.custom_pricing entry, never a built-in one. It is false when
// the operator set none.
func (p *Plugin) operatorCost(rc *models.RequestContext) (float64, bool) {
	usage := chatAccountingUsage(rc)
	if p.pricing == nil || usage == nil {
		return 0, false
	}
	// The response's own name for the model comes last: the provider chooses it.
	for _, model := range []string{sentModel(rc), rc.FallbackModel, rc.ResolvedModel} {
		if _, ok := p.pricing.custom[model]; ok {
			return p.pricing.calculateCost(model, usage.PromptTokens, usage.CompletionTokens)
		}
	}
	return 0, false
}

// sentModel is the model rc was served by, as the gateway named it: the
// fallback that answered, else the model asked for or routed to.
func sentModel(rc *models.RequestContext) string {
	if fallback := rc.Metadata["fallback_model"]; fallback != "" {
		return fallback
	}
	return rc.SpendModel()
}

// isFreeCatalogueTokenRequest reports whether rc was priced at 0 (cost absent):
// a stated-free token model of the catalogue, or the org's own price.
func isFreeCatalogueTokenRequest(rc *models.RequestContext, hasCost bool) bool {
	switch rc.EndpointType {
	case "", "chat", "completion", "completions", "responses", "messages", "embedding",
		"anthropic_messages", "genai_generate", "genai_stream":
		return !hasCost && (rc.Metadata["cost_source"] == "catalogue" || rc.Metadata["cost_source"] == string(models.CostSourceOrgCustom))
	default:
		return false
	}
}

// orgBudgetsOn reports whether rc's org has budgets switched on.
func (p *Plugin) orgBudgetsOn(rc *models.RequestContext) bool {
	if p.tenantStore == nil {
		return false
	}
	orgCfg := p.tenantStore.Get(rc.Metadata[tenant.MetadataKeyOrgID])
	return orgCfg != nil && orgCfg.Budgets != nil && orgCfg.Budgets.Enabled
}

// matchesCanonicalModel reports whether key canonicalizes to target without
// allocating or scanning providers when key cannot possibly end with target.
func matchesCanonicalModel(key, target string, isProvider func(string) bool) bool {
	if key == target {
		return true
	}
	if len(key) <= len(target) {
		return false
	}
	// CanonicalModelWithProviders either preserves key verbatim (e.g. Bedrock
	// ARNs) or strips leading "<provider>/" segments, so any key != target can
	// only match when it ends with "/"+target.
	if key[len(key)-len(target)-1] != '/' || key[len(key)-len(target):] != target {
		return false
	}
	return budgetpkg.CanonicalModelWithProviders(key, isProvider) == target
}

// canonicalModelSpend sums spend across all recorded keys that canonicalize to
// target under isProvider, so spend written under a custom-prefixed name and
// its canonical name is counted together without losing continuity across
// upgrades or provider config changes.
func canonicalModelSpend(modelSpend map[string]float64, target string, isProvider func(string) bool) float64 {
	if len(modelSpend) == 0 {
		return 0
	}
	var total float64
	for m, s := range modelSpend {
		if matchesCanonicalModel(m, target, isProvider) {
			total += s
		}
	}
	return total
}

func canonicalModelHeld(modelHeld map[string]int64, target string, isProvider func(string) bool) int64 {
	if len(modelHeld) == 0 {
		return 0
	}
	var total int64
	for m, v := range modelHeld {
		if matchesCanonicalModel(m, target, isProvider) {
			total += v
		}
	}
	return total
}

// legacyModelAliases returns legacy Redis model keys that canonicalize to
// canonicalModel under the org's custom providers so ReserveHold's Lua script
// sums legacy spend and active holds atomically alongside canonicalModel.
// Returns nil without allocating when customProviders is empty or
// canonicalModel is a Bedrock ARN.
func legacyModelAliases(canonicalModel string, customProviders []string, modelSpend map[string]float64, isProvider func(string) bool, rawModels ...string) []string {
	if len(customProviders) == 0 || canonicalModel == "" || strings.Contains(canonicalModel, "arn:") {
		return nil
	}
	aliases := make([]string, 0, len(customProviders))
	add := func(alias string) {
		if alias == "" || alias == canonicalModel || slices.Contains(aliases, alias) {
			return
		}
		aliases = append(aliases, alias)
	}
	for _, prefix := range customProviders {
		add(prefix + "/" + canonicalModel)
	}
	for m := range modelSpend {
		if m != canonicalModel && matchesCanonicalModel(m, canonicalModel, isProvider) {
			add(m)
		}
	}
	for _, raw := range rawModels {
		if raw == "" || raw == canonicalModel {
			continue
		}
		if idx := strings.IndexByte(raw, '/'); idx > 0 && isProvider != nil && isProvider(raw[:idx]) && matchesCanonicalModel(raw, canonicalModel, isProvider) {
			add(raw)
		}
	}
	return aliases
}

// perModelLimit returns the configured per-model limit matching canonical model
// id, keeping the lower positive limit when multiple keys collapse to one id.
func perModelLimit(perModel map[string]float64, model string, isProvider func(string) bool) (float64, bool) {
	limit, found := 0.0, false
	for k, v := range perModel {
		if !matchesCanonicalModel(k, model, isProvider) {
			continue
		}
		if !found || limit <= 0 || (v > 0 && v < limit) {
			limit = v
		}
		found = true
	}
	return limit, found
}

// UnpricedAlertCount returns the total number of requests with token usage
// that fell through budget metering with cost_source=unpriced (OME-1479).
func (p *Plugin) UnpricedAlertCount() int64 {
	return p.unpricedAlertCount.Load()
}

// warnUnpriced marks a call that has no price, which a budget counts at
// unpricedSpend, and logs once per model how to price it, when a budget
// applies: the gateway's own or the org's. Budgets price from their own table,
// not the model database the cost plugin reads, so the hint names both keys:
// setting only one leaves the other gap open. A call that is not chat is marked
// only: the cost plugin logs its missing price.
func (p *Plugin) warnUnpriced(rc *models.RequestContext) {
	if !p.enabled && !p.orgBudgetsOn(rc) {
		return
	}
	if rc.Metadata == nil {
		rc.Metadata = make(map[string]string)
	}
	rc.Metadata["budget_unpriced_warning"] = "true"
	if rc.Response == nil {
		return
	}
	model := rc.ResolvedModel
	if model == "" {
		model = rc.Model
	}
	p.unpricedAlertCount.Add(1)
	if !p.unpricedWarned.first(model) {
		return
	}
	slog.Warn("budget: no pricing for model; a budget counts its requests at the estimate made before each, and without one a budget that blocks counts each at its dearest request so far, or at its whole limit before the first; on Future AGI credits at $0",
		"alert", "budget_cost_source_unpriced",
		"cost_source", string(models.CostSourceUnpriced),
		"model", model,
		"provider", rc.Provider,
		"request_id", rc.RequestID,
		"hint", "set cost_tracking.custom_pricing.<model> (input_per_mtok / output_per_mtok, USD per million tokens); "+
			"the request log's cost is priced separately, from model_database.overrides.<model>.pricing (input_per_token / output_per_token, USD per token)",
	)
}

// warnOnce is a set of the models one warning has named.
type warnOnce struct {
	seen  sync.Map
	count atomic.Int32
}

// first reports whether model is new to the set, and adds it. It is false for
// every model past maxUnpricedWarnings.
func (w *warnOnce) first(model string) bool {
	if w.count.Load() >= maxUnpricedWarnings {
		return false
	}
	if _, seen := w.seen.LoadOrStore(model, struct{}{}); seen {
		return false
	}
	w.count.Add(1)
	return true
}

// warnNotCountedNodeWide logs, once per model, that the node-wide budgets do
// not count a cost only the response states. It names the model sent, since
// the provider chooses the name in its response.
func (p *Plugin) warnNotCountedNodeWide(rc *models.RequestContext) {
	model := sentModel(rc)
	if !p.notCountedWarned.first(model) {
		return
	}
	slog.Warn("budget: a model's cost is known only from the provider's response; its requests are not counted against the node-wide budgets",
		"alert", "budget_cost_only_from_response",
		"model", model,
		"provider", rc.Provider,
		"request_id", rc.RequestID,
		"hint", "set cost_tracking.custom_pricing.<model> (input_per_mtok / output_per_mtok, USD per million tokens) to count them; "+
			"the org's own budgets count the cost the response states",
	)
}

// identity is who a request's budgets are for.
type identity struct {
	team, keyName, keyID, keyPrefix, model string
	// users: the request's user (contract K4), then the key's owner when it
	// is another user: both users' budgets apply.
	users []string
	tags  map[string]string
}

// keyKeys returns the distinct non-empty key identifiers (name, gateway key ID,
// and key prefix) so key budgets keyed by any of them are enforced and counted.
func (id identity) keyKeys() []string {
	var out []string
	for _, cand := range []string{id.keyName, id.keyID, id.keyPrefix} {
		if cand != "" && !slices.Contains(out, cand) {
			out = append(out, cand)
		}
	}
	return out
}

// requestUserID is the request's user (contract K4): the agent context's
// user id (x-agentcc-user-id or metadata.agent.user_id) when sent, else the
// body's user (rc.UserID), else the key's owner.
func requestUserID(rc *models.RequestContext) string {
	if rc.Agent.UserID != "" {
		return rc.Agent.UserID
	}
	if rc.UserID != "" {
		return rc.UserID
	}
	return rc.Metadata["auth_key_owner"]
}

func extractIdentity(rc *models.RequestContext) identity {
	id := identity{
		team:      rc.Metadata["key_team"],
		keyName:   rc.Metadata["auth_key_name"],
		keyID:     rc.Metadata["auth_key_id"],
		keyPrefix: rc.Metadata["auth_key_prefix"],
		// Per-model spend is booked, and checked, under the model sent: the
		// fallback model when a scheduled replay already chose one, otherwise a
		// routing override's model when it renamed the request (OME-1005).
		model: func() string {
			if rc.FallbackModel != "" {
				return budgetpkg.CanonicalModel(rc.FallbackModel)
			}
			return rc.SpendModel()
		}(),
		tags: extractTags(rc),
	}
	if id.team == "" {
		id.team = rc.Metadata["rbac_team"]
	}
	if user := requestUserID(rc); user != "" {
		id.users = append(id.users, user)
	}
	if owner := rc.Metadata["auth_key_owner"]; owner != "" && (len(id.users) == 0 || owner != id.users[0]) {
		id.users = append(id.users, owner)
	}
	return id
}

// tagKeys are the request's tags as budget keys ("key:value"), sorted.
func (id identity) tagKeys() []string {
	if len(id.tags) == 0 {
		return nil
	}
	keys := make([]string, 0, len(id.tags))
	for k, v := range id.tags {
		keys = append(keys, k+":"+v)
	}
	sort.Strings(keys)
	return keys
}

func extractTags(rc *models.RequestContext) map[string]string {
	// The tags of metadata named "tag:<name>" (levelTag).
	tags := make(map[string]string)
	for k, v := range rc.Metadata {
		if len(k) > 4 && k[:4] == "tag:" {
			tags[k[4:]] = v
		}
	}
	return tags
}

// redisKeyPart is a level key as the Redis counters key it: as is up to 64
// bytes, else "h:" and the first 40 hex digits of its SHA-256 (contract K4),
// so a long user id cannot grow a Redis key without bound.
func redisKeyPart(key string) string {
	if len(key) <= 64 {
		return key
	}
	sum := sha256.Sum256([]byte(key))
	return "h:" + hex.EncodeToString(sum[:])[:40]
}

func defaultPricing() map[string]modelPricing {
	return map[string]modelPricing{
		"gpt-4o":            {inputPerMTok: 2.50, outputPerMTok: 10.00},
		"gpt-4o-mini":       {inputPerMTok: 0.15, outputPerMTok: 0.60},
		"gpt-4-turbo":       {inputPerMTok: 10.00, outputPerMTok: 30.00},
		"gpt-4":             {inputPerMTok: 30.00, outputPerMTok: 60.00},
		"gpt-3.5-turbo":     {inputPerMTok: 0.50, outputPerMTok: 1.50},
		"o1":                {inputPerMTok: 15.00, outputPerMTok: 60.00},
		"o1-mini":           {inputPerMTok: 3.00, outputPerMTok: 12.00},
		"o3-mini":           {inputPerMTok: 1.10, outputPerMTok: 4.40},
		"claude-3-opus":     {inputPerMTok: 15.00, outputPerMTok: 75.00},
		"claude-3-sonnet":   {inputPerMTok: 3.00, outputPerMTok: 15.00},
		"claude-3-haiku":    {inputPerMTok: 0.25, outputPerMTok: 1.25},
		"claude-3.5-sonnet": {inputPerMTok: 3.00, outputPerMTok: 15.00},
		"gemini-1.5-pro":    {inputPerMTok: 1.25, outputPerMTok: 5.00},
		"gemini-1.5-flash":  {inputPerMTok: 0.075, outputPerMTok: 0.30},
		"gemini-2.0-flash":  {inputPerMTok: 0.10, outputPerMTok: 0.40},
		"command-r-plus":    {inputPerMTok: 2.50, outputPerMTok: 10.00},
		"command-r":         {inputPerMTok: 0.15, outputPerMTok: 0.60},
	}
}

// usdAmount renders a dollar amount for a refusal message: two decimals from a
// cent up, and below a cent up to four significant digits with trailing zeros
// dropped, so a $0.0003 limit reads $0.0003 rather than $0.00.
func usdAmount(v float64) string {
	a := math.Abs(v)
	if a == 0 || a >= 0.01 || math.IsNaN(v) || math.IsInf(v, 0) {
		return fmt.Sprintf("%.2f", v)
	}
	decimals := int(math.Ceil(-math.Log10(a))) + 3
	if decimals > 15 {
		decimals = 15
	}
	s := strings.TrimRight(strconv.FormatFloat(v, 'f', decimals, 64), "0")
	if strings.HasSuffix(s, ".") {
		return fmt.Sprintf("%.2f", v)
	}
	return s
}
