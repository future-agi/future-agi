package middleware

import (
	"bytes"
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"
)

// longRoom is a budget of 160 MiB, and 40 more for organizations inside their share of
// 40. Its bodies have time to wait for 150 seconds, and four of them can.
type longRoom struct {
	t *testing.T
	b *BodyBudget
}

type longBody struct {
	in, out, cancel func() bool // it is in, it was refused, its caller leaves
	done            func()
}

func testLongRoom(t *testing.T, name string, test func(r longRoom)) {
	t.Run(name, func(t *testing.T) {
		defer func(wait time.Duration) { bodyBudgetWait = wait }(bodyBudgetWait)
		bodyBudgetWait = 30 * time.Second
		synctest.Test(t, func(t *testing.T) {
			r := longRoom{t, NewBodyBudget(160<<20, 40<<20, 80<<20, 16)}
			test(r)
			time.Sleep(5 * time.Minute) // each body that waits ends
			synctest.Wait()
			if tracker := r.b.tracker; len(tracker.waiting) != 0 {
				t.Errorf("%d bodies still wait", len(tracker.waiting))
			}
		})
	})
}

func (r longRoom) send(org string, mib int64) longBody {
	return r.call(org, "/v1/chat/completions", http.NoBody, mib<<20, nil)
}

// call sends a body of length bytes, or a chunked one for -1. It is in when the handler
// runs, and work, if there is one, has returned true.
func (r longRoom) call(org, path string, body io.Reader, length int64, work func(*http.Request) bool) longBody {
	ctx, cancel := context.WithTimeout(r.t.Context(), 300*time.Second)
	var in, out atomic.Bool
	end := make(chan struct{})
	h := WaitForHalfOfTheTime(r.b.Limit(0)(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
		if work != nil && !work(r) {
			return
		}
		in.Store(true)
		select {
		case <-end:
		case <-r.Context().Done():
		}
	})))
	req := withOrgIdentity(httptest.NewRequestWithContext(ctx, http.MethodPost, path, body), org)
	req.ContentLength = length
	go func() {
		defer cancel()
		h.ServeHTTP(httptest.NewRecorder(), req)
		out.Store(!in.Load())
	}()
	synctest.Wait()
	return longBody{
		in:     func() bool { synctest.Wait(); return in.Load() },
		out:    func() bool { synctest.Wait(); return out.Load() },
		cancel: func() bool { cancel(); synctest.Wait(); return true },
		done:   func() { close(end); synctest.Wait() },
	}
}

// more is work that needs mib more for the entries of the body.
func more(mib int64) func(*http.Request) bool {
	return func(r *http.Request) bool {
		room := r.Context().Value(bodyRoomKey{}).(*bodyRoom)
		_, ok := room.add(r.Context(), mib<<20, room.charged.Load(), nil)
		if ok {
			room.charged.Add(mib << 20)
		}
		return ok
	}
}

func (r longRoom) in(org string, mib int64) longBody {
	r.t.Helper()
	b := r.send(org, mib)
	if !b.in() {
		r.t.Fatalf("no room for %d MiB of %s", mib, org)
	}
	return b
}

func (r longRoom) waits(org string, mib int64) longBody {
	r.t.Helper()
	b := r.send(org, mib)
	if b.in() || b.out() {
		r.t.Fatalf("%d MiB of %s did not wait", mib, org)
	}
	return b
}

func (r longRoom) want(what string, got bool) {
	r.t.Helper()
	if !got {
		r.t.Error(what)
	}
}

