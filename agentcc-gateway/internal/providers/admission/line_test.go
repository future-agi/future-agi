package admission

import (
	"context"
	"fmt"
	"math/rand/v2"
	"slices"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// lineOf returns a full entry of size slots, all held by holder, and a function that
// puts a call of a caller in line and returns once it waits. served tells the calls
// that got a slot, in that order.
func lineOf(t *testing.T, size int, holder string) (l *Limiter, wait func(caller string), served chan string) {
	t.Helper()
	l = New(entryName(t), size, 10*time.Second)
	t.Cleanup(l.Close)
	for range size {
		if err := l.Acquire(WithCaller(context.Background(), holder)); err != nil {
			t.Fatal(err)
		}
	}
	served = make(chan string, 64)
	return l, func(caller string) {
		t.Helper()
		before := l.Queued()
		go func() {
			if l.Acquire(WithCaller(context.Background(), caller)) == nil {
				served <- caller
			}
		}()
		waitFor(t, func() bool { return l.Queued() == before+1 })
	}, served
}

func waitFor(t *testing.T, done func() bool) {
	t.Helper()
	for end := time.Now().Add(5 * time.Second); !done(); time.Sleep(time.Millisecond) {
		if time.Now().After(end) {
			t.Fatal("not within 5s")
		}
	}
}

func next(t *testing.T, served chan string) string {
	t.Helper()
	select {
	case caller := <-served:
		return caller
	case <-time.After(5 * time.Second):
		t.Fatal("no waiting call got the slot")
		return ""
	}
}

func TestAFreedSlotGoesToTheCallerThatHoldsTheFewest(t *testing.T) {
	for _, c := range []struct {
		name  string
		slots int
		line  []string
		want  []string // one slot of "busy" is given back for each
	}{
		{"the calls of one caller are served in their order", 2, []string{"busy", "busy"}, []string{"busy", "busy"}},
		{"a caller with no slot goes before the older calls of the busy one", 3, []string{"busy", "busy", "other"}, []string{"other", "busy"}},
		{"of callers that hold as few, the oldest call goes first", 4, []string{"b", "a", "b", "a"}, []string{"b", "a", "b", "a"}},
		{"each caller gets its first slot before one gets a second", 4, []string{"a", "a", "a", "b"}, []string{"a", "b", "a"}},
		{"calls that name nobody are one caller", 4, []string{"", "", "a"}, []string{"", "a", ""}},
	} {
		t.Run(c.name, func(t *testing.T) {
			l, wait, served := lineOf(t, c.slots, "busy")
			for _, caller := range c.line {
				wait(caller)
			}
			var got []string
			for range c.want {
				l.Release(WithCaller(context.Background(), "busy"))
				got = append(got, next(t, served))
			}
			if !slices.Equal(got, c.want) {
				t.Errorf("served %q, want %q", got, c.want)
			}
			if l.InFlight() != c.slots {
				t.Errorf("%d slots taken, want all %d", l.InFlight(), c.slots)
			}
		})
	}
}

func TestACallThatLeavesTheLineTakesNoSlot(t *testing.T) {
	for _, c := range []struct {
		name  string
		limit time.Duration // of the call
		wait  time.Duration // of the entry
		busy  bool
	}{
		{"its caller left", 10 * time.Millisecond, time.Minute, false},
		{"the wait of the entry ended", time.Minute, 10 * time.Millisecond, true},
	} {
		t.Run(c.name, func(t *testing.T) {
			l := New(entryName(t), 1, c.wait)
			defer l.Close()
			holder := WithCaller(context.Background(), "busy")
			if err := l.Acquire(holder); err != nil {
				t.Fatal(err)
			}
			ctx, cancel := context.WithTimeout(WithCaller(context.Background(), "gone"), c.limit)
			defer cancel()
			if err := l.Acquire(ctx); err == nil || models.IsProviderBusy(err) != c.busy {
				t.Fatalf("err %v; provider_busy wanted: %t", err, c.busy)
			}
			if l.Queued() != 0 || len(l.callers) != 1 {
				t.Errorf("%d calls and %d callers after the call left, want 0 and the holder", l.Queued(), len(l.callers))
			}
			l.Release(holder)
			if l.InFlight() != 0 || len(l.callers) != 0 {
				t.Errorf("%d slots taken by %d callers, want none", l.InFlight(), len(l.callers))
			}
		})
	}
}

// A slot can come at the moment a call stops waiting. It must not be lost, nor be
// counted twice.
func TestNoSlotIsLostWhenCallsLeave(t *testing.T) {
	const slots = 4
	l := New(entryName(t), slots, 2*time.Millisecond)
	defer l.Close()
	var running, most, served atomic.Int32
	var wg sync.WaitGroup
	for i := range 40 {
		wg.Go(func() {
			for range 100 {
				ctx, cancel := context.WithTimeout(WithCaller(context.Background(), fmt.Sprint(i%5)), time.Duration(rand.IntN(3000))*time.Microsecond)
				if l.Acquire(ctx) == nil {
					n := running.Add(1)
					for m := most.Load(); n > m && !most.CompareAndSwap(m, n); m = most.Load() {
					}
					served.Add(1)
					time.Sleep(time.Duration(rand.IntN(500)) * time.Microsecond)
					running.Add(-1)
					l.Release(ctx)
				}
				cancel()
			}
		})
	}
	wg.Wait()
	if most.Load() > slots || served.Load() == 0 {
		t.Errorf("%d calls at once on %d slots, %d served", most.Load(), slots, served.Load())
	}
	if l.InFlight() != 0 || l.Queued() != 0 || len(l.callers) != 0 {
		t.Errorf("at the end %d slots taken, %d calls in line, %d callers", l.InFlight(), l.Queued(), len(l.callers))
	}
}

func TestACallerWithNoSlotGivesNoneBack(t *testing.T) {
	l := New(entryName(t), 2, time.Second)
	defer l.Close()
	a, b := WithCaller(context.Background(), "a"), WithCaller(context.Background(), "b")
	if l.Acquire(a) != nil || l.Acquire(b) != nil {
		t.Fatal("no slot")
	}
	l.Release(a)
	l.Release(a)
	if l.InFlight() != 1 {
		t.Errorf("%d slots taken, want b's", l.InFlight())
	}
}
