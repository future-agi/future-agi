package redisstate

import (
	"testing"
	"time"
)

// budgetKeyDates are pinned so the key format checks do not depend on the run
// date: a 1st that is not a Monday, a Monday that is not a 1st, a Monday the
// 1st, and a day that is neither.
var budgetKeyDates = []struct {
	at               time.Time
	day, week, month string
	name             string
}{
	{time.Date(2026, 12, 1, 12, 0, 0, 0, time.UTC), "2026-12-01", "2026-11-30", "2026-12-01", "1st, Tuesday"},
	{time.Date(2026, 11, 30, 12, 0, 0, 0, time.UTC), "2026-11-30", "2026-11-30", "2026-11-01", "Monday"},
	{time.Date(2027, 2, 1, 12, 0, 0, 0, time.UTC), "2027-02-01", "2027-02-01", "2027-02-01", "Monday the 1st"},
	{time.Date(2026, 12, 3, 12, 0, 0, 0, time.UTC), "2026-12-03", "2026-11-30", "2026-12-01", "plain day"},
}

var budgetKeyPeriods = []string{"daily", "weekly", "monthly", "total"}

// Monthly and total keys keep the bare-date format earlier builds wrote, so
// existing counters stay in use; daily and weekly keys carry the period name,
// so no two periods share a counter on any date.
func TestBudgetKeyPeriodFormat(t *testing.T) {
	b := NewBudgetStore(nil, "test:budget:")
	for _, d := range budgetKeyDates {
		c := *b
		c.at = d.at
		for _, key := range []string{"", "env:prod"} {
			scope := "test:budget:org1:org:"
			if key != "" {
				scope += key + ":"
			}
			want := map[string]string{
				"daily":   scope + d.day + ":daily",
				"weekly":  scope + d.week + ":weekly",
				"monthly": scope + d.month,
				"total":   scope + "0001-01-01",
			}
			seen := map[string]string{}
			for _, period := range budgetKeyPeriods {
				got := c.budgetKey("org1", "org", key, period)
				if got != want[period] {
					t.Errorf("%s key=%q %s: budgetKey=%q, want %q", d.name, key, period, got, want[period])
				}
				if other, dup := seen[got]; dup {
					t.Errorf("%s key=%q: %s and %s share key %q", d.name, key, other, period, got)
				}
				seen[got] = period
			}
			for _, alias := range []string{"", "bogus"} {
				if got := c.budgetKey("org1", "org", key, alias); got != want["monthly"] {
					t.Errorf("%s key=%q period=%q: budgetKey=%q, want the monthly key %q", d.name, key, alias, got, want["monthly"])
				}
			}
		}
	}
}

func TestBudgetTTLCanonicalPeriods(t *testing.T) {
	monthly := budgetTTL("monthly")
	for _, alias := range []string{"", "bogus"} {
		if got := budgetTTL(alias); got != monthly {
			t.Errorf("budgetTTL(%q)=%s, want the monthly TTL %s", alias, got, monthly)
		}
	}
	if got := budgetTTL("total"); got != 0 {
		t.Errorf("budgetTTL(total)=%s, want 0 (no expiry)", got)
	}
}
