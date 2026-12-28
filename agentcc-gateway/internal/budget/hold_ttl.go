package budget

import (
	"context"
	"time"
)

const (
	// HoldGrace is how long a shared hold outlives the end of its call: the time the
	// call has to settle.
	HoldGrace = 30 * time.Second
	// MinHoldTTL is the least time a shared hold lives, however short its call is. A
	// charge that Redis did not take waits in the gateway that made the call; until
	// it is sent again, only the hold keeps other gateways from spending that money.
	MinHoldTTL = 5 * time.Minute
)

// HoldTTL is how long the shared hold of the call under ctx lives when nobody gives
// it back: past the end of the call, or a long call would run without one. longest is
// how long a call without a deadline may run.
func HoldTTL(ctx context.Context, longest time.Duration) time.Duration {
	if deadline, ok := ctx.Deadline(); ok {
		longest = time.Until(deadline)
	}
	return max(longest+HoldGrace, MinHoldTTL)
}
