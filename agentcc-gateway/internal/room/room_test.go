package room

import (
	"context"
	"errors"
	"slices"
	"sync"
	"testing"
	"testing/synctest"
	"time"
)

// wait is s.Wait in the background. The result says whether it has got its bytes.
func wait(t *testing.T, s *Share, n int64) (done func() bool) {
	t.Helper()
	got := make(chan error, 1)
	go func() { got <- s.Wait(t.Context(), n) }()
	synctest.Wait()
	return func() bool {
		synctest.Wait()
		select {
		case err := <-got:
			if err != nil {
				t.Errorf("Wait(%d) = %v", n, err)
			}
			got <- err
			return true
		default:
			return false
		}
	}
}

func empty(t *testing.T, r *Room) {
	t.Helper()
	if r.used != 0 || len(r.held) != 0 || len(r.line) != 0 {
		t.Errorf("after all calls: used %d, held %v, %d wait", r.used, r.held, len(r.line))
	}
}

func TestEveryCallGetsItsTurn(t *testing.T) {
	const limit, most = 250, 100
	r := New(limit, most)
	var wg sync.WaitGroup
	for i := range 60 {
		wg.Go(func() {
			s := r.Share([]string{"a", "b", "c"}[i%3])
			defer s.Close()
			for n := int64(1); n <= most; n++ {
				if !s.Grow(n) {
					if err := s.Wait(t.Context(), most); err != nil {
						t.Error(err)
					}
				}
				r.mu.Lock()
				if r.used > limit {
					t.Errorf("the calls hold %d of %d", r.used, limit)
				}
				r.mu.Unlock()
			}
			s.Keep(most / 5)
		})
	}
	wg.Wait()
	empty(t, r)
}

func TestACallThatWaitsHoldsNothing(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := New(100, 0)
		first, second := r.Share("a"), r.Share("b")
		if !first.Grow(60) || !second.Grow(40) || second.Grow(41) {
			t.Fatal("the shares are not as the test needs them")
		}
		done := wait(t, second, 50)
		if !first.Grow(100) {
			t.Error("a call that waits holds room")
		}
		if done() {
			t.Error("the second call has bytes that are not there")
		}
		if first.Keep(50); !done() {
			t.Error("the second call still waits")
		}
		first.Close()
		second.Close()
		empty(t, r)
	})
}

func TestTheCallerThatHoldsTheLeastIsNext(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := New(100, 0)
		first, second := r.Share("a"), r.Share("a")
		if !first.Grow(40) || !second.Grow(60) {
			t.Fatal("the first calls do not fit")
		}
		same := wait(t, r.Share("a"), 30)
		other := wait(t, r.Share("b"), 30)
		if second.Keep(30); !other() || same() {
			t.Errorf("b has its bytes: %v, and a third call of a: %v; want b first", other(), same())
		}
		if second.Close(); !same() {
			t.Error("the third call of a still waits")
		}
	})
}

// When one call fills the room, nobody holds anything at its end, so all callers are
// equal. One with many calls in line must not go before the others with all of them.
func TestCallersThatHoldTheSameTakeTurns(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := New(100, 0)
		first := r.Share("x")
		first.Grow(100)
		var order []string
		for _, call := range []string{"a1", "a2", "a3", "b1", "b2", "b3", "c1"} {
			go func() {
				s := r.Share(call[:1])
				defer s.Close()
				if err := s.Wait(t.Context(), 100); err != nil {
					t.Error(err)
				}
				order = append(order, call) // only one call at a time has the room
			}()
			synctest.Wait()
		}
		first.Close()
		synctest.Wait()
		if want := []string{"a1", "b1", "c1", "a2", "b2", "a3", "b3"}; !slices.Equal(order, want) {
			t.Errorf("the calls went in the order %v, want %v", order, want)
		}
		empty(t, r)
	})
}

// The next call does not fit, also not without those that pass it.
func TestACallThatFitsPassesOneThatDoesNot(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := New(100, 0)
		a, b, a2, b2 := r.Share("a"), r.Share("b"), r.Share("a"), r.Share("b")
		a.Grow(10)
		b.Grow(20)
		second := wait(t, a2, 80)
		third := wait(t, b2, 30)
		if second() || !third() || !a.Grow(25) {
			t.Error("the call that fits waits, or the other one does not")
		}
		a.Close()
		b.Close()
		b2.Close()
		if !second() {
			t.Error("the last call still waits")
		}
		a2.Close()
		empty(t, r)
	})
}

// Small calls come all the time. They pass a large one only until those before it have
// ended.
func TestCallsThatPassDoNotKeepALargeOneWaiting(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := New(100, 0)
		old, large := r.Share("a"), r.Share("b")
		old.Grow(50)
		served := wait(t, large, 80)
		var passed []*Share
		for i := range 3 {
			s := r.Share(string(rune('c' + i)))
			if passed = append(passed, s); !wait(t, s, 10)() {
				t.Errorf("small call %d waits behind one that cannot get in", i)
			}
		}
		old.Close()
		late := wait(t, r.Share("f"), 10)
		if served() || late() {
			t.Error("a small call goes before the large one, which now waits only for small ones")
		}
		passed[0].Close()
		passed[1].Close()
		if !served() || !late() {
			t.Error("the large call still waits, or the small one after it")
		}
	})
}

