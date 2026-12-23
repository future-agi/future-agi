package models

import (
	"context"
	"errors"
	"testing"
	"testing/synctest"
	"time"
)

const limit = time.Minute

func newStream(t *testing.T, parent context.Context) (context.Context, func(time.Duration) error) {
	ctx, cancel := WithStreamLimit(parent, limit)
	t.Cleanup(cancel)
	return ctx, func(d time.Duration) error {
		time.Sleep(d)
		synctest.Wait()
		return ctx.Err()
	}
}

// arrive reads n pieces, each after wait.
func arrive(ctx context.Context, n int, wait time.Duration) {
	for range n {
		StreamWait(ctx)
		time.Sleep(wait)
		synctest.Wait()
		StreamGot(ctx, ctx.Err() == nil)
	}
}

func TestStreamLimit(t *testing.T) {
	for _, tt := range []struct {
		name string
		run  func(t *testing.T, ctx context.Context, after func(time.Duration) error)
	}{
		{"before the start it is a timeout, however much is read", func(t *testing.T, ctx context.Context, after func(time.Duration) error) {
			arrive(ctx, 5, 10*time.Second)
			if deadline, open := StreamStartDeadline(ctx); !open || time.Until(deadline) != 10*time.Second {
				t.Errorf("start deadline in %s (open %v), want 10s", time.Until(deadline), open)
			}
			if err := after(9 * time.Second); err != nil {
				t.Errorf("ended early: %v", err)
			}
			if err := after(time.Second); err != context.DeadlineExceeded {
				t.Errorf("err = %v, want the deadline", err)
			}
		}},
		{"a stream that still arrives goes on", func(t *testing.T, ctx context.Context, after func(time.Duration) error) {
			StreamStarted(ctx)
			arrive(ctx, 20, 50*time.Second)
			if ctx.Err() != nil {
				t.Errorf("ended after %v although a piece came every 50s", ctx.Err())
			}
			if _, open := StreamStartDeadline(ctx); open {
				t.Error("a started stream still has a start deadline")
			}
		}},
		{"silence ends it", func(t *testing.T, ctx context.Context, after func(time.Duration) error) {
			StreamStarted(ctx)
			arrive(ctx, 3, 50*time.Second)
			StreamWait(ctx)
			if err := after(59 * time.Second); err != nil {
				t.Errorf("ended early: %v", err)
			}
			if err := after(time.Second); err != context.DeadlineExceeded {
				t.Errorf("err = %v, want the deadline", err)
			}
			StreamGot(ctx, false)
			if StreamCutWhileArriving(ctx) || CallEndedByCaller(ctx, ctx.Err()) {
				t.Error("a silent provider was excused")
			}
		}},
		{"the time of a slow client does not count", func(t *testing.T, ctx context.Context, after func(time.Duration) error) {
			StreamStarted(ctx)
			arrive(ctx, 1, time.Second)
			if err := after(10 * limit); err != nil {
				t.Errorf("ended while nothing waited for the provider: %v", err)
			}
			StreamWait(ctx)
			if err := after(limit); err != context.DeadlineExceeded {
				t.Errorf("err = %v, want the deadline once a read waits again", err)
			}
		}},
		{"a stream whose reader reports no waits ends after the limit", func(t *testing.T, ctx context.Context, after func(time.Duration) error) {
			after(30 * time.Second)
			StreamStarted(ctx)
			if err := after(59 * time.Second); err != nil {
				t.Errorf("ended early: %v", err)
			}
			if err := after(time.Second); err != context.DeadlineExceeded {
				t.Errorf("err = %v, want the deadline", err)
			}
		}},
	} {
		t.Run(tt.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				ctx, after := newStream(t, context.Background())
				tt.run(t, ctx, after)
			})
		})
	}
}

func TestStreamLimitKeepsTheLimitsOnTheWholeCall(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		parent, cancel := context.WithTimeoutCause(t.Context(), 5*limit, RequestTimeLimit(5*limit))
		defer cancel()
		ctx, _ := newStream(t, parent)
		if deadline, ok := ctx.Deadline(); !ok || time.Until(deadline) != 5*limit {
			t.Errorf("deadline in %s (%v), want the whole call's", time.Until(deadline), ok)
		}
		// A deadline made before the start has its own time.
		own, cancelOwn := context.WithTimeout(ctx, 2*limit)
		defer cancelOwn()
		StreamStarted(ctx)
		arrive(ctx, 30, 5*time.Second)
		if own.Err() != context.DeadlineExceeded || ctx.Err() != nil {
			t.Errorf("own deadline %v, stream %v; want only the own one passed", own.Err(), ctx.Err())
		}
		arrive(ctx, 40, 5*time.Second)
		if ctx.Err() != context.DeadlineExceeded || !errors.Is(context.Cause(ctx), ErrRequestTimeLimit) {
			t.Errorf("ended with %v, cause %v; want the caller's time limit", ctx.Err(), context.Cause(ctx))
		}
		if !StreamCutWhileArriving(ctx) || !CallEndedByCaller(ctx, ctx.Err()) {
			t.Error("the provider is blamed for a limit on the whole call that cut a stream it still sent")
		}
	})
}

func TestStreamLimitEndsWithItsParent(t *testing.T) {
	parent, cancel := context.WithCancelCause(t.Context())
	ctx, stop := WithStreamLimit(parent, time.Hour)
	defer stop()
	cancel(ErrServerShutdown)
	<-ctx.Done()
	if ctx.Err() != context.Canceled || context.Cause(ctx) != ErrServerShutdown {
		t.Errorf("err %v, cause %v; want the parent's", ctx.Err(), context.Cause(ctx))
	}
	late, stopLate := WithStreamLimit(parent, time.Hour)
	defer stopLate()
	if late.Err() != context.Canceled {
		t.Errorf("a limit under an ended context: err %v", late.Err())
	}
}
