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
		{"an answer that opens has the limit for its first words", func(t *testing.T, ctx context.Context, after func(time.Duration) error) {
			after(50 * time.Second)
			StreamOpened(ctx)
			arrive(ctx, 5, 10*time.Second)
			if deadline, open := StreamStartDeadline(ctx); !open || time.Until(deadline) != 10*time.Second {
				t.Errorf("start deadline in %s (open %v), want 10s", time.Until(deadline), open)
			}
			if err := after(10 * time.Second); err != context.DeadlineExceeded {
				t.Errorf("err = %v, want the deadline", err)
			}
		}},
		{"a second answer has the limit for its first words too", func(t *testing.T, ctx context.Context, after func(time.Duration) error) {
			StreamStarted(ctx)
			arrive(ctx, 3, 50*time.Second)
			after(10 * limit) // nothing waits for a provider, so the timer rests
			StreamAgain(ctx)
			arrive(ctx, 5, 10*time.Second)
			StreamAgain(ctx) // that one had not begun: a third has what is left
			if deadline, open := StreamStartDeadline(ctx); !open || time.Until(deadline) != 10*time.Second {
				t.Errorf("start deadline in %s (open %v), want 10s", time.Until(deadline), open)
			}
			if err := after(10 * time.Second); err != context.DeadlineExceeded {
				t.Errorf("err = %v, want the deadline", err)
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

// A caller that has left before the call begins must not have it made, so the limit has ended
// when WithStreamLimit returns, as one of context.WithTimeout has.
func TestStreamLimitOfAParentThatHasEnded(t *testing.T) {
	parent, leave := context.WithCancel(t.Context())
	leave()
	for range 100 {
		ctx, stop := WithStreamLimit(parent, time.Hour)
		select {
		case <-ctx.Done():
		default:
			t.Fatal("the limit goes on after its parent")
		}
		if ctx.Err() != context.Canceled {
			t.Fatal("not the end of the parent:", ctx.Err())
		}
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

// A call that ended while its stream waited for memory leaves nothing for the next one under
// the same limit.
func TestStreamAgainForgetsThatTheCallBeforeWaited(t *testing.T) {
	outer, stop := WithStreamLimit(t.Context(), time.Hour)
	defer stop()
	call, end := context.WithTimeout(outer, 10*time.Millisecond)
	defer end()
	inner, stopInner := WithStreamLimit(call, time.Hour)
	defer stopInner()
	goOn := StreamPaused(inner)
	<-inner.Done()
	goOn()
	if !StreamIsPaused(inner) {
		t.Error("the call does not say that it waited when it ended")
	}
	if !CallEndedByCaller(inner, inner.Err()) {
		t.Error("the end of the wait counts as a failure of the provider")
	}
	if StreamAgain(outer); StreamIsPaused(outer) {
		t.Error("the next call counts as one that waits")
	}
}

func TestStreamTimeLeft(t *testing.T) {
	left := func(t *testing.T, ctx context.Context, want time.Duration) {
		t.Helper()
		if got, limited := StreamTimeLeft(ctx); !limited || got != want {
			t.Errorf("%v left (limited %t), want %v", got, limited, want)
		}
	}
	synctest.Test(t, func(t *testing.T) {
		if got, limited := StreamTimeLeft(context.Background()); limited {
			t.Errorf("a call without a limit has %v left", got)
		}
		whole, cancel := context.WithTimeout(context.Background(), 5*limit)
		defer cancel()
		left(t, whole, 5*limit)
		ctx, after := newStream(t, whole)
		after(10 * time.Second)
		left(t, ctx, 50*time.Second)
		StreamStarted(ctx)
		arrive(ctx, 1, 20*time.Second)
		after(10 * time.Second)
		left(t, ctx, limit) // nothing waits, and the next wait has the whole limit
		StreamWait(ctx)
		after(25 * time.Second)
		left(t, ctx, 35*time.Second)
		StreamGot(ctx, true)
		inner, end := WithStreamLimit(ctx, 5*time.Second)
		defer end()
		left(t, inner, 5*time.Second)
		after(5*limit - 95*time.Second)
		left(t, ctx, 30*time.Second) // of the whole call
	})
}

func TestStreamLimitGoesOnWhenItMay(t *testing.T) {
	for _, tc := range []struct {
		name        string
		more, pause time.Duration
		parent      time.Duration
		ends        time.Duration
		asked       int
	}{
		{name: "it may", more: 4 * limit, ends: 5 * limit, asked: 1},
		{name: "it may not", ends: limit, asked: 1},
		{name: "after a wait of the gateway's own", more: limit, pause: 30 * time.Second, ends: 2*limit + 30*time.Second, asked: 1},
		{name: "never past its parent", more: 4 * limit, parent: 2 * limit, ends: 2 * limit, asked: 1},
		{name: "not asked when its parent ends first", more: 4 * limit, parent: limit, ends: limit},
	} {
		t.Run(tc.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				parent := t.Context()
				if tc.parent > 0 {
					ctx, cancel := context.WithTimeout(parent, tc.parent)
					defer cancel()
					parent = ctx
				}
				asked, began := 0, time.Now()
				ctx, cancel := WithStreamLimitGoOn(parent, limit, func() time.Duration { asked++; return tc.more })
				defer cancel()
				if tc.pause > 0 {
					goOn := StreamPaused(ctx)
					time.Sleep(tc.pause)
					goOn()
				}
				<-ctx.Done()
				if took := time.Since(began); took != tc.ends || asked != tc.asked || !errors.Is(ctx.Err(), context.DeadlineExceeded) {
					t.Errorf("ended with %v after %v, asked %d times, want %v and %d", ctx.Err(), took, asked, tc.ends, tc.asked)
				}
			})
		})
	}
}

func TestExplicitTimeout(t *testing.T) {
	if d, ok := ExplicitTimeout(nil); ok || d != 0 {
		t.Fatalf("ExplicitTimeout(nil) = (%v, %v), want (0, false)", d, ok)
	}
	if d, ok := ExplicitTimeout(context.Background()); ok || d != 0 {
		t.Fatalf("ExplicitTimeout(bg) = (%v, %v), want (0, false)", d, ok)
	}
	if ctx := WithExplicitTimeout(context.Background(), 0); ctx != context.Background() {
		t.Fatalf("WithExplicitTimeout(bg, 0) wrapped parent unexpectedly")
	}
	if ctx := WithExplicitTimeout(context.Background(), -time.Second); ctx != context.Background() {
		t.Fatalf("WithExplicitTimeout(bg, -1s) wrapped parent unexpectedly")
	}

	ctx := WithExplicitTimeout(context.Background(), 4*time.Minute)
	limited, cancel := WithStreamLimit(ctx, time.Minute)
	defer cancel()
	if d, ok := ExplicitTimeout(limited); !ok || d != 4*time.Minute {
		t.Fatalf("ExplicitTimeout through WithStreamLimit = (%v, %v), want (4m, true)", d, ok)
	}
}

func TestStreamHasStarted(t *testing.T) {
	if StreamHasStarted(nil) || StreamHasStarted(context.Background()) {
		t.Fatal("plain/nil context should not report StreamHasStarted")
	}
	synctest.Test(t, func(t *testing.T) {
		ctx, cancel := WithStreamLimit(context.Background(), limit)
		defer cancel()
		if StreamHasStarted(ctx) {
			t.Fatal("unstarted limit reported StreamHasStarted=true")
		}
		StreamStarted(ctx)
		if !StreamHasStarted(ctx) {
			t.Fatal("started limit reported StreamHasStarted=false")
		}
		StreamAgain(ctx)
		if StreamHasStarted(ctx) {
			t.Fatal("reset limit after StreamAgain reported StreamHasStarted=true")
		}
	})
}

func TestStreamActivityExtendsStartedLimits(t *testing.T) {
	t.Run("does not bypass unstarted start deadline", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			ctx, after := newStream(t, context.Background())
			for range 5 {
				StreamActivity(ctx)
				if err := after(10 * time.Second); err != nil {
					t.Fatalf("ended early: %v", err)
				}
			}
			if err := after(10 * time.Second); err != context.DeadlineExceeded {
				t.Fatalf("err = %v, want DeadlineExceeded at start limit", err)
			}
		})
	})

	t.Run("extends nested started limits without StreamWait up to parent hard deadline", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			hard, cancelHard := context.WithTimeout(context.Background(), 5*limit)
			defer cancelHard()
			outer, cancelOuter := WithStreamLimit(hard, limit)
			defer cancelOuter()
			inner, cancelInner := WithStreamLimit(outer, limit)
			defer cancelInner()

			StreamStarted(outer)
			StreamStarted(inner)
			for range 6 {
				time.Sleep(40 * time.Second)
				synctest.Wait()
				if inner.Err() != nil || outer.Err() != nil {
					t.Fatalf("cut while actively reporting StreamActivity: inner=%v outer=%v", inner.Err(), outer.Err())
				}
				StreamActivity(inner)
			}
			// After 240s of activity (4x limit), going silent for 1m must still time out.
			time.Sleep(59 * time.Second)
			synctest.Wait()
			if inner.Err() != nil {
				t.Fatalf("ended early during silence: %v", inner.Err())
			}
			time.Sleep(time.Second)
			synctest.Wait()
			if !errors.Is(inner.Err(), context.DeadlineExceeded) {
				t.Fatalf("inner.Err() = %v, want DeadlineExceeded after 1m silence", inner.Err())
			}
		})
	})
}

