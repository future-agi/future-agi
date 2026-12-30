package alerting

import (
	"context"
	"encoding/json"
	"errors"
	"strconv"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// attempts numbers the reports of all tallies. A rule's last firing outlives its
// tally, so a new tally must not use a number again: see
// redisstate.AlertReport.Attempt.
var attempts atomic.Int64

// tally is what this gateway counted for a quiet rule and has not yet reported to
// the counts that all gateways share.
type tally struct {
	mu      sync.Mutex
	step    time.Duration
	begun   time.Time
	attempt int64
	counts  map[int64]counted // by the step since begun
}

type counted struct {
	at       time.Time // of the last request in the step
	value    float64
	requests int64
}

func newTally(window time.Duration) *tally {
	return &tally{step: redisstate.AlertStep(window), begun: time.Now(), attempt: attempts.Add(1), counts: map[int64]counted{}}
}

// add counts one request that ended; value is 0 when the rule does not count it.
func (t *tally) add(value float64) {
	t.mu.Lock()
	defer t.mu.Unlock()
	now := time.Now()
	step := int64(now.Sub(t.begun) / t.step)
	c := t.counts[step]
	t.counts[step] = counted{at: now, value: c.value + value, requests: c.requests + 1}
}

func (t *tally) take() (taken map[int64]counted, attempt int64) {
	t.mu.Lock()
	defer t.mu.Unlock()
	taken, t.counts = t.counts, map[int64]counted{}
	return taken, t.attempt
}

func (t *tally) answered() {
	t.mu.Lock()
	defer t.mu.Unlock()
	t.attempt = attempts.Add(1)
}

// putBack keeps what could not be reported for the next report, as long as it is
// of use.
func (t *tally) putBack(taken map[int64]counted, keep time.Duration) {
	t.mu.Lock()
	defer t.mu.Unlock()
	for step, c := range taken {
		if time.Since(c.at) > keep {
			continue
		}
		if n, ok := t.counts[step]; ok {
			c = counted{at: n.at, value: c.value + n.value, requests: c.requests + n.requests}
		}
		t.counts[step] = c
	}
}

// ShareCounts makes r, when it is a rule for too little traffic, count for all
// gateways together: only Sender.ReportShared checks it from then on. Returns r.
func (r *Rule) ShareCounts() *Rule {
	if r.quiet() && r.shared == nil {
		r.shared = newTally(r.Window)
	}
	return r
}

// ShareCounts is Rule.ShareCounts for all rules. Call it before the first request.
func (m *Manager) ShareCounts() {
	for _, r := range m.rules {
		r.ShareCounts()
	}
}

// SharedReport is one report of an owner's rules.
type SharedReport struct {
	Owner          string // the org, or "" for the operator's rules
	Active         bool   // a request was in progress since the last report
	Check, Leaving bool   // see redisstate.AlertReport
}

// ReportShared reports what m's shared rules counted, and sends the alerts of
// those that are due and that no other gateway sends. What could not be reported
// is reported the next time.
func (s *Sender) ReportShared(ctx context.Context, counts *redisstate.AlertCounts, m *Manager, rep SharedReport) error {
	var failed error
	names := map[string]int{}
	for _, r := range m.rules {
		id := r.Name + "\x00" + strconv.Itoa(names[r.Name])
		names[r.Name]++
		if r.shared == nil {
			continue
		}
		counting, err := json.Marshal([]any{r.Metric, r.Window, r.Filter})
		if err != nil {
			failed = errors.Join(failed, err)
			continue
		}
		taken, attempt := r.shared.take()
		report := redisstate.AlertReport{
			Org: rep.Owner, Rule: id, Counted: string(counting),
			Condition: r.Condition, Threshold: r.Threshold,
			Window: r.Window, Cooldown: r.pauseCooldown(),
			Counting: time.Since(r.shared.begun), Active: rep.Active, Attempt: attempt,
			Check: rep.Check, Leaving: rep.Leaving,
		}
		for _, c := range taken {
			report.New = append(report.New, redisstate.AlertCount{Age: time.Since(c.at), Value: c.value, Requests: c.requests})
		}
		value, due, err := counts.Report(ctx, report)
		if err != nil {
			r.shared.putBack(taken, counts.Keep(r.Window))
			failed = errors.Join(failed, err)
			continue
		}
		r.shared.answered()
		if !due {
			continue
		}
		if !s.admit(rep.Owner, r.Name, m.sends(r)) {
			failed = errors.Join(failed, counts.Release(ctx, report))
			continue
		}
		for _, d := range m.deliveries(r, value, time.Now()) {
			go s.send(rep.Owner, d)
		}
	}
	return failed
}
