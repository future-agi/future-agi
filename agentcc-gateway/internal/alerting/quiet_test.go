package alerting

import (
	"slices"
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
	errors := NewRule("errors", "error_count", ">=", 1, time.Minute, 0, []string{"c"})
	c := &clock{}
	c.drive(few, many, errors)
	m := NewManagerWithChannels([]*Rule{few, many, errors}, map[string]Channel{"c": ch})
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
	m.Record("error_count", 1)
	c.t = c.t.Add(59 * time.Second)
	if got := fired(quiet); len(got) != 0 {
		t.Fatalf("fired %v before a whole window was counted, or a rule for too much", got)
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

// One window without a request is an ordinary gap on one of several gateways.
func TestEvaluatePause(t *testing.T) {
	tests := []struct {
		name      string
		condition string
		threshold float64
		counting  time.Duration
		pause     time.Duration
		fires     bool
	}{
		{"none", "<", 1, time.Hour, 2 * time.Minute, true},
		{"at most none", "<=", 0, time.Hour, 2 * time.Minute, true},
		{"fewer than ten", "<", 10, time.Hour, 2 * time.Minute, true},
		{"less than two windows", "<", 1, time.Hour, 2*time.Minute - time.Second, false},
		{"no pause", "<", 1, time.Hour, 0, false},
		{"a rule made in the pause", "<", 1, 59 * time.Second, time.Hour, false},
		{"a rule for too much", ">=", 0, time.Hour, time.Hour, false},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			ch := &captureChannel{}
			r := NewRule("rule", "request_count", tt.condition, tt.threshold, time.Minute, time.Hour, []string{"c"})
			c := &clock{}
			c.drive(r)
			c.t = c.t.Add(tt.counting)
			s := NewSender()
			s.EvaluatePause("o", NewManagerWithChannels([]*Rule{r}, map[string]Channel{"c": ch}), tt.pause)
			finish(t, s, 5*time.Second)
			if fired := len(ch.Alerts()) == 1; fired != tt.fires {
				t.Fatalf("fired = %v, want %v", fired, tt.fires)
			}
		})
	}
}

// A rule that a window without a request meets reports a pause of two windows
// once, with the request that ends it. A gap of one window is no pause, and a
// rule for too much counts that request.
func TestEvaluate_ReportsAPauseThatARequestEnds(t *testing.T) {
	for _, tt := range []struct {
		windows   time.Duration
		condition string
		threshold float64
		want      []float64 // the value of each alert
	}{
		{1, "<", 1, nil},
		{2, "<", 1, []float64{0}},
		{100, "<", 1, []float64{0}},
		{100, "<=", 0, []float64{0}},
		{100, "==", 0, []float64{0}},
		{100, ">=", 3, []float64{3}},
	} {
		ch := &captureChannel{}
		r := NewRule("rule", "request_count", tt.condition, tt.threshold, time.Minute, 0, []string{"c"})
		c := &clock{}
		c.drive(r)
		m := NewManagerWithChannels([]*Rule{r}, map[string]Channel{"c": ch})
		s := NewSender()
		// A request reports the pause before it, then counts.
		request := func(pause time.Duration) {
			s.EvaluatePause("o", m, pause)
			m.Record("request_count", 1)
			s.Evaluate("o", m)
		}
		request(0)
		pause := tt.windows * time.Minute
		c.t = c.t.Add(pause)
		request(pause)
		request(0)
		request(0)
		finish(t, s, 5*time.Second)
		var got []float64
		for _, a := range ch.Alerts() {
			got = append(got, a.Value)
		}
		if !slices.Equal(got, tt.want) {
			t.Errorf("request_count %s %v after a pause of %d windows: alerts with the values %v, want %v",
				tt.condition, tt.threshold, tt.windows, got, tt.want)
		}
	}
}
