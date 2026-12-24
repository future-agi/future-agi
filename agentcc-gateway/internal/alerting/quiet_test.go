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

// A rule without a cooldown is limited by the requests that fire it, and a pause
// has none.
func TestEvaluateQuiet_WithoutACooldownOncePerWindow(t *testing.T) {
	ch := &captureChannel{}
	r := NewRule("no traffic", "request_count", "<", 1, 50*time.Millisecond, 0, []string{"c"})
	m := NewManagerWithChannels([]*Rule{r}, map[string]Channel{"c": ch})
	s := NewSender()
	started := time.Now()
	for time.Since(started) < 300*time.Millisecond {
		s.EvaluateQuiet("o", m)
		time.Sleep(time.Millisecond)
	}
	windows := int(time.Since(started) / r.Window)
	finish(t, s, 5*time.Second)
	if got := len(ch.Alerts()); got < 2 || got > windows {
		t.Fatalf("%d alerts in %d windows, want one for each window", got, windows)
	}
}

// Where no timer runs, a pause is reported with the request that ends it, and is
// checked before that request is counted.
func TestEvaluatePause(t *testing.T) {
	request := map[string]float64{"request_count": 1}
	checkout := Request{KeyName: "checkout"}
	tests := []struct {
		name      string
		condition string
		threshold float64
		filter    *Filter
		paused    time.Duration
		took      time.Duration
		fires     bool
	}{
		{"the first request after a pause", "<", 1, nil, time.Minute, time.Second, true},
		{"at most none", "<=", 0, nil, time.Minute, time.Second, true},
		{"none", "==", 0, nil, time.Minute, time.Second, true},
		{"of the filter's key", "<", 1, &Filter{APIKeys: []string{"checkout"}}, time.Minute, time.Second, true},
		{"of another key", "<", 1, &Filter{APIKeys: []string{"search"}}, time.Minute, time.Second, false},
		{"no whole window counted", "<", 1, nil, 59 * time.Second, time.Second, false},
		{"the request ran for the whole window", "<", 1, nil, time.Minute, time.Minute, false},
		{"still true once it is counted", "<", 3, nil, time.Minute, time.Second, false}, // Evaluate reports it
		{"too much", ">=", 1, nil, time.Minute, time.Second, false},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			ch := &captureChannel{}
			r := NewRule("rule", "request_count", tt.condition, tt.threshold, time.Minute, time.Hour, []string{"c"}).WithFilter(tt.filter)
			c := &clock{}
			c.drive(r)
			c.t = c.t.Add(tt.paused)
			s := NewSender()
			s.EvaluatePause("o", NewManagerWithChannels([]*Rule{r}, map[string]Channel{"c": ch}), checkout, request, tt.took)
			finish(t, s, 5*time.Second)
			alerts := ch.Alerts()
			if fired := len(alerts) == 1; fired != tt.fires {
				t.Fatalf("fired = %v, want %v", fired, tt.fires)
			}
			if tt.fires && alerts[0].Value != 0 {
				t.Fatalf("value %v, want 0: the request that ends the pause is not part of it", alerts[0].Value)
			}
		})
	}
}
