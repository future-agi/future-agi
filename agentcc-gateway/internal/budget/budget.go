package budget

import (
	"github.com/futureagi/agentcc-gateway/internal/models"
	"log/slog"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// Tracker manages hierarchical budget tracking across org, team, user, key, and tag levels.
// Thread-safe: each budget level has its own mutex.
type Tracker struct {
	durable       GlobalBudgetBackend
	warnThreshold float64
	defaultPeriod string

	org   *levelBudget
	teams map[string]*levelBudget
	users map[string]*levelBudget
	keys  map[string]*levelBudget
	tags  map[string]*levelBudget
}

// levelBudget pairs a budget configuration with a runtime counter.
type levelBudget struct {
	period   string
	limit    float64
	hard     bool
	perModel map[string]float64
	counter  counter
}

// counter tracks spend within a period. Protected by its own mutex.
type counter struct {
	mu          sync.Mutex
	totalSpend  float64
	modelSpend  map[string]float64
	periodStart time.Time
	requests    int64
}

// CheckResult contains the result of a budget check.
type CheckResult struct {
	Allowed   bool
	Remaining float64  // Lowest remaining across all levels
	Warnings  []string // Levels that exceeded warn threshold
	BlockedBy string   // Level:key that blocked (empty if allowed)
	BlockMsg  string   // Human-readable block message
	// StoreUnavailable reports that the shared ledger could not be read and
	// at least one level was checked against this replica's local counter.
	// Ordinary requests proceed on that fallback; durable video fails closed.
	StoreUnavailable bool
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
	perModel := CanonicalPerModel(lc.PerModel)
	return &levelBudget{
		period:   period,
		limit:    lc.Limit,
		hard:     hard,
		perModel: perModel,
		counter: counter{
			modelSpend: make(map[string]float64),
		},
	}
}

// CanonicalModel is the model id the router resolves: a "provider/model"
// spelling is reduced to the bare "model". It applies the same rule as
// providers.ResolveModelName, which this package cannot import.
func CanonicalModel(model string) string {
	if idx := strings.Index(model, "/"); idx > 0 {
		return model[idx+1:]
	}
	return model
}

// CanonicalPerModel returns a copy of per-model limits keyed by canonical model
// id, so a configured "openai/gpt-4o" limits requests for "gpt-4o" and
// "openai/gpt-4o" alike. When several configured keys share one canonical id,
// the lower positive limit is kept (the stricter one); zero means no limit.
func CanonicalPerModel(in map[string]float64) map[string]float64 {
	out := make(map[string]float64, len(in))
	for m, v := range in {
		c := CanonicalModel(m)
		if cur, ok := out[c]; ok && cur > 0 && (v <= 0 || cur <= v) {
			continue
		}
		out[c] = v
	}
	return out
}

// CheckBudget verifies all applicable budgets for a request.
func (t *Tracker) CheckBudget(team, user, keyName, model string, tags map[string]string) CheckResult {
	now := time.Now().UTC()
	result := CheckResult{Allowed: true, Remaining: -1}

	// Check each level.
	t.checkLevel(t.org, "org", "org", model, now, &result)
	if team != "" {
		if lb, ok := t.teams[team]; ok {
			t.checkLevel(lb, "team", team, model, now, &result)
		}
	}
	if user != "" {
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

	// Check total budget. The shared ledger, when attached, is read without
	// holding the level lock; a failed read falls back to the local counter.
	total, modelSpend, unavailable := t.spend(lb, level, key, now)
	if unavailable {
		result.StoreUnavailable = true
	}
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

	// Check hard/soft cap on total.
	if lb.limit > 0 && total >= lb.limit {
		if lb.hard {
			result.Allowed = false
			result.BlockedBy = level + ":" + key
			result.BlockMsg = "budget exceeded: " + level + " '" + key + "' has spent $" +
				formatUSD(total) + " of $" + formatUSD(lb.limit) + " " + lb.period + " limit"
		}
	}

	// Check per-model budget.
	if model != "" {
		if modelLimit, ok := lb.perModel[model]; ok && modelLimit > 0 {
			spent := modelSpend[model]
			modelRemaining := modelLimit - spent
			if modelRemaining < 0 {
				modelRemaining = 0
			}
			if modelRemaining < result.Remaining || result.Remaining < 0 {
				result.Remaining = modelRemaining
			}
			if spent >= modelLimit && lb.hard {
				result.Allowed = false
				result.BlockedBy = level + ":" + key + ":model:" + model
				result.BlockMsg = "budget exceeded: " + level + " '" + key + "' has spent $" +
					formatUSD(spent) + " of $" + formatUSD(modelLimit) + " " + lb.period + " limit on model '" + model + "'"
			}
			if spent >= modelLimit*t.warnThreshold {
				result.Warnings = append(result.Warnings, level+":"+key+":model:"+model)
			}
		}
	}
}

// RecordSpend records actual cost against all applicable budgets.
func (t *Tracker) RecordSpend(team, user, keyName, model string, tags map[string]string, cost float64) {
	if cost <= 0 {
		return
	}

	now := time.Now().UTC()

	t.recordLevel(t.org, "org", "", model, cost, now)
	if team != "" {
		if lb, ok := t.teams[team]; ok {
			t.recordLevel(lb, "team", team, model, cost, now)
		}
	}
	if user != "" {
		if lb, ok := t.users[user]; ok {
			t.recordLevel(lb, "user", user, model, cost, now)
		}
	}
	if keyName != "" {
		if lb, ok := t.keys[keyName]; ok {
			t.recordLevel(lb, "key", keyName, model, cost, now)
		}
	}
	for k, v := range tags {
		tag := k + ":" + v
		if lb, ok := t.tags[tag]; ok {
			t.recordLevel(lb, "tag", tag, model, cost, now)
		}
	}
}

func (t *Tracker) recordLevel(lb *levelBudget, level, key, model string, cost float64, now time.Time) {
	if lb == nil {
		return
	}

	// The local counter always records this replica's spend, so checks have a
	// meaningful fallback whenever the shared ledger cannot be read.
	// Recorded as the shared ledger records it, so the replicas agree.
	cost = models.SpendUSD(cost)
	lb.counter.mu.Lock()
	lb.counter.maybeReset(lb.period, now)
	lb.counter.totalSpend += cost
	lb.counter.requests++
	if model != "" {
		lb.counter.modelSpend[model] += cost
	}
	lb.counter.mu.Unlock()

	// Write through to the shared ledger outside the level lock. As with tenant
	// budgets, a write Redis refuses is not retried: the local counter keeps it
	// for fallback checks, and the ledger stays the authority while readable.
	if t.durable != nil {
		t.durable.RecordSpend("", "global_"+level, key, lb.period, model, cost)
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

// CanonicalPeriod returns the period a configured name is tracked as in the
// shared ledger. "" and unrecognised names are monthly, exactly as PeriodStart
// treats them.
func CanonicalPeriod(p string) string {
	switch p {
	case "daily", "weekly", "monthly", "total":
		return p
	}
	return "monthly"
}

// warnedPeriods holds each unrecognised period name already logged. Period
// names come from configuration, so at most maxWarnedPeriods distinct names are
// remembered and each logged name is cut to maxLoggedPeriodLen bytes.
var (
	warnedPeriods      sync.Map
	warnedPeriodsCount atomic.Int64
)

const (
	maxWarnedPeriods   = 64
	maxLoggedPeriodLen = 64
)

// unknownPeriodObserver is called for every use of an unrecognised name.
var unknownPeriodObserver atomic.Pointer[func(level string)]

// SetUnknownPeriodObserver registers fn to be called, with the scope level,
// each time an unrecognised period name is resolved. A nil fn removes it.
func SetUnknownPeriodObserver(fn func(level string)) {
	if fn == nil {
		unknownPeriodObserver.Store(nil)
		return
	}
	unknownPeriodObserver.Store(&fn)
}

// NoteUnknownPeriod reports a non-empty period name that CanonicalPeriod does
// not recognise. The observer sees every use; the warning is logged once per
// distinct name and carries only the name and the scope level.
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

func formatUSD(v float64) string {
	return strconv.FormatFloat(v, 'f', 2, 64)
}
