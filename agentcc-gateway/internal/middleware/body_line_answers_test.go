package middleware

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"testing/synctest"
	"time"
)

// answer is one request's answer: each call of step waits for a turn like a body that
// send brought. ctx is the request's.
func (c *lineCaller) answer(ctx context.Context, tenant string) (step func(name string, size int)) {
	turn := c.line.AnswerTurns(withOrgIdentity(httptest.NewRequestWithContext(ctx, http.MethodPost, "/", http.NoBody), tenant).Context())
	return func(name string, size int) {
		go func() {
			leave := turn(size)
			c.mu.Lock()
			defer c.mu.Unlock()
			c.turns, c.leave[name] = append(c.turns, name), leave
		}()
		synctest.Wait()
	}
}

func newMixedCaller(t *testing.T, places, bodies, waiting int) *lineCaller {
	c := newLineCaller(t, places, waiting)
	c.line.bodyPlaces = bodies
	return c
}

// An answer waits as long as it takes, also when its caller leaves, and is never
// refused for the length of the line.
func TestAnswersWaitWithoutALimit(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newMixedCaller(t, 1, 1, 1)
		c.line.Hold = time.Hour
		c.send(t.Context(), "a0", largeBody)
		ctx, cancel := context.WithCancel(t.Context())
		c.answer(ctx, "b")("b1", largeBody)
		for i := range 5 {
			c.answer(t.Context(), "a")(fmt.Sprint("a", i+1), largeBody)
		}
		c.send(t.Context(), "c1", largeBody) // the only place in the line is free
		if rr := c.send(t.Context(), "d1", largeBody); !overloaded(rr) {
			t.Errorf("a second body that waits = %d %s, want it refused", rr.Code, rr.Body)
		}
		cancel()
		time.Sleep(c.line.Wait + time.Second)
		synctest.Wait()
		c.check("a0", "d1 c1")
		c.done("a0", "b1", "a1", "a2", "a3", "a4", "a5")
		c.check("a0 b1 a1 a2 a3 a4 a5", "d1 c1")
		c.empty()
	})
}

// New bodies of a tenant do not go before an answer of it that waits and is as large.
func TestAnswerIsNotBehindTheBodiesThatCameLater(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newMixedCaller(t, 1, 1, 100)
		c.send(t.Context(), "a0", largeBody)
		c.send(context.WithValue(t.Context(), bodyWaitKey{}, bodyWaitsUntilDeadline), "a1", largeBody)
		c.answer(t.Context(), "a")("answer", 1<<20)
		for i := 2; i < 6; i++ {
			c.send(t.Context(), fmt.Sprint("a", i), 1<<20)
		}
		c.done("a0", "answer", "a2", "a3", "a4", "a5", "a1")
		c.check("a0 answer a2 a3 a4 a5 a1", "")
		c.empty()
	})
}

// A small one does not wait for all the large ones of its tenant that are older.
func TestASmallOneGoesBeforeOlderLargeOnes(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newMixedCaller(t, 1, 1, 100)
		for i := range 5 {
			c.answer(t.Context(), "a")(fmt.Sprint("a", i), 9<<20)
		}
		c.send(t.Context(), "abody", 100<<10)
		c.answer(t.Context(), "a")("asmall", 100<<10)
		c.done("a0", "abody", "asmall", "a1", "a2", "a3", "a4")
		c.check("a0 abody asmall a1 a2 a3 a4", "")
		c.empty()
	})
}

// What the large ones did before gives the small ones no more than the last of them did.
func TestSmallOnesSaveNoTurns(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newMixedCaller(t, 1, 1, 1000)
		for range 12 {
			c.answer(t.Context(), "a")("a", 9<<20)
		}
		c.done("a")
		c.send(t.Context(), "asmall", 100<<10)
		c.done("a", "asmall")
		for range 8 {
			c.done("a")
		}
		for range 100 {
			c.send(t.Context(), "asmall", 100<<10)
		}
		c.done("a")
		n := 0
		for ; c.order()[len(c.order())-1] == "asmall"; n++ {
			c.done("asmall")
		}
		if n != 31 {
			t.Errorf("%d small ones went before the next large one, want a third of its size", n)
		}
	})
}

