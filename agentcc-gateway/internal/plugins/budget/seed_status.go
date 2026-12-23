package budget

import (
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/metrics"
)

// spendSeedStatus is the start-up spend seed hold as operators see it
// (OME-1159): since when RequireSpendSeed has held the blocking budgets, the
// reason class of the seed's last failure and the failures counted by reason.
// It reports the hold; it never lifts or places one (seedHold does).
type spendSeedStatus struct {
	mu       sync.Mutex
	since    time.Time // zero while not held
	reason   string    // the last failure's reason class; "" before one
	failures map[string]int64
}

func (s *spendSeedStatus) held(now time.Time) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.since.IsZero() {
		s.since = now
	}
}

// retry is held for another period: what failed before is over.
func (s *spendSeedStatus) retry(now time.Time) {
	s.held(now)
	s.mu.Lock()
	defer s.mu.Unlock()
	s.reason = ""
}

func (s *spendSeedStatus) lifted() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.since, s.reason = time.Time{}, ""
}

// NoteSpendSeedFailure records a failed spend seed attempt by its reason
// class, a value-free name ("summary timeout", "summary too large",
// "control-plane auth refused", "control plane unreachable", "bad
// response"): SpendSeedHold reports it and SpendSeedMetrics counts it. It
// never changes the hold.
func (p *Plugin) NoteSpendSeedFailure(reason string) {
	s := &p.seedStatus
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.failures == nil {
		s.failures = map[string]int64{}
	}
	s.failures[reason]++
	s.reason = reason
}

// SpendSeedHold reports whether the start-up spend seed holds blocking
// budgets (they answer 503 budget_state_unavailable) and the reason class of
// its last failure ("" while it has not failed yet). When only some periods
// are still held, the reason names them: "summary timeout (daily budgets)".
func (p *Plugin) SpendSeedHold() (held bool, reason string) {
	hold := p.seedHold.Load()
	if !hold.active() {
		return false, ""
	}
	p.seedStatus.mu.Lock()
	defer p.seedStatus.mu.Unlock()
	reason = p.seedStatus.reason
	if reason != "" && len(hold.left) > 0 {
		reason += " (" + strings.Join(hold.left, ", ") + " budgets)"
	}
	return true, reason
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
// agentcc_budget_held_seconds, how long the blocking budgets have been held
// (0 when not held), and agentcc_budget_late_held_orgs, the orgs still held
// after the seed because their config had not arrived (HoldLateOrg).
func (p *Plugin) SpendSeedMetrics() []metrics.Family {
	s := &p.seedStatus
	s.mu.Lock()
	var heldFor float64
	if !s.since.IsZero() && p.seedHold.Load().active() {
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
