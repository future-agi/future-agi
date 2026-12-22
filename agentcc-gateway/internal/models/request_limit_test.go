package models

import (
	"context"
	"testing"
	"time"
)

// lateTimerContext is a context past its deadline whose timer has not ended it yet.
type lateTimerContext struct {
	context.Context
	deadline time.Time
}

func (c lateTimerContext) Deadline() (time.Time, bool) { return c.deadline, true }

func TestEndedByCaller(t *testing.T) {
	past, future := time.Now().Add(-time.Second), time.Now().Add(time.Hour)
	background := context.Background()
	cancelled, cancel := context.WithCancel(background)
	cancel()
	callerLimit, stop := context.WithDeadlineCause(background, past, ErrRequestTimeLimit)
	defer stop()
	attemptOfCaller, stopAttempt := context.WithTimeout(callerLimit, time.Hour)
	defer stopAttempt()
	gatewayLimit, stopGateway := context.WithDeadline(background, past)
	defer stopGateway()
	callerLimitAhead, stopAhead := context.WithDeadlineCause(background, future, ErrRequestTimeLimit)
	defer stopAhead()
	attemptTimedOut, stopTimedOut := context.WithDeadline(callerLimitAhead, past)
	defer stopTimedOut()
	timer, stopTimer := context.WithTimeoutCause(background, 20*time.Millisecond, ErrRequestTimeLimit)
	defer stopTimer()

	for _, tc := range []struct {
		name string
		ctx  context.Context
		want bool
	}{
		{"still running", callerLimitAhead, false},
		{"the client left", cancelled, true},
		{"the request's own time limit", callerLimit, true},
		{"an attempt the request's own time limit ended", attemptOfCaller, true},
		{"the gateway's time limit", gatewayLimit, false},
		{"the gateway's time limit for an attempt, before the request's", attemptTimedOut, false},
		{"the request's own time limit, its timer about to fire", lateTimerContext{timer, past}, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := EndedByCaller(tc.ctx); got != tc.want {
				t.Fatalf("EndedByCaller = %v, want %v", got, tc.want)
			}
		})
	}
}
