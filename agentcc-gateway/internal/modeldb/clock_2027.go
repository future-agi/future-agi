//go:build pricing_clock_2027

package modeldb

import "time"

// With the pricing_clock_2027 build tag, as for the clock sweep
// (go test -tags pricing_clock_2027 ./...), the pricing clock reads
// 2027-01-01T00:00:00Z unless a test sets its own: a test that asserts a
// price through "now" without fixing the clock shows up as a failure.
func init() {
	sweep := time.Date(2027, 1, 1, 0, 0, 0, 0, time.UTC)
	defaultPricingClock = func() time.Time { return sweep }
}
