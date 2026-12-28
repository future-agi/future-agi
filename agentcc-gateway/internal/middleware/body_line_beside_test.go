package middleware

import (
	"testing"
	"testing/synctest"
	"time"
)

// Sizes of bodies that wait, each much larger than the one before.
const (
	sizeS  = maxSmallBody + 1
	sizeM  = guestShare * sizeS
	sizeL  = guestShare * sizeM
	sizeXL = guestShare * sizeL
)

func TestAMuchSmallerBodyDoesNotWaitForTheEndOfALargeOne(t *testing.T) {
	for name, test := range map[string]func(c *lineCaller, pass func(time.Duration)){
		"it gets its turn beside one that has had its time alone": func(c *lineCaller, pass func(time.Duration)) {
			c.send(c.t.Context(), "a0", sizeM)
			c.send(c.t.Context(), "b1", sizeS+1) // not much smaller
			c.send(c.t.Context(), "c1", sizeS)
			pass(c.line.Alone - time.Millisecond)
			c.check("a0", "")
			pass(time.Millisecond)
			c.check("a0 c1", "")
			c.send(c.t.Context(), "c2", sizeS)
			c.check("a0 c1", "")
			c.done("c1")
			c.check("a0 c1 c2", "")
			c.done("c2")
			c.send(c.t.Context(), "c3", sizeS)
			c.check("a0 c1 c2 c3", "") // one that comes later does not wait at all
			c.done("a0")               // the one beside it holds no place
			c.check("a0 c1 c2 c3 b1", "")
			c.done("c3", "b1")
		},
		"it leaves no place when it is done": func(c *lineCaller, pass func(time.Duration)) {
			c.send(c.t.Context(), "a0", sizeM)
			c.send(c.t.Context(), "b1", sizeM)
			c.send(c.t.Context(), "c1", sizeS)
			pass(c.line.Alone)
			c.done("c1")
			c.check("a0 c1", "")
			c.done("a0")
			c.check("a0 c1 b1", "")
			c.done("b1")
		},
		"it is much smaller than all that are at work": func(c *lineCaller, pass func(time.Duration)) {
			c.send(c.t.Context(), "a0", sizeL)
			c.send(c.t.Context(), "b1", sizeM)
			c.send(c.t.Context(), "c1", sizeM)
			c.send(c.t.Context(), "d1", sizeS)
			pass(c.line.Alone)
			c.check("a0 b1", "")
			pass(c.line.Alone)
			c.check("a0 b1 d1", "")
			c.done("d1", "b1", "c1", "a0")
		},
		"two of them at once": func(c *lineCaller, pass func(time.Duration)) {
			c.send(c.t.Context(), "a0", sizeXL)
			c.send(c.t.Context(), "b1", sizeL)
			c.send(c.t.Context(), "c1", sizeM)
			c.send(c.t.Context(), "d1", sizeS)
			pass(4 * c.line.Alone)
			c.check("a0 b1 c1", "")
			c.done("b1")
			c.check("a0 b1 c1 d1", "")
			c.done("c1", "d1", "a0")
		},
		"a large one keeps its place for a while": func(c *lineCaller, pass func(time.Duration)) {
			c.send(c.t.Context(), "a0", sizeM)
			c.send(c.t.Context(), "b1", sizeM)
			c.send(c.t.Context(), "c1", sizeM)
			pass(c.line.Hold - time.Millisecond)
			c.check("a0", "")
			pass(time.Millisecond)
			c.check("a0 b1", "")
			c.done("a0")
			c.check("a0 b1", "")
			c.done("b1", "c1")
		},
	} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				c := newLineCaller(t, 1, 8)
				test(c, func(d time.Duration) { time.Sleep(d); synctest.Wait() })
				c.empty()
			})
		})
	}
}

// An answer has its place for a short step only, so nothing gets its turn beside one,
// and an answer waits for a place.
func TestAnswersHaveTheirTurnInAPlaceOnly(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newMixedCaller(t, 1, 1, 8)
		c.line.AnswerHold = c.line.Hold
		first, second := c.answer(t.Context(), "a"), c.answer(t.Context(), "b")
		first("a1", sizeM)
		c.send(t.Context(), "c1", sizeS)
		time.Sleep(2 * c.line.Alone)
		synctest.Wait()
		c.check("a1", "")
		c.done("a1", "c1")
		c.send(t.Context(), "a2", sizeM)
		second("b1", sizeS)
		time.Sleep(2 * c.line.Alone)
		synctest.Wait()
		c.check("a1 c1 a2", "")
		c.done("a2", "b1")
		c.empty()
	})
}
