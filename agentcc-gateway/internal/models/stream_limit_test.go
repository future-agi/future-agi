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

// EndCause finds the parent's end at once, also on a context made from the
// limit's: a relay whose client's connection the shutdown closed asks right away
// why its write failed.
// A provider's limit is under that of the request: it starts when the request's
// stream does, and not with the headers of the answer.
func TestAnOpenedStreamStartsWithItsRequest(t *testing.T) {
	open := func(t *testing.T) (request, call context.Context, after func(time.Duration) error) {
		request, cancel := WithStreamLimit(t.Context(), 10*limit)
		t.Cleanup(cancel)
		call, after = newStream(t, request)
		StreamOpened(call)
		return request, call, after
	}
	synctest.Test(t, func(t *testing.T) {
		_, call, _ := open(t)
		arrive(call, 6, limit/6)
		if err := call.Err(); err != context.DeadlineExceeded {
			t.Errorf("before the request's stream starts: %v, want the deadline", err)
		}
	})
	synctest.Test(t, func(t *testing.T) {
		request, call, after := open(t)
		arrive(call, 5, limit/6)
		StreamStarted(request)
		arrive(call, 20, limit/6)
		if err := call.Err(); err != nil {
			t.Errorf("a stream that still arrives has ended: %v", err)
		}
		next, _ := newStream(t, request)
		StreamOpened(next)
		if _, waits := StreamStartDeadline(next); waits {
			t.Error("a call after the start of the request's stream still waits for it")
		}
		StreamWait(call)
		if err := after(limit); err != context.DeadlineExceeded {
			t.Errorf("a silent stream: %v, want the deadline", err)
		}
	})
	synctest.Test(t, func(t *testing.T) {
		call, _ := newStream(t, t.Context())
		StreamOpened(call)
		if _, waits := StreamStartDeadline(call); waits {
			t.Error("a call that is not part of a request has not started")
		}
	})
}

func TestStreamLimitEndsWithItsParent(t *testing.T) {
	for range 100 {
		parent, cancel := context.WithCancelCause(t.Context())
		ctx, stop := WithStreamLimit(parent, time.Hour)
		call, stopCall := context.WithCancel(ctx)
		read, stopRead := WithStreamLimit(call, time.Hour)
		child, stopChild := context.WithCancel(read)
		cancel(ErrServerShutdown)
		if cause := EndCause(child); cause != ErrServerShutdown {
			t.Fatalf("cause %v; want the parent's", cause)
		}
		for _, c := range []context.Context{child, read, call, ctx} {
			if c.Err() != context.Canceled || context.Cause(c) != ErrServerShutdown {
				t.Fatalf("err %v, cause %v; want the parent's", c.Err(), context.Cause(c))
			}
			<-c.Done()
		}
		late, stopLate := WithStreamLimit(parent, time.Hour)
		if late.Err() != context.Canceled || context.Cause(late) != ErrServerShutdown {
			t.Fatalf("a limit under an ended context: err %v", late.Err())
		}
		stopLate()
		stopChild()
		stopRead()
		stopCall()
		stop()
	}
}

// A limit that ends with the caller's own leaves the end to it, so that the
// provider is not blamed for the caller's limit.
func TestStreamLimitLeavesTheEndToTheCallersLimit(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		for range 100 {
			parent, cancel := context.WithTimeoutCause(t.Context(), limit, RequestTimeLimit(limit))
			ctx, stop := WithStreamLimit(parent, limit)
			<-ctx.Done()
			if ctx.Err() != context.DeadlineExceeded || !EndedByCaller(ctx) {
				t.Fatalf("err %v, cause %v; want the caller's limit", ctx.Err(), context.Cause(ctx))
			}
			stop()
			cancel()
		}
	})
}

// A context made from the limit's ends with it, and one that was released is not
// kept.
func TestContextsOfAStreamLimitEndWithIt(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ctx, stop := WithStreamLimit(t.Context(), limit)
		defer stop()
		child, stopChild := context.WithCancel(ctx)
		defer stopChild()
		_, release := context.WithCancel(ctx)
		release()
		l := ctx.(*streamLimit)
		l.mu.Lock()
		kept := len(l.onEnd)
		l.mu.Unlock()
		if kept != 1 {
			t.Errorf("%d contexts are waiting for the end, want the one that is not released", kept)
		}
		<-child.Done()
		if child.Err() != context.DeadlineExceeded {
			t.Errorf("child err %v, want the deadline", child.Err())
		}
		after, stopAfter := context.WithCancel(ctx)
		defer stopAfter()
		if after.Err() != context.DeadlineExceeded {
			t.Errorf("a context made after the end: err %v", after.Err())
		}
	})
}