func TestStreamLastActivity(t *testing.T) {
	if ts, ok := StreamLastActivity(nil); ok || !ts.IsZero() {
		t.Fatalf("StreamLastActivity(nil) = (%v, %v), want (zero, false)", ts, ok)
	}
	if ts, ok := StreamLastActivity(context.Background()); ok || !ts.IsZero() {
		t.Fatalf("StreamLastActivity(bg) = (%v, %v), want (zero, false)", ts, ok)
	}
	synctest.Test(t, func(t *testing.T) {
		ctx, cancel := WithStreamLimit(context.Background(), limit)
		defer cancel()

		// Unstarted limit records no activity even if StreamActivity is called.
		StreamActivity(ctx)
		if ts, ok := StreamLastActivity(ctx); ok || !ts.IsZero() {
			t.Fatalf("unstarted StreamLastActivity = (%v, %v), want (zero, false)", ts, ok)
		}

		// StreamStarted alone does not fabricate lastActivity.
		StreamStarted(ctx)
		if ts, ok := StreamLastActivity(ctx); ok || !ts.IsZero() {
			t.Fatalf("started-only StreamLastActivity = (%v, %v), want (zero, false)", ts, ok)
		}

		time.Sleep(10 * time.Second)
		firstAt := time.Now()
		StreamActivity(ctx)
		if ts, ok := StreamLastActivity(ctx); !ok || !ts.Equal(firstAt) {
			t.Fatalf("after first StreamActivity = (%v, %v), want (%v, true)", ts, ok, firstAt)
		}

		// Keepalive reads (StreamWait/StreamGot) must NEVER advance lastActivity.
		time.Sleep(20 * time.Second)
		StreamWait(ctx)
		StreamGot(ctx, true)
		if ts, ok := StreamLastActivity(ctx); !ok || !ts.Equal(firstAt) {
			t.Fatalf("StreamWait mutated lastActivity = (%v, %v), want (%v, true)", ts, ok, firstAt)
		}

		// Real activity advances lastActivity.
		time.Sleep(15 * time.Second)
		secondAt := time.Now()
		StreamActivity(ctx)
		if ts, ok := StreamLastActivity(ctx); !ok || !ts.Equal(secondAt) {
			t.Fatalf("after second StreamActivity = (%v, %v), want (%v, true)", ts, ok, secondAt)
		}

		// StreamAgain resets started and clears lastActivity for the next attempt.
		child, cancelChild := context.WithCancel(ctx)
		cancelChild()
		StreamAgain(ctx)
		if ts, ok := StreamLastActivity(ctx); ok || !ts.IsZero() {
			t.Fatalf("after StreamAgain = (%v, %v), want (zero, false)", ts, ok)
		}

		// A dying canceled attempt must not pollute the fresh attempt on parent ctx.
		StreamStarted(child)
		StreamActivity(child)
		if StreamHasStarted(ctx) {
			t.Fatal("canceled child StreamStarted mutated reset parent")
		}
		if ts, ok := StreamLastActivity(ctx); ok || !ts.IsZero() {
			t.Fatalf("canceled child StreamActivity mutated reset parent: (%v, %v)", ts, ok)
		}
	})
}

