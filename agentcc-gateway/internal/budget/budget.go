package budget

import (
	"context"
	"crypto/rand"
	"fmt"
	"log/slog"
	"math"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Tracker manages hierarchical budget tracking across org, team, user, key, and tag levels.
// Thread-safe: each budget level has its own mutex, and reserveMu serializes
// multi-level atomic pre-flight reservations.
type Tracker struct {
	durable       GlobalBudgetBackend
	warnThreshold float64
	defaultPeriod string
	reserveMu     sync.Mutex
	maxCallTime   time.Duration // SetMaxCallTime

	org   *levelBudget
	teams map[string]*levelBudget
	users map[string]*levelBudget
	keys  map[string]*levelBudget
	tags  map[string]*levelBudget
}

// SetMaxCallTime gives the tracker the longest that a call may run, for the shared
// holds of calls without a deadline; set it before the gateway serves.
func (t *Tracker) SetMaxCallTime(d time.Duration) { t.maxCallTime = d }

// levelBudget pairs a budget configuration with a runtime counter.
type levelBudget struct {
	period   string
	limit    float64
	hard     bool
	perModel map[string]float64 // by NodeModel
	counter  counter
}

// counter tracks spend and active in-flight holds within a period.
// Protected by its own mutex.
type counter struct {
	mu          sync.Mutex
	totalSpend  float64
	modelSpend  map[string]float64
	heldTotal   float64
	heldModel   map[string]float64
	periodStart time.Time
	requests    int64
	doubts      Doubts // SeedDoubt
}

// Reservation represents an active in-flight pre-flight hold across one or more
// hard budget levels. Call Release once the request settles, errors, or cancels.
type Reservation struct {
	once         sync.Once
	holds        []heldLevel
	durable      GlobalBudgetHoldBackend
	durableHolds []durableHoldSpec
	modelOnly    bool
}

type heldLevel struct {
	lb     *levelBudget
	level  string
	key    string
	model  string // the model the level will book the call under
	amount float64
}

// heldBy is what reservations hold at lb under model.
func heldBy(reservations []*Reservation, lb *levelBudget, model string) float64 {
	var held float64
	for _, r := range reservations {
		for _, h := range r.holds {
			if h.lb == lb && h.model == model {
				held += h.amount
			}
		}
	}
	return held
}

// heldFor is what all calls in flight hold at lb under model.
func (lb *levelBudget) heldFor(model string) float64 {
	lb.counter.mu.Lock()
	defer lb.counter.mu.Unlock()
	return lb.counter.heldModel[model]
}

type durableHoldSpec struct {
	level  string
	key    string
	period string
	model  string
	holdID string
}

// Release idempotently releases this reservation's in-flight budget holds.
func (r *Reservation) Release() {
	if r == nil {
		return
	}
	r.once.Do(func() {
		for _, h := range r.holds {
			h.lb.counter.mu.Lock()
			if !r.modelOnly {
				h.lb.counter.heldTotal -= h.amount
				if h.lb.counter.heldTotal < 1e-12 {
					h.lb.counter.heldTotal = 0
				}
			}
			if h.model != "" && h.lb.counter.heldModel != nil {
				h.lb.counter.heldModel[h.model] -= h.amount
				if h.lb.counter.heldModel[h.model] < 1e-12 {
					delete(h.lb.counter.heldModel, h.model)
				}
			}
			h.lb.counter.mu.Unlock()
		}
		if r.durable != nil {
			for _, dh := range r.durableHolds {
				r.durable.ReleaseHold("", dh.level, dh.key, dh.period, dh.model, dh.holdID)
			}
		}
	})
}

// CheckResult contains the result of a budget check.
type CheckResult struct {
	Allowed   bool
	Remaining float64  // Lowest remaining across all levels
	Warnings  []string // Levels that exceeded warn threshold
	BlockedBy string   // Level:key that blocked (empty if allowed)
	BlockMsg  string   // Human-readable block message

	// The level that blocked, as contract K1 names it ("org", "team:<id>",
	// "user:<id>", "key:<id>", "tag:<name>"), its period (daily, weekly,
	// monthly or total) and that period's start (UTC).
	BlockedLevel       string
	BlockedPeriod      string
	BlockedPeriodStart time.Time

	// OnEstimate reports a block by a limit with money left, which the call's
	// estimate would pass. Left is that money, -1 when it is not known.
	OnEstimate bool
	Left       float64

	// StoreUnavailable reports that the shared ledger could not be read and
	// at least one level was checked against this replica's local counter.
	// Ordinary requests proceed on that fallback; durable video fails closed.
	StoreUnavailable bool
}

// reached reports a block by a limit that is reached. A block on the estimate
// (onEstimate) does not replace it: a smaller call is refused too.
func (r *CheckResult) reached(onEstimate bool) bool {
	return onEstimate && !r.Allowed && !r.OnEstimate
}

// NewTracker creates a Tracker from config.
func NewTracker(cfg config.BudgetsConfig) *Tracker {
	t := &Tracker{
		warnThreshold: cfg.WarnThreshold,
		defaultPeriod: cfg.DefaultPeriod,
		teams:         make(map[string]*levelBudget),
		users:         make(map[string]*levelBudget),
		keys:          make(map[string]*levelBudget),
		tags:          make(map[string]*levelBudget),
	}

	if t.defaultPeriod == "" {
		t.defaultPeriod = "monthly"
	}
	if t.warnThreshold <= 0 || t.warnThreshold >= 1 {
		t.warnThreshold = 0.8
	}

	if cfg.Org != nil {
		t.org = newLevelBudget(*cfg.Org, t.defaultPeriod)
	}
	for name, lc := range cfg.Teams {
		t.teams[name] = newLevelBudget(lc, t.defaultPeriod)
	}
	for name, lc := range cfg.Users {
		t.users[name] = newLevelBudget(lc, t.defaultPeriod)
	}
	for name, lc := range cfg.Keys {
		t.keys[name] = newLevelBudget(lc, t.defaultPeriod)
	}
	for name, lc := range cfg.Tags {
		t.tags[name] = newLevelBudget(lc, t.defaultPeriod)
	}

	return t
}

func newLevelBudget(lc config.BudgetLevelConfig, defaultPeriod string) *levelBudget {
	period := lc.Period
	if period == "" {
		period = defaultPeriod
	}
	hard := true
	if lc.Hard != nil {
		hard = *lc.Hard
	}
	return &levelBudget{
		period:   period,
		limit:    lc.Limit,
		hard:     hard,
		perModel: perModelBy(NodeModel, lc.PerModel),
		counter: counter{
			modelSpend: make(map[string]float64),
			heldModel:  make(map[string]float64),
		},
	}
}

// ReserveBudget atomically checks all applicable budgets (including active
// in-flight holds) and, when allowed and estimatedCost > 0, reserves
// estimatedCost against every matching hard budget level so concurrent bursts
// cannot bypass hard caps. Callers must call Reservation.Release() on completion,
// cancellation, or error.
func (t *Tracker) ReserveBudget(team, user, keyName, model string, tags map[string]string, estimatedCost float64) (CheckResult, *Reservation) {
	return t.ReserveBudgetUsersRouted(context.Background(), team, []string{user}, keyName, model, "", tags, estimatedCost)
}

// ReserveBudgetUsersRouted is ReserveBudget for a request with several users,
// which a routing override may have sent to routed in place of requested, as in
// RecordSpendUsersRouted. The per-model limits of both names must have room.
// Each level holds the estimate once, under the model it will book the call
// under (bookingModel) unless a fallback serves it. In a shared ledger that
// model's limit is checked in one step with the hold; the other name's limit is
// only read, and the call's cost is never booked there. A hold in a shared ledger
// lives as long as the call under ctx may run (HoldTTL).
func (t *Tracker) ReserveBudgetUsersRouted(ctx context.Context, team string, users []string, keyName, requested, routed string, tags map[string]string, estimatedCost float64) (CheckResult, *Reservation) {
	callModels := distinctModels(requested, routed)
	invalidEstimate := math.IsNaN(estimatedCost) || math.IsInf(estimatedCost, 0) || estimatedCost < 0
	if invalidEstimate {
		estimatedCost = 0
	}
	now := time.Now().UTC()
	result := CheckResult{Allowed: true, Remaining: -1}

	type target struct {
		lb    *levelBudget
		level string
		key   string
	}
	var targets []target
	if t.org != nil {
		targets = append(targets, target{t.org, "org", "org"})
	}
	if team != "" {
		if lb, ok := t.teams[team]; ok {
			targets = append(targets, target{lb, "team", team})
		}
	}
	for _, user := range distinctUsers(users) {
		if lb, ok := t.users[user]; ok {
			targets = append(targets, target{lb, "user", user})
		}
	}
	if keyName != "" {
		if lb, ok := t.keys[keyName]; ok {
			targets = append(targets, target{lb, "key", keyName})
		}
	}
	if len(tags) > 0 {
		tagKeys := make([]string, 0, len(tags))
		for k, v := range tags {
			tagKeys = append(tagKeys, k+":"+v)
		}
		sort.Strings(tagKeys)
		for _, tag := range tagKeys {
			if lb, ok := t.tags[tag]; ok {
				targets = append(targets, target{lb, "tag", tag})
			}
		}
	}

	// Never skip hard budget holds on malformed (NaN/Inf/negative) estimates:
	// fail closed whenever any matching hard budget applies.
	if invalidEstimate {
		for _, tgt := range targets {
			hasLimit := tgt.lb.limit > 0 || slices.ContainsFunc(callModels, func(m string) bool { return tgt.lb.perModel[m] > 0 })
			if tgt.lb.hard && hasLimit {
				result.Allowed = false
				result.Remaining = 0
				result.BlockedBy = tgt.level + ":" + tgt.key
				result.BlockMsg = "budget check rejected: invalid cost estimate"
				result.setBlockedLevel(tgt.level, tgt.key, tgt.lb.period, now)
				return result, nil
			}
		}
	}

	t.reserveMu.Lock()
	defer t.reserveMu.Unlock()

	// Read durable ledger while holding reserveMu so concurrent callers on this
	// replica never evaluate against stale spend snapshots.
	type durableSnapshot struct {
		total  float64
		models map[string]float64
		ok     bool
	}
	snaps := make([]durableSnapshot, len(targets))
	if t.durable != nil {
		for i, tgt := range targets {
			k := tgt.key
			if tgt.level == "org" {
				k = ""
			}
			sh, sm, ok := t.durable.GetSpend("", "global_"+tgt.level, k, tgt.lb.period)
			snaps[i] = durableSnapshot{total: sh, models: sm, ok: ok}
		}
	}

	var holds []heldLevel
	for i, tgt := range targets {
		lb := tgt.lb
		total, modelSpend, unavailable := t.effectiveSpendFromSnapshot(lb, snaps[i].total, snaps[i].models, snaps[i].ok, now)
		if unavailable {
			result.StoreUnavailable = true
		}
		t.evaluateLevel(lb, tgt.level, tgt.key, callModels, now, total, modelSpend, estimatedCost, &result)
		if lb.hard {
			holds = append(holds, heldLevel{lb: lb, level: tgt.level, key: tgt.key, model: lb.bookingModel(requested, routed), amount: estimatedCost})
		}
	}

	if !result.Allowed || estimatedCost <= 0 || len(holds) == 0 {
		return result, nil
	}

	// If the durable backend supports atomic cross-replica holds, reserve in
	// Redis across all hard targets before accepting; roll back on any refusal.
	var durableHolder GlobalBudgetHoldBackend
	var durableHolds []durableHoldSpec
	if dh, ok := t.durable.(GlobalBudgetHoldBackend); ok {
		durableHolder = dh
		holdID := "bh-" + rand.Text() // no other gateway on this ledger may have it
		ttl := HoldTTL(ctx, t.maxCallTime)
		for _, h := range holds {
			k := h.key
			if h.level == "org" {
				k = ""
			}
			modelLimit := h.lb.perModel[h.model]
			if h.lb.limit <= 0 && modelLimit <= 0 {
				continue
			}
			_, allowed, ok := dh.ReserveHold("", "global_"+h.level, k, h.lb.period, h.model, holdID, estimatedCost, h.lb.limit, modelLimit, ttl, false)
			if !ok {
				result.StoreUnavailable = true
				continue
			}
			if !allowed {
				for _, placed := range durableHolds {
					dh.ReleaseHold("", placed.level, placed.key, placed.period, placed.model, placed.holdID)
				}
				result.Allowed = false
				result.Remaining = 0
				result.BlockedBy = h.level + ":" + h.key
				of := "" // with a limit for the model, the ledger does not say which one it was
				if modelLimit <= 0 {
					of = " of $" + formatUSD(h.lb.limit)
				}
				result.BlockMsg = "budget exceeded: " + h.level + " '" + h.key + "' concurrent multi-replica limit" + of + " reached"
				result.OnEstimate, result.Left = true, -1
				result.setBlockedLevel(h.level, h.key, h.lb.period, now)
				return result, nil
			}
			durableHolds = append(durableHolds, durableHoldSpec{
				level:  "global_" + h.level,
				key:    k,
				period: h.lb.period,
				model:  h.model,
				holdID: holdID,
			})
		}
	}

	// Atomically place the in-flight hold on every matching hard budget level.
	for _, h := range holds {
		h.lb.counter.mu.Lock()
		h.lb.counter.maybeReset(h.lb.period, now)
		h.lb.counter.heldTotal += estimatedCost
		if h.model != "" {
			if h.lb.counter.heldModel == nil {
				h.lb.counter.heldModel = make(map[string]float64)
			}
			h.lb.counter.heldModel[h.model] += estimatedCost
		}
		h.lb.counter.mu.Unlock()
	}

	return result, &Reservation{
		holds:        holds,
		durable:      durableHolder,
		durableHolds: durableHolds,
	}
}

// ReserveModelHoldUsers checks all matching budget levels for a fallback/hop
// model and places a per-model in-flight hold on hard levels that define a
// per-model limit for model, without double-counting the level's overall hold
// already taken when the request started. own are the reservations the request
// has: what they hold of model does not count against it, and only what
// estimatedCost adds to that is held. When less than estimatedCost is left of the
// limit and no other call holds any of it, the attempt passes and holds what is left:
// one call may take the spend past the limit, several at once may not.
func (t *Tracker) ReserveModelHoldUsers(team string, users []string, keyName, model string, tags map[string]string, estimatedCost float64, own []*Reservation) (CheckResult, *Reservation) {
	model = NodeModel(model)
	if math.IsNaN(estimatedCost) || math.IsInf(estimatedCost, 0) || estimatedCost < 0 {
		estimatedCost = 0
	}
	now := time.Now().UTC()
	result := CheckResult{Allowed: true, Remaining: -1}

	type target struct {
		lb    *levelBudget
		level string
		key   string
	}
	var targets []target
	if t.org != nil {
		targets = append(targets, target{t.org, "org", "org"})
	}
	if team != "" {
		if lb, ok := t.teams[team]; ok {
			targets = append(targets, target{lb, "team", team})
		}
	}
	for _, user := range distinctUsers(users) {
		if lb, ok := t.users[user]; ok {
			targets = append(targets, target{lb, "user", user})
		}
	}
	if keyName != "" {
		if lb, ok := t.keys[keyName]; ok {
			targets = append(targets, target{lb, "key", keyName})
		}
	}
	if len(tags) > 0 {
		tagKeys := make([]string, 0, len(tags))
		for k, v := range tags {
			tagKeys = append(tagKeys, k+":"+v)
		}
		sort.Strings(tagKeys)
		for _, tag := range tagKeys {
			if lb, ok := t.tags[tag]; ok {
				targets = append(targets, target{lb, "tag", tag})
			}
		}
	}

	t.reserveMu.Lock()
	defer t.reserveMu.Unlock()

	var holds []heldLevel
	for _, tgt := range targets {
		lb := tgt.lb
		var snapTotal float64
		var snapModels map[string]float64
		var snapOK bool
		if t.durable != nil {
			k := tgt.key
			if tgt.level == "org" {
				k = ""
			}
			snapTotal, snapModels, snapOK = t.durable.GetSpend("", "global_"+tgt.level, k, lb.period)
		}
		total, modelSpend, unavailable := t.effectiveSpendFromSnapshot(lb, snapTotal, snapModels, snapOK, now)
		if unavailable {
			result.StoreUnavailable = true
		}
		ownHeld := heldBy(own, lb, model)
		modelSpend[model] -= ownHeld
		// Check overall and already-spent per-model limits without re-adding
		// estimatedCost to the overall level hold (already held at request start).
		t.evaluateLevel(lb, tgt.level, tgt.key, distinctModels(model), now, total, modelSpend, 0, &result)
		if !result.Allowed {
			continue
		}
		if lb.hard && model != "" && estimatedCost > ownHeld {
			if modelLimit, ok := lb.perModel[model]; ok && modelLimit > 0 {
				amount := estimatedCost
				if modelSpend[model]+estimatedCost > modelLimit+1e-12 { // the sums round
					left := modelLimit - modelSpend[model]
					if left < 0 {
						left = 0
					}
					if lb.heldFor(model)-ownHeld > 1e-12 {
						result.Allowed = false
						result.Remaining = 0
						result.OnEstimate = true
						result.Left = left
						result.BlockedBy = tgt.level + ":" + tgt.key + ":" + model
						result.BlockMsg = fmt.Sprintf("budget exceeded: %s '%s' per-model budget of $%s for model '%s' would be exceeded by this request", tgt.level, tgt.key, formatUSD(modelLimit), model)
						result.setBlockedLevel(tgt.level, tgt.key, lb.period, now)
						continue
					}
					amount = left // no other call holds any of the limit
				}
				if amount > ownHeld {
					holds = append(holds, heldLevel{lb: lb, level: tgt.level, key: tgt.key, model: model, amount: amount - ownHeld})
				}
			}
		}
	}

	if !result.Allowed || estimatedCost <= 0 || len(holds) == 0 {
		return result, nil
	}

	for _, h := range holds {
		h.lb.counter.mu.Lock()
		h.lb.counter.maybeReset(h.lb.period, now)
		if h.lb.counter.heldModel == nil {
			h.lb.counter.heldModel = make(map[string]float64)
		}
		h.lb.counter.heldModel[model] += h.amount
		h.lb.counter.mu.Unlock()
	}

	return result, &Reservation{
		holds:     holds,
		modelOnly: true,
	}
}

// CheckBudget verifies all applicable budgets for a request.
func (t *Tracker) CheckBudget(team, user, keyName, model string, tags map[string]string) CheckResult {
	return t.CheckBudgetUsers(team, []string{user}, keyName, model, tags)
}

// CheckBudgetUsers is CheckBudget for a request with several users (the
// request's user and the key's owner): each user's budget applies.
func (t *Tracker) CheckBudgetUsers(team string, users []string, keyName, model string, tags map[string]string) CheckResult {
	now := time.Now().UTC()
	result := CheckResult{Allowed: true, Remaining: -1}

	// Check each level.
	t.checkLevel(t.org, "org", "org", model, now, &result)
	if team != "" {
		if lb, ok := t.teams[team]; ok {
			t.checkLevel(lb, "team", team, model, now, &result)
		}
	}
	for _, user := range distinctUsers(users) {
		if lb, ok := t.users[user]; ok {
			t.checkLevel(lb, "user", user, model, now, &result)
		}
	}
	if keyName != "" {
		if lb, ok := t.keys[keyName]; ok {
			t.checkLevel(lb, "key", keyName, model, now, &result)
		}
	}
	for k, v := range tags {
		tag := k + ":" + v
		if lb, ok := t.tags[tag]; ok {
			t.checkLevel(lb, "tag", tag, model, now, &result)
		}
	}

	return result
}

func (t *Tracker) checkLevel(lb *levelBudget, level, key, model string, now time.Time, result *CheckResult) {
	if lb == nil {
		return
	}

	// Check total budget including active in-flight holds. The shared ledger,
	// when attached, is read without holding the level lock; a failed read
	// falls back to the local counter.
	total, modelSpend, unavailable := t.effectiveSpend(lb, level, key, now)
	if unavailable {
		result.StoreUnavailable = true
	}
	t.evaluateLevel(lb, level, key, distinctModels(model), now, total, modelSpend, 0, result)
}

// evaluateLevel checks one level against its total limit once and against the
// limit of each of callModels (distinctModels).
func (t *Tracker) evaluateLevel(lb *levelBudget, level, key string, callModels []string, now time.Time, total float64, modelSpend map[string]float64, estimatedCost float64, result *CheckResult) {
	remaining := lb.limit - total
	if remaining < 0 {
		remaining = 0
	}

	// Track lowest remaining.
	if result.Remaining < 0 || remaining < result.Remaining {
		result.Remaining = remaining
	}

	// Check warning threshold.
	if lb.limit > 0 && total >= lb.limit*t.warnThreshold {
		result.Warnings = append(result.Warnings, level+":"+key)
	}

	// Check hard/soft cap on total (including estimatedCost for pre-flight holds).
	if lb.limit > 0 && (total >= lb.limit || (estimatedCost > 0 && total+estimatedCost > lb.limit)) {
		if lb.hard && !result.reached(total < lb.limit) {
			result.Allowed = false
			result.BlockedBy = level + ":" + key
			result.BlockMsg = "budget exceeded: " + level + " '" + key + "' has spent $" +
				formatUSD(total) + " of $" + formatUSD(lb.limit) + " " + lb.period + " limit"
			result.OnEstimate, result.Left = total < lb.limit, remaining
			result.setBlockedLevel(level, key, lb.period, now)
		}
	}

	// Check per-model budget.
	for _, cm := range callModels {
		if modelLimit, ok := lb.perModel[cm]; ok && modelLimit > 0 {
			spent := modelSpend[cm]
			modelRemaining := modelLimit - spent
			if modelRemaining < 0 {
				modelRemaining = 0
			}
			if modelRemaining < result.Remaining || result.Remaining < 0 {
				result.Remaining = modelRemaining
			}
			if (spent >= modelLimit || (estimatedCost > 0 && spent+estimatedCost > modelLimit)) && lb.hard && !result.reached(spent < modelLimit) {
				result.Allowed = false
				result.BlockedBy = level + ":" + key + ":model:" + cm
				result.BlockMsg = "budget exceeded: " + level + " '" + key + "' has spent $" +
					formatUSD(spent) + " of $" + formatUSD(modelLimit) + " " + lb.period + " limit on model '" + cm + "'"
				result.OnEstimate, result.Left = spent < modelLimit, modelRemaining
				result.setBlockedLevel(level, key, lb.period, now)
			}
			if spent >= modelLimit*t.warnThreshold {
				result.Warnings = append(result.Warnings, level+":"+key+":model:"+cm)
			}
		}
	}
}

// RecordSpend records actual cost against all applicable budgets.
func (t *Tracker) RecordSpend(team, user, keyName, model string, tags map[string]string, cost float64) {
	t.RecordSpendUsers(team, []string{user}, keyName, model, tags, cost)
}

// RecordSpendUsers is RecordSpend for a request with several users: each
// user's budget is charged once.
func (t *Tracker) RecordSpendUsers(team string, users []string, keyName, model string, tags map[string]string, cost float64) {
	t.RecordSpendUsersRouted(team, users, keyName, model, "", tags, cost)
}

// RecordSpendUsersRouted is RecordSpendUsers for a request a routing
// override sent to routed in place of requested, the model it named
// (OME-1005; routed is "" when no override renamed it). Each level books the
// per-model spend under bookingModel's choice for its per-model caps; the
// total is charged once either way.
func (t *Tracker) RecordSpendUsersRouted(team string, users []string, keyName, requested, routed string, tags map[string]string, cost float64) {
	if cost <= 0 {
		return
	}

	now := time.Now().UTC()
	t.eachRecorded(team, users, keyName, tags, func(lb *levelBudget, level, key string) {
		t.recordLevel(lb, level, key, lb.bookingModel(requested, routed), cost, now)
	})
}

// RecordLateSpend is RecordSpendUsersRouted for the call id, which waited for its cost.
// With again another gateway, or this one before, may have counted it: then only the
// shared ledger gets it, which counts it once. It reports false when that did not take it.
func (t *Tracker) RecordLateSpend(id string, again bool, team string, users []string, keyName, requested, routed string, tags map[string]string, cost float64) bool {
	now, all := time.Now().UTC(), true
	cost = models.SpendUSD(cost)
	late, shared := t.durable.(LateSpendBackend)
	t.eachRecorded(team, users, keyName, tags, func(lb *levelBudget, level, key string) {
		model := CanonicalModel(lb.bookingModel(requested, routed))
		if !again {
			lb.record(model, cost, now)
		}
		if shared && !late.RecordLateSpend(id, "", "global_"+level, key, lb.period, model, cost) {
			all = false
		}
	})
	return all
}

// eachRecorded calls record for each budget that counts such a call.
func (t *Tracker) eachRecorded(team string, users []string, keyName string, tags map[string]string, record func(lb *levelBudget, level, key string)) {
	if t.org != nil {
		record(t.org, "org", "")
	}
	if team != "" {
		if lb := t.teams[team]; lb != nil {
			record(lb, "team", team)
		}
	}
	for _, user := range distinctUsers(users) {
		if lb := t.users[user]; lb != nil {
			record(lb, "user", user)
		}
	}
	if keyName != "" {
		if lb := t.keys[keyName]; lb != nil {
			record(lb, "key", keyName)
		}
	}
	for k, v := range tags {
		tag := k + ":" + v
		if lb := t.tags[tag]; lb != nil {
			record(lb, "tag", tag)
		}
	}
}

// BookingModel is the model a budget level with the per-model caps perModel
// books a request's per-model spend under (OME-1005). A request a routing
// override sent to routed in place of requested is booked under routed, the
// model it spent on, whose cap it must count against; except at a level that
// caps requested and not routed, which keeps counting it under requested, so
// a cap on the name the caller asked for (a public name routed to a
// deployment name, say) still fills as it did before. With no override
// (routed "" or requested) it is requested.
func BookingModel(perModel map[string]float64, requested, routed string) string {
	return BookingModelWithProviders(perModel, requested, routed, nil)
}

// BookingModelWithProviders is BookingModel using CanonicalModelWithProviders
// so an organization's custom connection prefixes are stripped consistently
// from both per-model limits and model names.
func BookingModelWithProviders(perModel map[string]float64, requested, routed string, isProvider func(string) bool) string {
	reqC := CanonicalModelWithProviders(requested, isProvider)
	routC := CanonicalModelWithProviders(routed, isProvider)
	if routC == "" || routC == reqC {
		return reqC
	}
	pm := CanonicalPerModelWithProviders(perModel, isProvider)
	if pm[reqC] > 0 && pm[routC] <= 0 {
		return reqC
	}
	return routC
}

// bookingModel is the name (NodeModel) this level holds and books a request
// under (beside ReserveModelHoldUsers for a fallback or alias): BookingModel's
// choice over this level's NodeModel-keyed per-model caps. When both requested
// and routed are capped, routed wins regardless of how many path segments its
// name carries.
func (lb *levelBudget) bookingModel(requested, routed string) string {
	return BookingModel(lb.perModel, NodeModel(requested), NodeModel(routed))
}

func (t *Tracker) recordLevel(lb *levelBudget, level, key, model string, cost float64, now time.Time) {
	if lb == nil {
		return
	}
	model, cost = CanonicalModel(model), models.SpendUSD(cost)
	lb.record(model, cost, now)

	// Write through to the shared ledger outside the level lock. As with tenant
	// budgets, a write Redis refuses is not retried: the local counter keeps it
	// for fallback checks, and the ledger stays the authority while readable.
	if t.durable != nil {
		t.durable.RecordSpend("", "global_"+level, key, lb.period, model, cost)
	}
}

// record adds cost to this replica's own counter.
func (lb *levelBudget) record(model string, cost float64, now time.Time) {
	// The local counter always records this replica's spend, so checks have a
	// meaningful fallback whenever the shared ledger cannot be read.
	// Recorded as the shared ledger records it, so the replicas agree.
	lb.counter.mu.Lock()
	defer lb.counter.mu.Unlock()
	lb.counter.maybeReset(lb.period, now)
	lb.counter.totalSpend += cost
	lb.counter.requests++
	if model != "" {
		lb.counter.modelSpend[model] += cost
	}
}

// GetSpend returns the current spend for a specific level and key.
func (t *Tracker) GetSpend(level, key string) (total float64, perModel map[string]float64) {
	lb := t.lookupLevel(level, key)
	if lb == nil {
		return 0, nil
	}

	total, pm, _ := t.spend(lb, level, key, time.Now().UTC())
	return total, pm
}

func (t *Tracker) lookupLevel(level, key string) *levelBudget {
	switch level {
	case "org":
		return t.org
	case "team":
		return t.teams[key]
	case "user":
		return t.users[key]
	case "key":
		return t.keys[key]
	case "tag":
		return t.tags[key]
	}
	return nil
}

// maybeReset resets the counter if the current period has expired.
func (c *counter) maybeReset(period string, now time.Time) {
	start := PeriodStart(period, now)
	if start.After(c.periodStart) {
		c.totalSpend = 0
		c.modelSpend = make(map[string]float64)
		c.requests = 0
		c.doubts = Doubts{}
		c.periodStart = start
	}
}

// PeriodStart calculates the start of the current period.
func PeriodStart(period string, now time.Time) time.Time {
	switch period {
	case "daily":
		return time.Date(now.Year(), now.Month(), now.Day(), 0, 0, 0, 0, time.UTC)
	case "weekly":
		weekday := now.Weekday()
		offset := int(weekday) - int(time.Monday)
		if offset < 0 {
			offset += 7
		}
		d := now.AddDate(0, 0, -offset)
		return time.Date(d.Year(), d.Month(), d.Day(), 0, 0, 0, 0, time.UTC)
	case "monthly":
		return time.Date(now.Year(), now.Month(), 1, 0, 0, 0, 0, time.UTC)
	case "total":
		return time.Time{}
	default:
		return time.Date(now.Year(), now.Month(), 1, 0, 0, 0, 0, time.UTC)
	}
}

func formatUSD(v float64) string {
	return strconv.FormatFloat(v, 'f', 2, 64)
}

// knownModelProviders lists routing provider prefixes stripped by CanonicalModel.
// Model-family namespaces (such as "meta-llama" or "qwen") are intentionally
// absent so two-slash model names like "openrouter/meta-llama/llama-3" normalize
// to "meta-llama/llama-3" and match per-model limits consistently.
var knownModelProviders = map[string]struct{}{
	"anthropic":        {},
	"anyscale":         {},
	"aws":              {},
	"azure":            {},
	"azure_openai":     {},
	"bedrock":          {},
	"bedrock_converse": {},
	"cerebras":         {},
	"cloudflare":       {},
	"cohere":           {},
	"dashscope":        {},
	"deepinfra":        {},
	"deepseek":         {},
	"fireworks":        {},
	"fireworks_ai":     {},
	"gcp":              {},
	"gemini":           {},
	"google":           {},
	"groq":             {},
	"huggingface":      {},
	"mistral":          {},
	"moonshot":         {},
	"nebius":           {},
	"novita":           {},
	"nvidia":           {},
	"ollama":           {},
	"openai":           {},
	"openrouter":       {},
	"perplexity":       {},
	"replicate":        {},
	"sambanova":        {},
	"together":         {},
	"together_ai":      {},
	"vertex":           {},
	"vertex_ai":        {},
	"vllm":             {},
	"xai":              {},
}

// IsKnownModelProvider reports whether prefix is a built-in provider prefix
// already stripped by CanonicalModel.
func IsKnownModelProvider(prefix string) bool {
	_, ok := knownModelProviders[strings.ToLower(prefix)]
	return ok
}

// CanonicalModel strips leading known provider prefixes ("openai/gpt-4o" ->
// "gpt-4o", "openrouter/meta-llama/llama-3" -> "meta-llama/llama-3") so
// provider-prefixed and canonical model names share one per-model limit.
func CanonicalModel(model string) string {
	return CanonicalModelWithProviders(model, nil)
}

// CanonicalModelWithProviders strips leading provider prefixes matching either
// isProvider (when non-nil, for an organization's own configured connections)
// or knownModelProviders, preserving Bedrock ARNs verbatim.
//
// Model-family namespaces (such as "meta-llama" or "qwen") are stripped only
// when matched by isProvider, keeping distinct makers' models separate unless
// the organization configured a connection by that name. Checking both sets in
// one loop keeps normalization idempotent even when a custom connection shares
// a maker name.
func CanonicalModelWithProviders(model string, isProvider func(string) bool) string {
	// Preserve Bedrock ARNs ("bedrock/arn:..." / "arn:...") verbatim so
	// multiple slashes in ARNs are never stripped across repeated calls.
	if strings.Contains(model, "arn:") {
		return model
	}
	for {
		idx := strings.IndexByte(model, '/')
		if idx <= 0 {
			return model
		}
		prefix := model[:idx]
		if _, ok := knownModelProviders[strings.ToLower(prefix)]; ok {
			model = model[idx+1:]
			continue
		}
		if isProvider != nil && isProvider(prefix) {
			model = model[idx+1:]
			continue
		}
		return model
	}
}

// NodeModel is the name the node's own budgets (budgets: in the config file)
// keep a model under: the last part of its id, so that a limit, a call and a
// recorded spend meet however much of the path each of them gives. Bedrock ARNs
// stay whole.
func NodeModel(model string) string {
	if strings.Contains(model, "arn:") {
		return model
	}
	return model[strings.LastIndex(model, "/")+1:]
}

// byNodeModel adds up spend per model by NodeModel.
func byNodeModel(spend map[string]float64) map[string]float64 {
	out := make(map[string]float64, len(spend))
	for m, s := range spend {
		out[NodeModel(m)] += s
	}
	return out
}

// distinctModels are the distinct node names (NodeModel) a call goes by.
func distinctModels(names ...string) []string {
	var out []string
	for _, name := range names {
		if cm := NodeModel(name); cm != "" && !slices.Contains(out, cm) {
			out = append(out, cm)
		}
	}
	return out
}

// CanonicalPerModel returns a copy of per-model limits keyed by canonical model
// id, keeping the lower positive limit when multiple keys collapse to one id.
func CanonicalPerModel(in map[string]float64) map[string]float64 {
	return perModelBy(CanonicalModel, in)
}

// CanonicalPerModelWithProviders returns a copy of per-model limits keyed by
// CanonicalModelWithProviders, keeping the lower positive limit when multiple
// keys collapse to one id.
func CanonicalPerModelWithProviders(in map[string]float64, isProvider func(string) bool) map[string]float64 {
	return perModelBy(func(m string) string {
		return CanonicalModelWithProviders(m, isProvider)
	}, in)
}

func perModelBy(name func(string) string, in map[string]float64) map[string]float64 {
	out := make(map[string]float64, len(in))
	for m, v := range in {
		c := name(m)
		if cur, ok := out[c]; ok && cur > 0 && (v <= 0 || cur <= v) {
			continue
		}
		out[c] = v
	}
	return out
}

// CanonicalPeriod maps recognized period names to themselves and unknown/empty
// names to "monthly".
func CanonicalPeriod(p string) string {
	switch p {
	case "daily", "weekly", "monthly", "total":
		return p
	}
	return "monthly"
}

var (
	warnedPeriods      sync.Map
	warnedPeriodsCount atomic.Int64
)

const (
	maxWarnedPeriods   = 64
	maxLoggedPeriodLen = 64
)

var unknownPeriodObserver atomic.Pointer[func(level string)]

// SetUnknownPeriodObserver registers fn to be called with the scope level each
// time an unrecognised period name is resolved. A nil fn removes it.
func SetUnknownPeriodObserver(fn func(level string)) {
	if fn == nil {
		unknownPeriodObserver.Store(nil)
		return
	}
	unknownPeriodObserver.Store(&fn)
}

// NoteUnknownPeriod reports a non-empty period name that CanonicalPeriod does
// not recognise.
func NoteUnknownPeriod(period, level string) {
	if period == "" || CanonicalPeriod(period) == period {
		return
	}
	if fn := unknownPeriodObserver.Load(); fn != nil {
		(*fn)(level)
	}
	if _, seen := warnedPeriods.Load(period); seen || warnedPeriodsCount.Load() >= maxWarnedPeriods {
		return
	}
	if _, seen := warnedPeriods.LoadOrStore(period, struct{}{}); seen {
		return
	}
	warnedPeriodsCount.Add(1)
	name := period
	if len(name) > maxLoggedPeriodLen {
		name = name[:maxLoggedPeriodLen]
	}
	slog.Warn("budget: unrecognised period treated as monthly", "period", name, "level", level)
}
