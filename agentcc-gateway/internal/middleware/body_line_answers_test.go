package middleware

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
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

// New bodies of a tenant do not go before an answer of it that waits.
func TestAnswerIsNotBehindTheBodiesThatCameLater(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newMixedCaller(t, 1, 1, 100)
		c.send(t.Context(), "a0", largeBody)
		c.send(context.WithValue(t.Context(), bodyWaitKey{}, bodyWaitsUntilDeadline), "a1", largeBody)
		c.answer(t.Context(), "a")("answer", 1<<20)
		for i := 2; i < 6; i++ {
			c.send(t.Context(), fmt.Sprint("a", i), largeBody)
		}
		c.done("a0", "answer", "a2", "a3", "a4", "a5", "a1")
		c.check("a0 answer a2 a3 a4 a5 a1", "")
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