func TestBodyThatWaitsLongTakesNothingFromOthers(t *testing.T) {
	const late = 31 * time.Second // more than bodyBudgetWait

	testLongRoom(t, "it gets in while its request has time", func(r longRoom) {
		a, b := r.in("a", 80), r.in("b", 80)
		one := r.waits("c", 80)
		time.Sleep(time.Second) // they are late one after the other
		two := r.waits("d", 80)
		time.Sleep(148 * time.Second)
		a.done()
		r.want("the first is not in", one.in())
		time.Sleep(3 * time.Second)
		b.done()
		r.want("the second is not refused", two.out())
		one.done()
	})

	testLongRoom(t, "it holds nobody back", func(r longRoom) {
		a, b := r.in("a", 80), r.in("b", 70)
		big := r.waits("c", 80)
		time.Sleep(late)
		small := r.in("d", 10)
		r.want("the large body is in", !big.in())
		for _, o := range []longBody{a, b, small} {
			o.done()
		}
		r.want("the large body is not in", big.in())
		big.done()
	})

	testLongRoom(t, "later ones go first", func(r longRoom) {
		a, b := r.in("a", 80), r.in("b", 80)
		first := r.waits("c", 70)
		time.Sleep(late)
		next := r.waits("d", 70)
		a.done()
		r.want("the later one is not in", next.in())
		r.want("the late one is in", !first.in())
		r.in("a", 30).done()
		b.done()
		r.want("the late one is not in", first.in())
		first.done()
		next.done()
	})

	testLongRoom(t, "and so do those that came before it was late", func(r longRoom) {
		loan := r.b.Loan(160*plannedPerByte<<20, 8)
		a, b := r.in("a", 80), r.in("b", 60)
		first := r.waits("c", 70)
		time.Sleep(20 * time.Second)
		next := r.waits("d", 70)
		time.Sleep(late - 20*time.Second)
		r.want("an answer borrows while the later one waits", !loan.Lend(plannedPerByte<<20))
		b.done()
		r.want("the later one is not in", next.in())
		r.want("the late one is in", !first.in())
		a.done()
		r.want("the late one is not in", first.in())
		first.done()
		next.done()
	})

	testLongRoom(t, "it gets in beside a flow of later ones that leaves room", func(r longRoom) {
		a, b := r.in("a", 80), r.in("b", 80)
		first := r.waits("c", 60)
		time.Sleep(late)
		a.done() // first gets in now, or never while the flow goes on
		b.done()
		var flow []longBody
		for range 20 {
			flow = append(flow, r.in("d", 10))
			time.Sleep(time.Second)
			if len(flow) > 3 {
				flow[len(flow)-4].done()
			}
		}
		r.want("the late one is not in", first.in())
		for _, o := range flow[17:] {
			o.done()
		}
		first.done()
	})

	testLongRoom(t, "a new body gets its place", func(r longRoom) {
		a, b := r.in("a", 80), r.in("b", 80)
		var c []longBody
		for _, org := range []string{"c", "c", "d", "d"} {
			c = append(c, r.waits(org, 50))
			time.Sleep(time.Millisecond) // they are late one after the other
		}
		r.want("a fifth body waits", r.send("e", 50).out())
		time.Sleep(late)
		e := r.waits("e", 50)
		r.want("the newest one is not refused", c[3].out())
		f := r.waits("c", 50) // one of its own organization, which has its half
		r.want("the newest one of its organization is not refused", c[1].out() && !c[0].out() && !c[2].out())
		a.done()
		b.done()
		for _, o := range []longBody{e, f, c[0], c[2]} {
			r.want("one that still waits is not in", o.in())
			o.done()
		}
	})

	testLongRoom(t, "answers borrow beside it", func(r longRoom) {
		loan := r.b.Loan(160*plannedPerByte<<20, 8)
		a, b := r.in("a", 80), r.in("b", 60)
		big := r.waits("c", 80)
		r.want("an answer borrows while a body waits", !loan.Lend(plannedPerByte<<20))
		time.Sleep(late)
		r.want("no answer borrows", loan.Lend(plannedPerByte<<20))
		loan.GiveBack(plannedPerByte << 20)
		a.done()
		r.want("the large body is not in", big.in())
		b.done()
		big.done()
	})

	testLongRoom(t, "one that holds a part gives it back after the shortest wait", func(r longRoom) {
		a, b := r.in("a", 80), r.in("b", 50)
		big := r.call("c", "/v1/chat/completions", http.NoBody, 30<<20, more(50))
		next := r.waits("d", 45)
		time.Sleep(29 * time.Second)
		r.want("it does not wait for its entries", !big.in() && !big.out() && !next.in())
		time.Sleep(2 * time.Second)
		r.want("it still waits", big.out())
		r.want("the next one is not in", next.in())
		for _, o := range []longBody{a, b, next} {
			o.done()
		}
	})

	testLongRoom(t, "its place is free when its caller leaves", func(r longRoom) {
		a, b := r.in("a", 80), r.in("b", 80)
		first := r.waits("c", 50)
		time.Sleep(late)
		first.cancel()
		r.want("it still waits", first.out() && len(r.b.tracker.waiting) == 0)
		a.done()
		b.done()
	})
}

