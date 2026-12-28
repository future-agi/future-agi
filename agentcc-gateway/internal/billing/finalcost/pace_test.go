package finalcost

import (
	"testing"
	"time"
)

// A provider that was slowed down is as fast as before when the provider has not refused it
// for long enough.
func TestSlowedProviderRecovers(t *testing.T) {
	var p pacer
	now := ended
	for range 20 {
		now = p.refused("openrouter", now.Add(time.Second), 0)
	}
	lookups := func() (n int) {
		for end := now.Add(time.Minute); now.Before(end); n++ {
			wait, ok := p.turn("openrouter", now)
			if !ok {
				n--
			}
			now = now.Add(max(wait, time.Millisecond))
		}
		return n
	}
	if n := lookups(); n > 20 {
		t.Errorf("%d lookups in the first minute after many refusals, want few", n)
	}
	now = now.Add(2 * time.Hour)
	if n := lookups(); n < 10_000 || len(p.providers) != 0 {
		t.Errorf("%d lookups in a minute long after the refusals, %d providers still slowed, want no gap", n, len(p.providers))
	}
}