// A small one that is the oldest takes nothing from the part of the small ones.
func TestASmallOldestOneTakesNoTurnsAway(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newMixedCaller(t, 1, 1, 1)
		for _, name := range []string{"large1", "oldest", "large2"} {
			c.answer(t.Context(), "a")(name, map[bool]int{true: 100 << 10, false: 9 << 20}[name == "oldest"])
		}
		for range 40 {
			c.answer(t.Context(), "a")("small", 100<<10)
		}
		c.done("large1", "oldest")
		n := 0
		for ; c.order()[len(c.order())-1] == "small"; n++ {
			c.done("small")
		}
		if n != 31 {
			t.Errorf("%d small ones went before the second large one, want a third of the first", n)
		}
		c.done("large2")
		for range 40 - n {
			c.done("small")
		}
		c.empty()
	})
}

// With two places the large ones get their part too.
func TestSmallOnesLeaveTheMostWithTwoPlaces(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newMixedCaller(t, 2, 1, 1000)
		for i := range 20 {
			c.answer(t.Context(), "a")(fmt.Sprint("large", i), 9<<20)
		}
		for i := range 1000 {
			c.answer(t.Context(), "a")(fmt.Sprint("small", i), 100<<10)
		}
		small, n := 0, 0
		for left := 20; left > 0; n++ {
			if name := c.order()[n]; strings.HasPrefix(name, "large") {
				left--
			} else {
				small++
			}
			c.done(c.order()[n])
		}
		if small < 18*30 || small > 20*31 {
			t.Errorf("%d small ones went while 20 large ones did, want a third of their size", small)
		}
		for ; n < 1020; n++ {
			c.done(c.order()[n])
		}
		c.empty()
	})
}

// A small body that has no place, or that waits until its own deadline, does not go
// before the others of its tenant.
func TestWhichSmallBodiesDoNotGoFirst(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newMixedCaller(t, 2, 1, 100)
		c.line.Hold = time.Hour
		c.send(t.Context(), "abody", 1<<20)
		for i := range 3 {
			c.answer(t.Context(), "a")(fmt.Sprint("a", i), 9<<20)
		}
		c.send(t.Context(), "asmall", largeBody)
		c.done("a0")
		c.check("abody a0 a1", "")
		c.done("a1", "a2")
		c.check("abody a0 a1 a2", "")
		c.send(t.Context(), "alarge", 9<<20)
		c.send(context.WithValue(t.Context(), bodyWaitKey{}, bodyWaitsUntilDeadline), "apatient", largeBody)
		c.done("abody", "asmall", "alarge", "apatient")
		c.check("abody a0 a1 a2 asmall alarge apatient", "")
		c.empty()
	})
}

// However many small ones come, and however slow they are, the large ones of the tenant
// get three quarters of the time.
func TestSmallOnesLeaveTheMostToTheLargeOnes(t *testing.T) {
	for name, slow := range map[string]struct{ large, small time.Duration }{
		"quick":          {},
		"slow small":     {small: 200 * time.Millisecond},
		"all of them so": {large: 900 * time.Millisecond, small: 200 * time.Millisecond},
	} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				c := newMixedCaller(t, 1, 1, 1000)
				const large, small = 9 << 20, 100 << 10
				timeOf := func(size int) time.Duration { return time.Duration(size) * time.Second / bytesPerSecond }
				c.answer(t.Context(), "a")("a", large)
				for range 20 {
					c.answer(t.Context(), "a")("a", large)
				}
				for range 1000 {
					c.answer(t.Context(), "a")("asmall", small)
				}
				var ofLarge, ofSmall time.Duration
				n := 0
				for left := 21; left > 0; n++ {
					if c.order()[n] == "a" {
						time.Sleep(max(slow.large, timeOf(large)))
						ofLarge += max(slow.large, timeOf(large))
						left--
						c.done("a")
						continue
					}
					time.Sleep(max(slow.small, timeOf(small)))
					ofSmall += max(slow.small, timeOf(small))
					c.done("asmall")
				}
				if ofSmall > ofLarge/3+time.Second/2 || ofSmall < ofLarge/6 {
					t.Errorf("the large ones had %v and the small ones %v, want about a third of it", ofLarge, ofSmall)
				}
				for ; n < 1021; n++ {
					c.done("asmall")
				}
				c.empty()
			})
		})
	}
}

