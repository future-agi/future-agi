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

	askedFor := func(limit, gateway time.Duration) context.Context {
		ctx := WithGatewayTimeout(background)
		SetGatewayTimeout(ctx, gateway)
		ctx, stop := context.WithDeadlineCause(ctx, past, RequestTimeLimit(limit))
		t.Cleanup(stop)
		return ctx
	}

	for _, tc := range []struct {
		name string
		ctx  context.Context
		want bool
	}{
		{"a limit shorter than the gateway's timeout", askedFor(time.Second, time.Minute), true},
		{"a limit as long as the gateway's timeout", askedFor(time.Minute, time.Minute), false},
		{"a limit longer than the gateway's timeout", askedFor(time.Hour, time.Minute), false},
		{"a limit on a route with no timeout of the gateway's", askedFor(time.Hour, 0), true},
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

func TestCallEndedByCallerKeepsTheProvidersAnswer(t *testing.T) {
	past := time.Now().Add(-time.Second)
	limit, stop := context.WithDeadlineCause(context.Background(), past, ErrRequestTimeLimit)
	defer stop()
	left, leave := context.WithCancel(context.Background())
	leave()
	for _, tc := range []struct {
		name string
		ctx  context.Context
		err  error
		want bool
	}{
		{"cut while the provider was silent", limit, ErrGatewayTimeout("timed out"), true},
		{"cut after a parsed 429", limit, &APIError{Status: 429, ProviderStatus: 429}, false},
		{"cut after a raw 503", limit, ErrUpstreamProvider(503, "overloaded"), false},
		{"cut after a 502 that may be the gateway's own", limit, ErrUpstreamProvider(502, "no stream"), true},
		{"cut after a 400", limit, &APIError{Status: 400, ProviderStatus: 400}, true},
		{"the client left after a 503", left, ErrUpstreamProvider(503, "overloaded"), true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := CallEndedByCaller(tc.ctx, tc.err); got != tc.want {
				t.Fatalf("CallEndedByCaller = %v, want %v", got, tc.want)
			}
		})
	}
}