func TestStreamLimitTimeoutAndSetTimeout(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		if got := StreamLimitTimeout(context.Background()); got != 0 {
			t.Fatalf("StreamLimitTimeout(background) = %v, want 0", got)
		}
		hard, cancelHard := context.WithTimeout(context.Background(), 5*time.Minute)
		defer cancelHard()
		ctx, cancel := WithStreamLimit(hard, time.Minute)
		defer cancel()

		if got := StreamLimitTimeout(ctx); got != time.Minute {
			t.Fatalf("initial StreamLimitTimeout = %v, want 1m", got)
		}

		// Widening keeps ctx alive past the original 1m limit.
		StreamSetTimeout(ctx, 3*time.Minute)
		if got := StreamLimitTimeout(ctx); got != 3*time.Minute {
			t.Fatalf("widened StreamLimitTimeout = %v, want 3m", got)
		}
		time.Sleep(90 * time.Second)
		synctest.Wait()
		if ctx.Err() != nil {
			t.Fatalf("ctx ended early after widening: %v", ctx.Err())
		}

		// Tightening restores a shorter silence bound from now.
		StreamStarted(ctx)
		StreamWait(ctx)
		StreamSetTimeout(ctx, 30*time.Second)
		if got := StreamLimitTimeout(ctx); got != 30*time.Second {
			t.Fatalf("tightened StreamLimitTimeout = %v, want 30s", got)
		}
		time.Sleep(29 * time.Second)
		synctest.Wait()
		if ctx.Err() != nil {
			t.Fatalf("ctx ended before tightened 30s limit: %v", ctx.Err())
		}
		time.Sleep(time.Second)
		synctest.Wait()
		if ctx.Err() != context.DeadlineExceeded {
			t.Fatalf("ctx.Err() = %v, want DeadlineExceeded at tightened 30s limit", ctx.Err())
		}
		// StreamSetTimeout after end is a safe no-op.
		StreamSetTimeout(ctx, 2*time.Minute)
		if got := StreamLimitTimeout(ctx); got != 30*time.Second {
			t.Fatalf("StreamLimitTimeout after end mutated to %v, want 30s", got)
		}
	})
}

