package redisstate

import (
	"testing"
	"time"
)

// A counter's window is read by the arithmetic that enforces it: Allow's full counter
// resets when secondsUntilAdmitted says, any other when its clock window ends.
func TestCounterQueryWindow(t *testing.T) {
	const minute = int64(1_700_000_040) // a minute boundary, in seconds
	for name, tc := range map[string]struct {
		query      CounterQuery
		prev, curr int64
		at         float64 // seconds into the minute
		used       int64
		reset      float64 // seconds into the minute; 0 is no open window
	}{
		"nothing counted":                {CounterQuery{}, 0, 0, 10, 0, 0},
		"below the limit":                {CounterQuery{AdmitLimit: 5}, 0, 2, 10, 2, 60},
		"Allow is full":                  {CounterQuery{AdmitLimit: 2}, 0, 2, 40, 2, 61},
		"Allow, held by the last one":    {CounterQuery{AdmitLimit: 10}, 10, 5, 0, 15, 31},
		"AllowN is full":                 {CounterQuery{}, 0, 2, 40, 2, 60},
		"half of the last window":        {CounterQuery{}, 10, 1, 30, 6, 60},
		"a window of a second":           {CounterQuery{WindowSeconds: 1}, 4, 1, 10.5, 3, 11},
		"what is left rounds to nothing": {CounterQuery{}, 1, 0, 30, 0, 0},
	} {
		t.Run(name, func(t *testing.T) {
			got := tc.query.window(tc.prev, tc.curr, minute*1000+int64(tc.at*1000))
			var want time.Time
			if tc.reset > 0 {
				want = time.UnixMilli(minute*1000 + int64(tc.reset*1000))
			}
			if got.Used != tc.used || !got.ResetAt.Equal(want) {
				t.Errorf("window = %d until %v, want %d until %v", got.Used, got.ResetAt, tc.used, want)
			}
		})
	}
}
