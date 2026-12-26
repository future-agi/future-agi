package budget

import (
	"maps"
	"slices"
	"sort"
	"strings"
	"sync"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/metrics"
)

// spendSeedStatus is the start-up spend seed hold as operators see it: since
// when RequireSpendSeed has held blocking budgets, the reason class of each
// period's last failure and the failures counted by reason.
// It reports the hold; it never lifts or places one (seedHold does).
type spendSeedStatus struct {
	mu       sync.Mutex
	since    time.Time         // zero while not held
	reasons  map[string]string // by period: the last failure's reason class
	failures map[string]int64
}

// observe notes whether blocking budgets are held at now.
func (s *spendSeedStatus) observe(held bool, now time.Time) {
	s.mu.Lock()
	defer s.mu.Unlock()
	switch {
	case !held:
		s.since = time.Time{}
	case s.since.IsZero():
		s.since = now
	}
}

// over forgets why the period could not be read, once it is.
func (s *spendSeedStatus) over(period string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	delete(s.reasons, period)
}

// NoteSpendSeedFailure records a failed attempt to read a period's spend by its
// reason class, a value-free name ("summary timeout", "summary too large",
// "control-plane auth refused", "control plane unreachable", "summary of
// another period", "request logs being delivered", "bad response"):
// SpendSeedHold reports it and SpendSeedMetrics counts it. It never changes
// the hold.
func (p *Plugin) NoteSpendSeedFailure(period, reason string) {
	s := &p.seedStatus
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.failures == nil {
		s.failures, s.reasons = map[string]int64{}, map[string]string{}
	}
	s.failures[reason]++
	s.reasons[budgetpkg.CanonicalPeriod(period)] = reason
}

// heldNow lists the periods whose spend a call can be held for. A period that
// only budgets that warn or throttle count over is read too, but no call waits
// for it, so it is not listed. Until the settings of every org are here, one of
// them may have a blocking budget of the default period.
func (p *Plugin) heldNow() []string {
	h := p.seedHold.Load()
	periods := p.heldSeedPeriods(h)
	if def := budgetpkg.CanonicalPeriod(p.seedPeriod()); h.unread("", def) && p.tenantStore != nil && !p.tenantStore.OrgConfigsLoaded() && !slices.Contains(periods, def) {
		periods = append(periods, def)
	}
	p.seedStatus.observe(len(periods) > 0, time.Now())
	return periods
}

// SpendSeedHolds reports whether a call can be held for want of this period's
// spend.
func (p *Plugin) SpendSeedHolds(period string) bool {
	return slices.Contains(p.heldNow(), budgetpkg.CanonicalPeriod(period))
}

// SpendSeedHold reports whether the start-up spend seed holds blocking
// budgets (they answer 503 budget_state_unavailable) and the reason class of
// its last failure ("" while it has not failed yet). Once a period is read, the
// reason names those that are still held: "summary timeout (daily budgets)".
func (p *Plugin) SpendSeedHold() (held bool, reason string) {
	periods := p.heldNow()
	if len(periods) == 0 {
		return false, ""
	}
	p.seedStatus.mu.Lock()
	defer p.seedStatus.mu.Unlock()
	failing := map[string][]string{} // reason -> periods
	for _, period := range periods {
		if why := p.seedStatus.reasons[period]; why != "" {
			failing[why] = append(failing[why], period)
		}
	}
	h := p.seedHold.Load()
	if len(failing) == 1 && (h == nil || !h.any.Load()) {
		return true, slices.Collect(maps.Keys(failing))[0]
	}
	var out []string
	for _, why := range slices.Sorted(maps.Keys(failing)) {
		out = append(out, why+" ("+strings.Join(failing[why], ", ")+" budgets)")
	}
	return true, strings.Join(out, ", ")
}

// HoldSummary is the one line /readyz and /-/health show for a hold
// (SpendSeedHold): "" when not held.
func HoldSummary(held bool, reason string) string {
	switch {
	case !held:
		return ""
	case reason == "":
		return "budgets held: spend seed pending"
	default:
		return "budgets held: spend seed failing: " + reason
	}
}

// SpendSeedMetrics is the metrics registry's collector for the hold:
// agentcc_budget_spend_seed_failures_total by reason,
// agentcc_budget_spend_seeded (1 when seeded, 0 while held/unseeded),
// agentcc_budget_held_seconds, how long the blocking budgets have been held
// (0 when not held), and agentcc_budget_late_held_orgs, the orgs still held
// after the seed because their config had not arrived (HoldLateOrg).
func (p *Plugin) SpendSeedMetrics() []metrics.Family {
	held := len(p.heldNow()) > 0
	var seeded float64 = 1
	if held {
		seeded = 0
	}
	s := &p.seedStatus
	s.mu.Lock()
	var heldFor float64
	if held && !s.since.IsZero() {
		heldFor = time.Since(s.since).Seconds()
	}
	failures := metrics.Family{
		Name: "agentcc_budget_spend_seed_failures_total",
		Help: "Failed start-up spend seed attempts by reason; while it fails, blocking budgets answer 503 budget_state_unavailable",
		Type: "counter",
	}
	for reason, n := range s.failures {
		failures.Samples = append(failures.Samples, metrics.Sample{Labels: map[string]string{"reason": metricReason(reason)}, Value: float64(n)})
	}
	s.mu.Unlock()
	sort.Slice(failures.Samples, func(i, j int) bool {
		return failures.Samples[i].Labels["reason"] < failures.Samples[j].Labels["reason"]
	})
	var lateHeld float64
	p.lateOrgs.Range(func(_, _ any) bool {
		lateHeld++
		return true
	})
	return []metrics.Family{failures, {
		Name:    "agentcc_budget_spend_seeded",
		Help:    "Whether the start-up spend seed has completed for blocking budgets (1 = seeded, 0 = held/unseeded)",
		Type:    "gauge",
		Samples: []metrics.Sample{{Value: seeded}},
	}, {
		Name:    "agentcc_budget_held_seconds",
		Help:    "Seconds the start-up spend seed has held the blocking budgets (503 budget_state_unavailable); 0 when not held",
		Type:    "gauge",
		Samples: []metrics.Sample{{Value: heldFor}},
	}, {
		Name:    "agentcc_budget_late_held_orgs",
		Help:    "Orgs whose blocking budgets the spend seed still holds (503 budget_state_unavailable) because their config arrived after the summary was seeded",
		Type:    "gauge",
		Samples: []metrics.Sample{{Value: lateHeld}},
	}}
}

// metricReason is a reason class as a label value: "summary timeout" ->
// "summary_timeout", "control-plane auth refused" -> "control_plane_auth_refused".
func metricReason(reason string) string {
	return strings.NewReplacer(" ", "_", "-", "_").Replace(reason)
}