// A large body that has waited for half of its time goes before older and cheaper
// answers of its tenant, and is not refused.
func TestALateBodyGoesBeforeOlderAnswers(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newMixedCaller(t, 1, 1, 100)
		c.answer(t.Context(), "a")("a", 1<<20)
		for range 40 {
			c.answer(t.Context(), "a")("a", 1<<20)
		}
		c.send(t.Context(), "abody", 5<<20)
		c.send(context.WithValue(t.Context(), bodyWaitKey{}, bodyWaitsUntilDeadline), "apatient", 5<<20)
		n := 0
		for ; c.order()[n] == "a" && n < 40; n++ {
			time.Sleep(time.Second / 2)
			c.done("a")
		}
		if n != 11 || c.order()[n] != "abody" {
			t.Errorf("after %d answers of half a second: %s, want the body after 11", n, c.order()[n])
		}
		for ; n < 43; n++ {
			c.done(c.order()[n])
		}
		if last := c.order()[42]; last != "apatient" {
			t.Errorf("the last is %s, want the body that waits until its own deadline", last)
		}
		c.empty()
	})
}

// The second step of an answer goes before the first step of a later one.
func TestALaterStepIsAsOldAsItsAnswer(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newMixedCaller(t, 1, 1, 100)
		first := c.answer(t.Context(), "a")
		first("first 1", largeBody)
		c.answer(t.Context(), "a")("second 1", largeBody)
		c.answer(t.Context(), "a")("third 1", largeBody)
		c.done("first 1") // the second has the turn
		first("first 2", largeBody)
		c.done("second 1", "first 2", "third 1")
		c.check("first 1 second 1 first 2 third 1", "")
		c.empty()
	})
}

// Bodies and answers of a tenant count together, and tenants take turns.
func TestTenantsTakeTurnsWithTheirAnswers(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newMixedCaller(t, 1, 1, 100)
		c.answer(t.Context(), "a")("a0", 1<<20)
		for i := 1; i < 5; i++ {
			c.answer(t.Context(), "a")(fmt.Sprint("a", i), 1<<20)
		}
		c.answer(t.Context(), "b")("b1", 1<<20)
		c.send(t.Context(), "b2", 1<<20)
		c.done("a0", "b1", "a1", "b2", "a2", "a3", "a4")
		c.check("a0 b1 a1 b2 a2 a3 a4", "")
		c.empty()
	})
}

// One place stays free of bodies, and an answer can have it.
func TestBodiesLeaveAPlaceToAnswers(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newMixedCaller(t, 2, 1, 100)
		c.line.Hold = time.Hour
		c.send(t.Context(), "a1", largeBody)
		c.send(t.Context(), "a2", largeBody)
		c.check("a1", "")
		c.answer(t.Context(), "b")("b1", largeBody)
		c.answer(t.Context(), "b")("b2", largeBody)
		c.check("a1 b1", "")
		c.done("b1")
		c.check("a1 b1 b2", "") // a2 waits for the place of a body
		c.done("b2")
		c.check("a1 b1 b2", "")
		c.done("a1", "a2")
		c.check("a1 b1 b2 a2", "")
		c.empty()
	})
}

// A slow answer lets the next in, later than a body does.
func TestASlowAnswerLetsTheNextIn(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newMixedCaller(t, 1, 1, 100)
		c.answer(t.Context(), "a")("a1", largeBody)
		c.send(t.Context(), "b1", largeBody)
		time.Sleep(c.line.AnswerHold - time.Millisecond)
		synctest.Wait()
		c.check("a1", "")
		time.Sleep(time.Millisecond)
		synctest.Wait()
		c.check("a1 b1", "")
		c.done("a1", "b1")
		c.empty()
	})
}
