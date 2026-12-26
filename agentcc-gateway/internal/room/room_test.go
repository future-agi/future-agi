package room

import (
	"context"
	"errors"
	"sync"
	"testing"
	"testing/synctest"
	"time"
)

// take is s.Take in the background. The result says whether it has got its bytes.
func take(t *testing.T, s *Share, n int64) (done func() bool) {
	t.Helper()
	got := make(chan error, 1)
	go func() {
		_, err := s.Take(t.Context(), n)
		got <- err
	}()
	return func() bool {
		synctest.Wait()
		select {
		case err := <-got:
			if err != nil {
				t.Errorf("Take(%d) = %v", n, err)
			}
			got <- err
			return true
		default:
			return false
		}
	}
}

func TestCallsNeverWaitForEachOtherInACircle(t *testing.T) {
	const limit, whole = 250, 100
	r := New(limit, whole)
	var wg sync.WaitGroup
	for i := range 40 {
		wg.Go(func() {
			s := r.Share([]string{"a", "b", "c"}[i%3])
			defer s.Close()
			for range whole {
				if _, err := s.Take(t.Context(), 1); err != nil {
					t.Error(err)
				}
				r.mu.Lock()
				if r.used > limit {
					t.Errorf("the calls hold %d of %d", r.used, limit)
				}
				r.mu.Unlock()
			}
			s.Keep(whole / 5)
		})
	}
	wg.Wait()
	if r.used != 0 || len(r.held) != 0 || len(r.taking) != 0 || len(r.line) != 0 {
		t.Errorf("after all calls: used %d, held %v, %d take, %d wait", r.used, r.held, len(r.taking), len(r.line))
	}
}

func TestTheOldestCallGetsAllThatOneCallMayHold(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := New(150, 100)
		oldest, next := r.Share("a"), r.Share("b")
		if !take(t, oldest, 10)() || !take(t, next, 50)() {
			t.Fatal("the first steps wait")
		}
		more := take(t, next, 1)
		if more() {
			t.Error("a step got the bytes that the oldest call can still need")
		}
		if !take(t, oldest, 90)() {
			t.Error("the oldest call waits")
		}
		oldest.Keep(20)
		if !more() {
			t.Error("the next call still waits after the oldest gave back its bytes")
		}
		if !take(t, next, 49)() {
			t.Error("the next call is the oldest now, and waits")
		}
	})
}

func TestTheCallerThatHoldsTheLeastIsNext(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := New(200, 100)
		first, second := r.Share("a"), r.Share("a")
		if !take(t, first, 40)() || !take(t, second, 100)() {
			t.Fatal("the first steps wait")
		}
		same := take(t, r.Share("a"), 30)
		synctest.Wait()
		other := take(t, r.Share("b"), 30)
		if same() || other() {
			t.Fatal("a step got room that is not there")
		}
		second.Keep(70)
		if !other() || same() {
			t.Errorf("b has its bytes: %v, and a third call of a: %v; want b first", other(), same())
		}
		second.Close()
		if !same() {
			t.Error("the third call of a still waits")
		}
	})
}

func TestACallThatEndsLeavesTheLine(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := New(100, 100)
		oldest := r.Share("a")
		if !take(t, oldest, 60)() {
			t.Fatal("the first step waits")
		}
		ctx, cancel := context.WithTimeout(t.Context(), time.Second)
		defer cancel()
		ended := r.Share("b")
		if waited, err := ended.Take(ctx, 50); !waited || !errors.Is(err, context.DeadlineExceeded) {
			t.Errorf("Take = %v, %v; want the end of the call after a wait", waited, err)
		}
		ended.Close()
		if !take(t, oldest, 40)() {
			t.Error("the oldest call waits")
		}
		if oldest.Close(); r.used != 0 || len(r.line) != 0 || len(r.taking) != 0 {
			t.Errorf("used %d, %d wait, %d take", r.used, len(r.line), len(r.taking))
		}
	})
}

func TestOneCallNeverHoldsMoreThanTheMost(t *testing.T) {
	r := New(10, 100) // the room has what one call may need
	s := r.Share("a")
	for range 3 {
		if waited, err := s.Take(t.Context(), 70); waited || err != nil {
			t.Fatalf("Take = %v, %v", waited, err)
		}
	}
	if s.held != 100 {
		t.Errorf("the call holds %d, want 100", s.held)
	}
}