func TestStreamSetTimeoutWhilePaused(t *testing.T) {
	t.Run("tightening while paused before timer fires bounds post-resume hang", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			hard, cancelHard := context.WithTimeout(context.Background(), 5*time.Minute)
			defer cancelHard()
			ctx, cancel := WithStreamLimit(hard, 5*time.Minute)
			defer cancel()

			StreamStarted(ctx)
			StreamWait(ctx)
			time.Sleep(10 * time.Second)
			synctest.Wait()

			resume := StreamPaused(ctx)
			time.Sleep(10 * time.Second)
			synctest.Wait()

			StreamSetTimeout(ctx, 30*time.Second)
			if got := StreamLimitTimeout(ctx); got != 30*time.Second {
				t.Fatalf("StreamLimitTimeout = %v, want 30s", got)
			}
			time.Sleep(5 * time.Second)
			synctest.Wait()
			if ctx.Err() != nil {
				t.Fatalf("ctx ended while paused: %v", ctx.Err())
			}

			resume()
			time.Sleep(29 * time.Second)
			synctest.Wait()
			if ctx.Err() != nil {
				t.Fatalf("ctx ended before restored 30s limit after resume: %v", ctx.Err())
			}
			time.Sleep(time.Second)
			synctest.Wait()
			if ctx.Err() != context.DeadlineExceeded {
				t.Fatalf("ctx.Err() = %v, want DeadlineExceeded 30s after resume (not stuck at 5m)", ctx.Err())
			}
		})
	})

	t.Run("tightening while paused after timer rested bounds post-resume hang", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			hard, cancelHard := context.WithTimeout(context.Background(), 5*time.Minute)
			defer cancelHard()
			ctx, cancel := WithStreamLimit(hard, time.Minute)
			defer cancel()

			StreamStarted(ctx)
			StreamWait(ctx)
			time.Sleep(10 * time.Second)
			synctest.Wait()

			resume := StreamPaused(ctx)
			// Let original 1m timer fire while paused so l.resting becomes true.
			time.Sleep(time.Minute)
			synctest.Wait()
			if ctx.Err() != nil {
				t.Fatalf("ctx ended while paused: %v", ctx.Err())
			}

			StreamSetTimeout(ctx, 30*time.Second)
			time.Sleep(15 * time.Second)
			synctest.Wait()

			resume()
			time.Sleep(29 * time.Second)
			synctest.Wait()
			if ctx.Err() != nil {
				t.Fatalf("ctx ended before restored 30s limit after resume: %v", ctx.Err())
			}
			time.Sleep(time.Second)
			synctest.Wait()
			if ctx.Err() != context.DeadlineExceeded {
				t.Fatalf("ctx.Err() = %v, want DeadlineExceeded 30s after resume", ctx.Err())
			}
		})
	})

	t.Run("tightening while running with longer timer remaining cuts hang at new timeout", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			hard, cancelHard := context.WithTimeout(context.Background(), 5*time.Minute)
			defer cancelHard()
			ctx, cancel := WithStreamLimit(hard, 5*time.Minute)
			defer cancel()

			StreamStarted(ctx)
			StreamWait(ctx)
			time.Sleep(10 * time.Second)
			synctest.Wait()

			StreamSetTimeout(ctx, 30*time.Second)
			time.Sleep(29 * time.Second)
			synctest.Wait()
			if ctx.Err() != nil {
				t.Fatalf("ctx ended early: %v", ctx.Err())
			}
			time.Sleep(time.Second)
			synctest.Wait()
			if ctx.Err() != context.DeadlineExceeded {
				t.Fatalf("ctx.Err() = %v, want DeadlineExceeded at tightened 30s", ctx.Err())
			}
		})
	})
}
