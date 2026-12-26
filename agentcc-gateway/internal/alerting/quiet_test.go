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
		r.counter.lastTick = c.t
	}
}

// After a pause of any length the counter counts every new value, and what it
// counted before the pause is gone.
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
		m.Record("request_count", 1)
		m.Evaluate()
		c.t = c.t.Add(tt.windows * time.Minute)
		for range 3 {
			m.Record("request_count", 1)
			m.Evaluate()
		}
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
