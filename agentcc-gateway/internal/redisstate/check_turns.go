package redisstate

import (
	"context"
	"errors"
	"time"
)

// checkTurnWait is how long a check waits for its turn.
const checkTurnWait = 5 * time.Second

var errNoCheckTurn = errors.New("no Redis connection was free for the check in time")

// CheckTurns lets as many checks go to a Redis at once as its pool has connections.
// A check has a short time limit, so that a Redis that does not answer is noticed
// soon. A wait in the pool would use up that limit while Redis is well: the check
// waits here instead, and its limit starts with its turn. Where the check goes through
// a circuit breaker, those that wait are refused soon after it opens. Without one, a
// check of a Redis that does not answer is refused after checkTurnWait and its limit.
type CheckTurns struct{ places chan struct{} }

// NewCheckTurns returns the turns for a pool of that many connections, nil for none.
func NewCheckTurns(connections int) *CheckTurns {
	if connections <= 0 {
		return nil
	}
	return &CheckTurns{places: make(chan struct{}, connections)}
}

// Take waits for a turn, no longer than checkTurnWait and than ctx. done gives it back.
// Without turns (nil) every check goes at once.
func (t *CheckTurns) Take(ctx context.Context) (done func(), err error) {
	if t == nil {
		return func() {}, nil
	}
	done = func() { <-t.places }
	select {
	case t.places <- struct{}{}:
		return done, nil
	default:
	}
	wait := time.NewTimer(checkTurnWait)
	defer wait.Stop()
	select {
	case t.places <- struct{}{}:
		return done, nil
	case <-ctx.Done():
		return nil, ctx.Err()
	case <-wait.C:
		return nil, errNoCheckTurn
	}
}

// CheckTurns are the turns of the checks on c's connection pool.
func (c *Client) CheckTurns() *CheckTurns {
	if c == nil {
		return nil
	}
	return c.checkTurns
}
