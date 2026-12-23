package alerting

import (
	"testing"
	"time"
)

// clock makes the rules count by a time the test sets.
type clock struct{ t time.Time }

func (c *clock) drive(rules ...*Rule) {
	c.t = time.Now()
	for _, r := range rules {
		r.counter.now = func() time.Time { return c.t }
		r.counter.lastTick, r.counter.since = c.t, c.t
	}
}

// The counter forgot what it counted after a pause: its clock moved by one
// window for each call, and each call emptied it again.
func TestWindowCounter_CountsAfterAPauseOfManyWindows(t *testing.T) {
	for _, windows := range []time.Duration{1, 2, 100, 100_000} {
		r := NewRule("errors", "error_count", ">=", 5, time.Minute, 0, nil)
		c := &clock{}
		c.drive(r)
		r.counter.Record(3)
		c.t = c.t.Add(windows * time.Minute)
		for i := 1; i <= 5; i++ {
			r.counter.Record(1)
			if got := r.counter.Sum(); got != float64(i) {
				t.Fatalf("after a pause of %d windows, %d failures count as %v", windows, i, got)
			}
		}
		// What was counted after the pause still leaves the window in time.
		c.t = c.t.Add(time.Minute + time.Second)
		if got := r.counter.Sum(); got != 0 {
			t.Fatalf("a window later the count is %v, want 0", got)
		}
	}
}

func TestQuietRules(t *testing.T) {
	tests := []struct {
		metric, condition string
		threshold         float64
		quiet             bool
	}{
		{"request_count", "<", 1, true},
		{"request_count", "<=", 0, true},
		{"request_count", "==", 0, true},
		{"cost_total", "<", 5, true},
		{"request_count", "<", 0, false}, // never true
		{"request_count", "==", 3, false},
		{"request_count", ">=", 0, false},
		{"error_count", ">=", 5, false},
		{"latency_avg", "<", 100, false}, // no request, no latency
	}
	for _, tt := range tests {
		if got := QuietCondition(tt.metric, tt.condition, tt.threshold); got != tt.quiet {
			t.Errorf("%s %s %v: quiet = %v, want %v", tt.metric, tt.condition, tt.threshold, got, tt.quiet)
		}
	}
}

func TestEvaluateQuiet(t *testing.T) {
	ch := &captureChannel{}
	few := NewRule("too few", "request_count", "<", 3, time.Minute, time.Hour, []string{"c"})
	many := NewRule("many", "request_count", ">=", 1, time.Minute, 0, []string{"c"})
	c := &clock{}
	c.drive(few, many)
	m := NewManagerWithChannels([]*Rule{few, many}, map[string]Channel{"c": ch})
	fired := func(evaluate func(*Sender)) (names []string) {
		t.Helper()
		before := len(ch.Alerts())
		s := NewSender()
		evaluate(s)
		if unsent := finish(t, s, 5*time.Second); unsent != 0 {
			t.Fatalf("%d alerts not sent", unsent)
		}
		for _, a := range ch.Alerts()[before:] {
			names = append(names, a.Name)
		}
		return names
	}
	quiet := func(s *Sender) { s.EvaluateQuiet("o", m) }

	m.Record("request_count", 1)
	if got := fired(func(s *Sender) { s.Evaluate("o", m) }); len(got) != 1 || got[0] != "many" {
		t.Fatalf("the first request fired %v, want only [many]: the window of \"too few\" has just begun", got)
	}
	c.t = c.t.Add(59 * time.Second)
	if got := fired(quiet); len(got) != 0 {
		t.Fatalf("fired %v before a whole window was counted", got)
	}
	c.t = c.t.Add(time.Second)
	if got := fired(quiet); len(got) != 1 || got[0] != "too few" {
		t.Fatalf("fired %v after a whole window, want [too few]", got)
	}
	if got := fired(quiet); len(got) != 0 {
		t.Fatalf("fired %v inside the cooldown", got)
	}
}