func TestSmallPartOfTheRoomIsForBodiesThatPassAnOlderOne(t *testing.T) {
	const old = 11 * time.Second // more than bodyBudgetPriorityAfter

	testLongRoom(t, "beside one that is over the share of its organization", func(r longRoom) {
		a, b, c := r.in("a", 80), r.in("b", 59), r.in("c", 1)
		big := r.waits("c", 79)
		time.Sleep(old)
		one, two := r.in("d", 10), r.in("d", 10)
		three := r.waits("d", 10)
		one.done() // those in progress count, and not all that passed
		r.want("the third does not pass", three.in())
		b.done()
		r.want("the older body waits for those that passed it", big.in())
		for _, o := range []longBody{a, c, two, three, big} {
			o.done()
		}
		r.want("something is still counted", r.b.tracker.passed == 0 && r.b.tracker.total == 0)
	})

	testLongRoom(t, "and not beside one inside the share of its organization", func(r longRoom) {
		a, b, c, d := r.in("a", 80), r.in("b", 80), r.in("c", 10), r.in("d", 15)
		big := r.waits("c", 20)
		time.Sleep(old)
		one := r.waits("d", 1)
		b.done()
		r.want("the older body is not in", big.in())
		r.want("the other one is not in", one.in())
		for _, o := range []longBody{a, c, d, one, big} {
			o.done()
		}
	})

	testLongRoom(t, "and not beside a second one that is inside it", func(r longRoom) {
		a, b, c := r.in("a", 80), r.in("b", 80), r.in("f", 1)
		big := r.waits("c", 80)
		one := r.waits("e", 40)
		time.Sleep(old)
		two := r.waits("d", 1)
		c.done()
		a.done()
		r.want("the older bodies are not in", big.in() && one.in())
		b.done()
		r.want("the last one is not in", two.in())
		for _, o := range []longBody{big, one, two} {
			o.done()
		}
	})

	testLongRoom(t, "and what they need for their entries counts", func(r longRoom) {
		a, b, c := r.in("a", 80), r.in("b", 59), r.in("c", 1)
		big := r.waits("c", 79)
		time.Sleep(old)
		one := r.call("d", "/v1/chat/completions", http.NoBody, 5<<20, more(10))
		r.want("it does not pass", one.in())
		b.done()
		r.want("the older body waits for those entries", big.in())
		for _, o := range []longBody{a, c, one, big} {
			o.done()
		}
		r.want("something is still counted", r.b.tracker.passed == 0 && r.b.tracker.total == 0)
	})

	testLongRoom(t, "and only for those that take no more later", func(r longRoom) {
		a, b, c := r.in("a", 80), r.in("b", 59), r.in("c", 1)
		big := r.waits("c", 79)
		time.Sleep(old)
		chunked := r.call("d", "/v1/chat/completions", bytes.NewReader(make([]byte, 1<<20)), -1, func(r *http.Request) bool {
			_, err := io.Copy(io.Discard, r.Body)
			return err == nil
		})
		batch := r.call("e", batchRoute, http.NoBody, 1<<20, nil)
		r.want("the chunked body or the batch passes", !chunked.in() && !chunked.out() && !batch.in() && !batch.out())
		b.done()
		r.want("not all are in", big.in() && chunked.in() && batch.in())
		for _, o := range []longBody{a, c, big, chunked, batch} {
			o.done()
		}
	})

	testLongRoom(t, "and only for organizations inside their share", func(r longRoom) {
		a, b, d := r.in("a", 80), r.in("b", 20), r.in("d", 35)
		big := r.waits("c", 80)
		time.Sleep(old)
		r.want("a body over the share passes", !r.send("d", 6).in())
		r.in("d", 5).done()
		for _, o := range []longBody{a, b, d} {
			o.done()
		}
		r.want("the older body is not in", big.in())
		big.done()
	})
}

