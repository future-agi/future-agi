package accountpool

import (
	"testing"
	"time"
)

// A cap an account has reached holds it until the cap resets (the later one
// when both are reached), whatever its cooldown.
func TestHoldIsTheCapOrElseTheCooldown(t *testing.T) {
	now := time.Date(2026, time.December, 31, 23, 0, 0, 0, time.UTC)
	newYear := time.Date(2027, time.January, 1, 0, 0, 0, 0, time.UTC)
	for name, tc := range map[string]struct {
		acct     Account
		cooldown time.Duration
		tokens   int64
		usd      float64
		now      time.Time
		want     AccountHold
	}{
		"free":           {now: now, want: AccountHold{Reason: HoldResting}},
		"cooling":        {now: now, cooldown: 40 * time.Second, want: AccountHold{Reason: HoldResting, Wait: 40 * time.Second}},
		"below the caps": {now: now, acct: Account{DailyTokenCap: 10, MonthlyUSDCap: 5}, tokens: 9, usd: 4, want: AccountHold{Reason: HoldResting}},
		"daily cap": {now: now, acct: Account{DailyTokenCap: 10}, tokens: 10, cooldown: 40 * time.Second,
			want: AccountHold{Reason: HoldCapped, Cap: "daily token cap", Wait: time.Hour, ResetsAt: newYear}},
		"monthly cap over new year": {now: now, acct: Account{MonthlyUSDCap: 5}, usd: 5,
			want: AccountHold{Reason: HoldCapped, Cap: "monthly spend cap", Wait: time.Hour, ResetsAt: newYear}},
		"both caps": {now: now.AddDate(0, 0, -2), acct: Account{DailyTokenCap: 10, MonthlyUSDCap: 5}, tokens: 10, usd: 5,
			want: AccountHold{Reason: HoldCapped, Cap: "monthly spend cap", Wait: 49 * time.Hour, ResetsAt: newYear}},
	} {
		t.Run(name, func(t *testing.T) {
			q := NewQuotaTracker()
			q.now = func() time.Time { return tc.now }
			acct := tc.acct
			acct.ID = "a"
			q.RecordUsage("a", tc.tokens, tc.usd)
			q.SetCooldown("a", tc.cooldown, "rate_limited_429")
			if got := q.hold(&acct, ""); got != tc.want {
				t.Fatalf("hold = %+v, want %+v", got, tc.want)
			}
		})
	}
}
