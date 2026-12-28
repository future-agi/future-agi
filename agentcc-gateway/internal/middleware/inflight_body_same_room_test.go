package middleware

import (
	"context"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"
)

// roomTest is a budget in which there are 100 MiB for bodies, and 40 for those of one
// organization. Each has one more MiB in progress all the time, so none gets the extra
// room that is for an organization without another body.
type roomTest struct {
	t *testing.T
	b *bodyBudgetTracker
}

// testRoom runs test at the waits of production.
func testRoom(t *testing.T, name string, test func(r roomTest)) {
	t.Run(name, func(t *testing.T) {
		defer func(wait time.Duration) { bodyBudgetWait = wait }(bodyBudgetWait)
		bodyBudgetWait = 30 * time.Second
		synctest.Test(t, func(t *testing.T) {
			r := roomTest{t, NewBodyBudget(104<<20, 1, 41<<20, 0).tracker}
			for _, org := range []string{"a", "b", "c", "d"} {
				r.b.hold(roomOrg(org), 1<<20)
			}
			defer func() {
				time.Sleep(time.Minute) // each body that waits ends
				synctest.Wait()
				if len(r.b.waiting) != 0 {
					t.Errorf("%d bodies still wait", len(r.b.waiting))
				}
			}()
			test(r)
		})
	})
}

func roomOrg(name string) bodyTenant { return bodyTenant{key: name, hasKey: true} }

// asks lets a body of org that holds own MiB ask for n more, and returns what tells
// whether it is in by now.
func (r roomTest) asks(org string, n, own int64) (in func() bool) {
	var got atomic.Bool
	go func() {
		_, ok := r.b.add(context.Background(), roomOrg(org), n<<20, own<<20)
		got.Store(ok)
	}()
	synctest.Wait()
	return func() bool { synctest.Wait(); return got.Load() }
}

func (r roomTest) in(org string, n int64) {
	r.t.Helper()
	if !r.asks(org, n, 0)() {
		r.t.Fatalf("no room for %d MiB of %s", n, org)
	}
}

func (r roomTest) waits(org string, n int64) (in func() bool) {
	r.t.Helper()
	in = r.asks(org, n, 0)
	if in() {
		r.t.Fatalf("%d MiB of %s did not wait", n, org)
	}
	return in
}

func (r roomTest) done(org string, n int64) { r.b.release(roomOrg(org), n<<20) }

func TestWaitingBodyHoldsBackOnlyWhatWaitsForTheSameRoom(t *testing.T) {
	const old = 12 * time.Second // more than bodyBudgetPriorityAfter

	testRoom(t, "one that waits for its own organization leaves the others alone", func(r roomTest) {
		r.in("a", 40)
		first := r.waits("a", 30)
		r.in("c", 40)
		time.Sleep(old)
		r.in("b", 10)
		next := r.waits("b", 20) // 10 are free
		r.done("c", 40)
		if !next() || first() {
			r.t.Errorf("the body of another organization is in: %v, the older one: %v", next(), first())
		}
	})

	testRoom(t, "and so do the later ones of its organization", func(r roomTest) {
		r.in("a", 20)
		r.in("a", 20)
		first := r.waits("a", 30)
		r.waits("a", 10)
		time.Sleep(old)
		r.done("a", 20) // now the second one fits, but the first does not
		r.in("b", 10)
		r.done("a", 20)
		if !first() {
			r.t.Error("the older body is not in")
		}
	})

	testRoom(t, "it still goes before the later ones of its organization", func(r roomTest) {
		r.in("a", 10)
		r.in("a", 10)
		r.in("a", 10)
		large := r.waits("a", 30)
		time.Sleep(old)
		small := r.waits("a", 10) // fits
		r.done("a", 10)
		r.done("a", 10)
		if !large() || small() {
			r.t.Errorf("the older body is in: %v, the later one: %v", large(), small())
		}
	})

	testRoom(t, "one behind it that waits for the total holds back the others", func(r roomTest) {
		r.in("a", 40)
		r.waits("a", 30)
		r.in("c", 20)
		r.in("c", 20)
		large := r.waits("b", 35)
		time.Sleep(old)
		small := r.waits("d", 20) // fits
		r.done("c", 20)
		if !large() || small() {
			r.t.Errorf("the older body is in: %v, the later one: %v", large(), small())
		}
	})

	testRoom(t, "it holds back the others when its organization has room again", func(r roomTest) {
		r.in("a", 20)
		r.in("a", 20)
		r.in("c", 30)
		r.in("c", 10)
		large := r.waits("a", 25)
		time.Sleep(old)
		r.in("b", 20)
		r.done("a", 20)
		r.in("b", 20)
		r.done("a", 20)           // now it waits for the total, where 20 are free
		small := r.waits("d", 10) // fits
		r.done("c", 10)
		if !large() || small() {
			r.t.Errorf("the older body is in: %v, the later one: %v", large(), small())
		}
	})

	testRoom(t, "it leaves the others alone once a part of another one fills its organization", func(r roomTest) {
		r.in("a", 10) // the first part
		r.in("c", 40)
		r.in("d", 40)
		r.in("b", 10)
		first := r.waits("a", 25)
		time.Sleep(old)
		part, small := r.asks("a", 10, 10), r.waits("b", 5)
		r.done("d", 15)
		if first() || !part() || !small() {
			r.t.Errorf("the older body is in: %v, the part: %v, the body of another organization: %v", first(), part(), small())
		}
	})

	testRoom(t, "bodies that arrive in parts do not keep it out", func(r roomTest) {
		r.in("a", 30)
		r.in("c", 30)
		r.in("d", 5) // the first part of one that began before
		large := r.waits("b", 40)
		time.Sleep(old)
		for range 4 {
			r.waits("d", 5) // the first part of a new one, which fits
			time.Sleep(time.Second)
		}
		if !r.asks("d", 5, 5)() {
			r.t.Error("the one that began before does not go on")
		}
		r.done("d", 10)
		if !large() {
			r.t.Error("the older body is not in")
		}
	})

	for name, org := range map[string]string{"total": "d", "same organization": "b"} {
		testRoom(t, "a body that is partly in memory goes on beside one that waits for the "+name, func(r roomTest) {
			r.in("b", 10) // the first part
			r.in("b", 10)
			r.in("c", 40)
			r.in("a", 15)
			r.waits(org, 35)
			time.Sleep(old)
			r.waits("b", 5) // a new one, which fits
			if !r.asks("b", 5, 10)() {
				r.t.Error("the next part did not get room that is free")
			}
		})
	}
}