func TestWaitEndsAtHalfOfTheTime(t *testing.T) {
	const s = time.Second
	for name, tc := range map[string]struct{ limit, late, want time.Duration }{
		"the first wait":                      {300 * s, 0, 150 * s},
		"a short limit":                       {40 * s, 0, 30 * s},
		"no limit":                            {0, 0, 30 * s},
		"a second wait ends at that moment":   {300 * s, 100 * s, 50 * s},
		"a late second wait has the shortest": {300 * s, 145 * s, 30 * s},
	} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				ctx, cancel := context.WithCancel(t.Context())
				if tc.limit > 0 {
					ctx, cancel = context.WithTimeout(t.Context(), tc.limit)
				}
				defer cancel()
				r := httptest.NewRequestWithContext(ctx, http.MethodPost, "/", http.NoBody)
				WaitForHalfOfTheTime(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
					time.Sleep(tc.late)
					if got := longestWait(r.Context(), 30*s); got != tc.want {
						t.Errorf("the wait is %v, want %v", got, tc.want)
					}
				})).ServeHTTP(httptest.NewRecorder(), r)
			})
		})
	}
}

// The wait for the turn ends when the wait for room would.
func TestTheWaitForTheTurnHasTheSameEnd(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newLineCaller(t, 1, 8)
		c.line.Hold = time.Hour
		c.send(t.Context(), "a1", sizeS)
		ctx, cancel := context.WithTimeout(t.Context(), 300*time.Second)
		defer cancel()
		r := httptest.NewRequestWithContext(ctx, http.MethodPost, "/", http.NoBody)
		WaitForHalfOfTheTime(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
			time.Sleep(100 * time.Second)
			c.send(r.Context(), "b1", sizeS)
		})).ServeHTTP(httptest.NewRecorder(), r)
		time.Sleep(49 * time.Second)
		synctest.Wait()
		c.check("a1", "")
		time.Sleep(time.Second)
		synctest.Wait()
		c.check("a1", "b1")
		c.done("a1")
		c.empty()
	})
}

// When all places are taken, a new body gets that of one that has waited for the
// shortest time, and none before.
func TestTheLongerWaitForTheTurnTakesNoPlace(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newLineCaller(t, 1, 2)
		c.line.Hold = time.Hour
		ctx, cancel := context.WithTimeout(t.Context(), 300*time.Second)
		defer cancel()
		c.send(ctx, "a1", sizeS)
		r := httptest.NewRequestWithContext(ctx, http.MethodPost, "/", http.NoBody)
		WaitForHalfOfTheTime(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
			c.send(r.Context(), "b1", sizeS)
			time.Sleep(time.Second)
			c.send(r.Context(), "c1", sizeS)
			time.Sleep(c.line.Wait - 2*time.Second)
			c.send(r.Context(), "d1", sizeS)
			c.check("a1", "d1")
			time.Sleep(time.Second)
			c.send(r.Context(), "e1", sizeS)
			c.check("a1", "d1 b1")
			time.Sleep(time.Second)
			c.send(r.Context(), "f1", sizeS)
			c.check("a1", "d1 b1 c1")
		})).ServeHTTP(httptest.NewRecorder(), r)
		c.done("a1", "e1", "f1")
		c.empty()
	})
}

// Of more than one such body the newest goes, and none that has waited for less, also
// when its organization has the most there.
func TestABodyThatHasWaitedLongGivesItsPlaceFirst(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newLineCaller(t, 1, 4)
		c.line.Hold = time.Hour
		ctx, cancel := context.WithTimeout(t.Context(), 300*time.Second)
		defer cancel()
		r := httptest.NewRequestWithContext(ctx, http.MethodPost, "/", http.NoBody)
		WaitForHalfOfTheTime(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
			c.send(r.Context(), "a0", sizeS)
			c.send(r.Context(), "a1", sizeS)
			time.Sleep(time.Second)
			c.send(r.Context(), "a2", sizeS)
			time.Sleep(c.line.Wait)
			c.send(r.Context(), "a3", sizeS)
			c.send(r.Context(), "b1", sizeS)
			c.check("a0", "")
			c.send(r.Context(), "c1", sizeS)
			c.check("a0", "a2")
			c.send(r.Context(), "d1", sizeS)
			c.check("a0", "a2 a1")
			c.send(r.Context(), "e1", sizeS)
			c.check("a0", "a2 a1 e1")
		})).ServeHTTP(httptest.NewRecorder(), r)
		c.done("a0", "b1", "c1", "d1", "a3")
		c.empty()
	})
}