func TestTheLastPartIsForCallersThatHoldNothing(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := New(100, 0).KeepLast(20)
		for range 4 {
			r.Share("a").Grow(20) // for long
		}
		more := wait(t, r.Share("a"), 10)
		other := r.Share("b")
		if more() || !wait(t, other, 20)() {
			t.Error("the last part is not left for the other caller")
		}
		if other.Close(); more() {
			t.Error("a caller that holds something got the last part")
		}
	})
}

func TestANewCallDoesNotGoBeforeTheLine(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := New(100, 0)
		first := r.Share("a")
		if !first.Grow(50) {
			t.Fatal("the first call does not fit")
		}
		large := wait(t, r.Share("b"), 80)
		if r.Share("c").Grow(10) {
			t.Error("a new call goes before the one that waits")
		}
		if !first.Grow(60) {
			t.Error("a call that holds something cannot go on")
		}
		if first.Close(); !large() {
			t.Error("the large call still waits")
		}
	})
}

func TestACallerLeavesRoomForTheOthers(t *testing.T) {
	r := New(100, 20)
	first := r.Share("a")
	if !first.Grow(80) || first.Grow(81) {
		t.Error("alone, a caller gets all but what it leaves for the others")
	}
	if other := r.Share("b"); !other.Grow(20) || other.Grow(21) {
		t.Error("the other caller does not get what was left for it")
	}
}

func TestACallThatEndsLeavesTheLine(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := New(100, 0)
		first := r.Share("a")
		if !first.Grow(60) {
			t.Fatal("the first call does not fit")
		}
		ctx, cancel := context.WithTimeout(t.Context(), time.Second)
		defer cancel()
		go func() {
			time.Sleep(time.Millisecond)
			if !waitFor(r, t, 40) {
				t.Error("the call behind the one that ended still waits")
			}
		}()
		if err := r.Share("b").Wait(ctx, 50); !errors.Is(err, context.DeadlineExceeded) {
			t.Errorf("Wait = %v, want the end of the call", err)
		}
		synctest.Wait()
		first.Close()
		empty(t, r)
	})
}

func waitFor(r *Room, t *testing.T, n int64) bool {
	s := r.Share("c")
	defer s.Close()
	return s.Wait(t.Context(), n) == nil
}

// A call can be served in the moment in which it ends.
func TestACallThatEndsWhenItIsServedHoldsNothing(t *testing.T) {
	r := New(100, 0)
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	for range 100 {
		s := r.Share("a")
		if err := s.Wait(ctx, 100); err != nil && s.Held() != 0 {
			t.Fatal("a call that ended holds room")
		}
		s.Close()
	}
	empty(t, r)
}

func TestARoomBorrowsForThoseThatWaitBehindSlowOnes(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		lender := &bank{free: 60}
		r := New(80, 0).KeepLast(10).Borrow(lender, 10)
		wait := func(n int64) (s *Share, served bool) {
			s = r.Share("a")
			ctx, cancel := context.WithTimeout(t.Context(), time.Second)
			defer cancel()
			return s, s.Wait(ctx, n) == nil
		}

		// Calls that still work end soon: nothing is lent for those behind them.
		working, _ := wait(60)
		if _, served := wait(40); served || lender.lent != 0 {
			t.Fatalf("served: %t, %d are lent", served, lender.lent)
		}
		working.Close()

		var slow []*Share
		for range 6 {
			s, served := wait(43)
			if !served {
				break
			}
			s.Keep(17) // two of them hold less than half of the room, and a third does not fit
			slow = append(slow, s)
		}
		if len(slow) != 6 || lender.lent == 0 {
			t.Fatalf("%d slow calls were served, and %d are lent", len(slow), lender.lent)
		}

		lender.wanted = true
		before := lender.lent
		slow[0].Close()
		slow[1].Close()
		if lender.lent >= before {
			t.Error("two calls ended, and the owner that waits got nothing back")
		}
		for _, s := range slow[2:] {
			s.Close()
		}
		if lender.lent != 0 || r.limit != 80 || r.used != 0 {
			t.Errorf("at the end %d are lent, the room is %d and holds %d", lender.lent, r.limit, r.used)
		}
	})
}

// Slow calls keep a part of the room, and smaller calls pass the next one in line. It gets
// a loan, although it would not fit in place of the slow ones alone.
func TestARoomBorrowsForOneThatOthersPass(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		lender := &bank{free: 130}
		r := New(80, 0).KeepLast(10).Borrow(lender, 10)
		wait := func(caller string, n int64) *Share {
			s := r.Share(caller)
			go s.Wait(t.Context(), n)
			synctest.Wait()
			return s
		}
		slow := wait("a", 45)
		slow.Keep(45)
		small := wait("b", 25)
		large, passes := wait("c", 70), wait("d", 25)
		if large.Held() != 0 || passes.Held() != 0 || lender.lent != 0 {
			t.Fatalf("%d and %d are held, %d lent", large.Held(), passes.Held(), lender.lent)
		}
		small.Close()
		synctest.Wait()
		if passes.Held() != 25 || large.Held() != 70 {
			t.Errorf("the small call holds %d and the large one %d", passes.Held(), large.Held())
		}
		for _, s := range []*Share{slow, large, passes} {
			s.Close()
		}
		if lender.lent != 0 || r.used != 0 {
			t.Errorf("at the end %d are lent and %d used", lender.lent, r.used)
		}
	})
}
