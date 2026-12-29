package middleware

import (
	"context"
	"fmt"
	"math/rand/v2"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

const largeBody = maxSmallBody + 1

// lineCaller sends bodies to a line and notes in which order they had their turn.
type lineCaller struct {
	t     *testing.T
	line  *BodyLine
	mu    sync.Mutex
	turns []string
	left  []string // refused or ended
	leave map[string]func()
}

func newLineCaller(t *testing.T, places, waiting int) *lineCaller {
	return &lineCaller{t: t, line: NewBodyLine(places, places, waiting, 0), leave: map[string]func(){}}
}

// send returns once the body has its turn, waits or was refused. The tenant of a
// name like "a1" is "a".
func (c *lineCaller) send(ctx context.Context, name string, size int) *httptest.ResponseRecorder {
	r := httptest.NewRequestWithContext(ctx, http.MethodPost, "/v1/chat/completions", http.NoBody)
	if r.Context().Value(keyIdentityContextKey{}) == nil {
		r = withOrgIdentity(r, name[:1])
	}
	rr := httptest.NewRecorder()
	go func() {
		_, leave, ok := c.line.Enter(rr, r, make([]byte, size))
		c.mu.Lock()
		defer c.mu.Unlock()
		if !ok {
			c.left = append(c.left, name)
			return
		}
		c.turns, c.leave[name] = append(c.turns, name), leave
	}()
	synctest.Wait()
	return rr
}

// done ends the decoding of the bodies in turn.
func (c *lineCaller) done(names ...string) {
	c.t.Helper()
	for _, name := range names {
		c.mu.Lock()
		leave := c.leave[name]
		c.mu.Unlock()
		if leave == nil {
			c.t.Fatalf("%s had no turn; turns %v, left %v", name, c.turns, c.left)
		}
		leave()
		synctest.Wait()
	}
}

// order is the bodies that had their turn so far.
func (c *lineCaller) order() []string {
	c.mu.Lock()
	defer c.mu.Unlock()
	return slices.Clone(c.turns)
}

func (c *lineCaller) check(turns, left string) {
	c.t.Helper()
	c.mu.Lock()
	defer c.mu.Unlock()
	if got := strings.Join(c.turns, " "); got != turns {
		c.t.Errorf("turns = %q, want %q", got, turns)
	}
	if got := strings.Join(c.left, " "); got != left {
		c.t.Errorf("without a turn = %q, want %q", got, left)
	}
}

// empty: nothing is left of the calls that ended.
func (c *lineCaller) empty() {
	c.t.Helper()
	c.line.mu.Lock()
	defer c.line.mu.Unlock()
	if c.line.taken != 0 || c.line.guests != 0 || len(c.line.bodies) != 0 || len(c.line.waiting) != 0 || len(c.line.tenants) != 0 {
		c.t.Errorf("the line keeps %d places, %d guests, %d bodies at work, %d waiting, %d tenants", c.line.taken, c.line.guests, len(c.line.bodies), len(c.line.waiting), len(c.line.tenants))
	}
}

func overloaded(rr *httptest.ResponseRecorder) bool {
	return rr.Code == http.StatusServiceUnavailable && rr.Header().Get("Retry-After") == "1" && strings.Contains(rr.Body.String(), `"server_overloaded"`)
}

func TestBodyLineSmallBodiesDoNotWait(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newLineCaller(t, 1, 8)
		c.send(t.Context(), "a1", largeBody)
		c.send(t.Context(), "b1", largeBody)
		c.send(t.Context(), "b2", maxSmallBody)
		c.send(t.Context(), "b3", 0)
		c.check("a1 b2 b3", "")
		c.done("b2", "b3") // gives nothing back
		c.check("a1 b2 b3", "")
		c.done("a1", "b1")
		c.empty()
	})
}

// The turn goes by bytes, not by calls or by who came first.
func TestBodyLineTurnGoesToTheLeastWork(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newLineCaller(t, 1, 100)
		c.send(t.Context(), "a0", 100<<10)
		for i := 1; i <= 3; i++ {
			c.send(t.Context(), fmt.Sprint("a", i), 100<<10)
		}
		for i := 1; i <= 7; i++ {
			c.send(t.Context(), fmt.Sprint("b", i), 40<<10)
		}
		for i := range 11 {
			c.done(c.order()[i])
		}
		c.check("a0 b1 a1 b2 b3 a2 b4 b5 a3 b6 b7", "")
		c.empty()
	})
}

// A tenant that was away is not owed the turns of that time, and one that sends
// its bodies one after the other keeps the work it had.
func TestBodyLineAPauseSavesNoTurns(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newLineCaller(t, 1, 100)
		c.send(t.Context(), "a0", 1<<20)
		for i := 1; i <= 4; i++ {
			c.send(t.Context(), fmt.Sprint("a", i), 1<<20)
		}
		for i := 1; i <= 4; i++ { // came later, starts where a is
			c.send(t.Context(), fmt.Sprint("b", i), 1<<20)
		}
		for i := range 9 {
			c.done(c.order()[i])
		}
		c.check("a0 b1 a1 b2 a2 b3 a3 b4 a4", "")
		c.empty()
	})
	synctest.Test(t, func(t *testing.T) {
		c := newLineCaller(t, 1, 100)
		c.send(t.Context(), "a0", 100<<10)
		c.send(t.Context(), "s1", 10<<20)
		for i := 1; i <= 4; i++ {
			c.send(t.Context(), fmt.Sprint("a", i), 100<<10)
		}
		c.done("a0") // s starts where a is, and a had the last turn
		c.done("s1")
		c.send(t.Context(), "s2", 10<<20) // between two bodies, s has none here
		c.done("a1", "a2", "a3", "a4", "s2")
		c.check("a0 s1 a1 a2 a3 a4 s2", "")
		c.empty()
	})
}

// A body that keeps the others waiting for long costs its time and not only its size:
// a tenant with slow small bodies does not take the turns of one with large ones.
func TestBodyLineSlowBodiesCostTheirTime(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newLineCaller(t, 1, 100)
		c.send(t.Context(), "a0", largeBody)
		for i := 1; i <= 8; i++ {
			c.send(t.Context(), fmt.Sprint("a", i), largeBody)
		}
		for i := 1; i <= 4; i++ {
			c.send(t.Context(), fmt.Sprint("b", i), 1<<20)
		}
		for i := 0; len(c.order()) < 9; i++ {
			if name := c.order()[i]; name[0] == 'a' {
				time.Sleep(c.line.Hold)
				synctest.Wait()
			} else {
				c.done(name)
			}
		}
		if got := strings.Join(c.order()[:6], " "); got != "a0 b1 b2 b3 b4 a1" {
			t.Errorf("turns = %q, want those of b after the first slow body of a", got)
		}
		time.Sleep(time.Minute)
		synctest.Wait()
		c.empty()
	})
}

// The line remembers a tenant that left while it is ahead of the others, and
// forgets it as soon as they have caught up, also when the line is never empty.
func TestBodyLineForgetsTenants(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newLineCaller(t, 2, 8)
		c.line.Hold = time.Hour
		c.send(t.Context(), "z0", largeBody)
		for i := range 500 {
			name := fmt.Sprint("a", i)
			c.send(context.WithValue(t.Context(), keyIdentityContextKey{}, auth.Identity{OrgID: name}), name, largeBody)
			c.done(name)
		}
		if n := len(c.line.tenants); n != 501 {
			t.Errorf("%d tenants, want the one that is here and 500 that are ahead of it", n)
		}
		c.send(t.Context(), "z1", 1<<20)
		c.done("z1")
		if n := len(c.line.tenants); n != 1 {
			t.Errorf("%d tenants, want only the one that is here", n)
		}
		c.done("z0")
		c.empty()
	})
}

// One tenant fills the line. Each other one gets a place in it, up to its share,
// and the newest body of the first one goes, with an answer to send it again.
func TestBodyLineFullLineMakesRoom(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newLineCaller(t, 1, 128)
		c.send(t.Context(), "a0", largeBody)
		answers := map[string]*httptest.ResponseRecorder{}
		for i := 1; i <= 128; i++ {
			name := fmt.Sprint("a", i)
			answers[name] = c.send(t.Context(), name, largeBody)
		}
		c.check("a0", "")
		if rr := c.send(t.Context(), "a129", largeBody); !overloaded(rr) {
			t.Errorf("its own next body = %d %s, want 503 server_overloaded with Retry-After", rr.Code, rr.Body)
		}
		c.check("a0", "a129")
		var want []string
		for i := 1; i <= 64; i++ {
			c.send(t.Context(), fmt.Sprint("b", i), largeBody)
			want = append(want, fmt.Sprint("a", 129-i))
		}
		if !slices.Equal(c.left[1:], want) {
			t.Errorf("lost their place: %v, want the newest of a first, 64 bodies", c.left)
		}
		for _, name := range want {
			if !overloaded(answers[name]) {
				t.Errorf("%s = %d %s, want 503 server_overloaded with Retry-After", name, answers[name].Code, answers[name].Body)
			}
		}
		// 64 each: b takes no more from a.
		c.send(t.Context(), "b65", largeBody)
		if last := c.left[len(c.left)-1]; last != "b65" {
			t.Errorf("%s left for the 65th body of b", last)
		}
		// c takes from both, and nobody ends up with less than it has.
		for i := 1; i <= 43; i++ {
			c.send(t.Context(), fmt.Sprint("c", i), largeBody)
		}
		for name, tenant := range c.line.tenants {
			if tenant.waiting < 42 || tenant.waiting > 43 {
				t.Errorf("%s has %d bodies in the line, want a third", name, tenant.waiting)
			}
		}
		for i := 0; i < len(c.order()); i++ {
			c.done(c.order()[i])
		}
		c.empty()
	})
}

// The backend's own key carries the calls of many customers.
func TestBodyLineBackendKeepsHalf(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newLineCaller(t, 1, 8)
		backend := context.WithValue(t.Context(), keyIdentityContextKey{}, auth.Identity{KeyID: "k", Internal: true, FromConfig: true})
		c.send(t.Context(), "a0", largeBody)
		for i := 1; i <= 8; i++ {
			c.send(backend, fmt.Sprint("k", i), largeBody)
		}
		for i := 1; i <= 6; i++ {
			c.send(t.Context(), fmt.Sprint(string(rune('a'+i)), 1), largeBody)
		}
		c.check("a0", "k8 k7 k6 k5 f1 g1")
		for i := 0; i < len(c.order()); i++ {
			c.done(c.order()[i])
		}
		c.empty()
	})
}

// Beside four customers the backend gets every second turn, not every fifth.
func TestBodyLineBackendGetsHalfOfTheTurns(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newLineCaller(t, 1, 100)
		backend := context.WithValue(t.Context(), keyIdentityContextKey{}, auth.Identity{KeyID: "k", Internal: true, FromConfig: true})
		c.send(t.Context(), "z0", largeBody)
		for i := range 20 {
			c.send(backend, fmt.Sprint("k", i), 100<<10)
			for _, org := range []string{"a", "b", "c", "d"} {
				c.send(t.Context(), fmt.Sprint(org, i), 100<<10)
			}
		}
		c.done("z0")
		for i := 1; i <= 32; i++ {
			c.done(c.order()[i])
		}
		ofBackend := 0
		for _, name := range c.order()[1:33] {
			if name[0] == 'k' {
				ofBackend++
			}
		}
		if ofBackend < 14 || ofBackend > 18 {
			t.Errorf("the backend had %d of 32 turns, want about half: %v", ofBackend, c.order())
		}
		for i := 33; i < len(c.order()); i++ {
			c.done(c.order()[i])
		}
		c.empty()
	})
}

// Nobody sends a refused batch item again: it takes no place from the others,
// never loses its own, waits past the time of the others and lets them go first.
func TestBodyLineBatchItems(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newLineCaller(t, 1, 2)
		c.line.Hold = time.Hour
		item := func(name string) {
			ctx, cancel := context.WithTimeout(t.Context(), time.Minute)
			t.Cleanup(cancel)
			BodyWaitsForRoom(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
				c.send(r.Context(), name, largeBody)
			})).ServeHTTP(nil, httptest.NewRequestWithContext(ctx, http.MethodPost, "/", http.NoBody))
		}
		c.send(t.Context(), "a0", largeBody)
		for i := 1; i <= 5; i++ {
			item(fmt.Sprint("a", i))
		}
		c.send(t.Context(), "a6", largeBody)
		c.send(t.Context(), "a7", largeBody)
		c.check("a0", "")
		c.send(t.Context(), "b1", largeBody)
		c.check("a0", "a7")
		c.done("a0", "b1", "a6")
		c.check("a0 b1 a6 a1", "a7")
		c.send(t.Context(), "a8", largeBody)
		time.Sleep(c.line.Wait)
		synctest.Wait()
		c.check("a0 b1 a6 a1", "a7 a8")
		c.done("a1")
		time.Sleep(time.Minute - c.line.Wait)
		synctest.Wait()
		slices.Sort(c.left[2:]) // the items end at the same time
		c.check("a0 b1 a6 a1 a2", "a7 a8 a3 a4 a5")
		c.done("a2")
		c.empty()
	})
}

// A body that was in memory before it came here waits like any other, and has no
// more places in the line than any other.
func TestBodyLineBodyReadBefore(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newLineCaller(t, 1, 4)
		c.send(t.Context(), "a0", largeBody)
		for i := 1; i <= 5; i++ {
			c.send(WithBodyAlreadyRead(t.Context()), fmt.Sprint("d", i), largeBody)
		}
		c.send(t.Context(), "b1", largeBody)
		c.send(t.Context(), "b2", largeBody)
		c.check("a0", "d5 d4 d3")
		c.done("a0", "d1", "b1", "d2", "b2")
		c.check("a0 d1 b1 d2 b2", "d5 d4 d3")
		c.empty()
	})
}

// Without authentication there is one tenant: of the same size, first come, first served.
func TestBodyLineWithoutTenants(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newLineCaller(t, 2, 4)
		nobody := context.WithValue(t.Context(), keyIdentityContextKey{}, "none")
		for i := range 7 {
			c.send(nobody, fmt.Sprint("x", i), largeBody)
		}
		c.check("x0 x1", "x6")
		c.done("x1", "x0", "x2", "x3", "x4", "x5")
		c.check("x0 x1 x2 x3 x4 x5", "x6")
		c.empty()
	})
}

func TestBodyLineHowTheWaitEnds(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newLineCaller(t, 1, 4)
		c.line.Hold = time.Hour
		c.send(t.Context(), "a0", largeBody)
		late := c.send(t.Context(), "a1", largeBody)
		gone, hangUp := context.WithCancel(t.Context())
		c.send(gone, "b1", largeBody)
		short, cancel := context.WithTimeout(t.Context(), time.Second)
		defer cancel()
		timedOut := c.send(short, "c1", largeBody)
		hangUp()
		synctest.Wait()
		c.check("a0", "b1")
		time.Sleep(time.Second)
		synctest.Wait()
		c.check("a0", "b1 c1")
		if timedOut.Code != http.StatusRequestTimeout {
			t.Errorf("a body whose request ran out of time = %d %s, want 408", timedOut.Code, timedOut.Body)
		}
		time.Sleep(29*time.Second - time.Millisecond)
		c.check("a0", "b1 c1")
		time.Sleep(time.Millisecond)
		synctest.Wait()
		c.check("a0", "b1 c1 a1")
		if !overloaded(late) {
			t.Errorf("a body that waited %s = %d %s, want 503 server_overloaded with Retry-After", c.line.Wait, late.Code, late.Body)
		}
		c.done("a0")
		c.empty()
	})
}

// A slow body lets the next in after a while, and its end lets in no other.
func TestBodyLineSlowBodyDoesNotBlock(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newLineCaller(t, 1, 8)
		c.send(t.Context(), "a0", largeBody)
		for _, name := range []string{"b1", "b2", "b3"} {
			c.send(t.Context(), name, largeBody)
		}
		time.Sleep(c.line.Hold - time.Millisecond)
		c.check("a0", "")
		time.Sleep(time.Millisecond)
		synctest.Wait()
		c.check("a0 b1", "")
		c.done("a0", "a0")
		c.check("a0 b1", "")
		c.done("b1", "b1", "b2", "b3")
		c.check("a0 b1 b2 b3", "")
		c.empty()
	})
}

// The pipeline lets the next one in, and the end of the request does not again.
func TestBodyLinePipelineLetsTheNextIn(t *testing.T) {
	line := NewBodyLine(1, 1, 8, 0)
	r := httptest.NewRequest(http.MethodPost, "/", http.NoBody)
	ctx, leave, _ := line.Enter(nil, r, make([]byte, largeBody))
	models.LeaveBodyLine(ctx)
	if line.taken != 0 {
		t.Fatalf("%d places taken after the pipeline started", line.taken)
	}
	_, other, _ := line.Enter(nil, r, make([]byte, largeBody))
	models.LeaveBodyLine(ctx)
	leave()
	if line.taken != 1 {
		t.Errorf("the end of the first request took the place of the second")
	}
	other()
	models.LeaveBodyLine(t.Context())
}

func TestNewBodyLineLeavesHalfOfTheRequestsFree(t *testing.T) {
	for _, tc := range []struct{ waiting, inFlight, want int }{{512, 0, 512}, {512, 1024, 512}, {512, 768, 384}, {8, 90, 8}, {512, 1, 1}} {
		if got := NewBodyLine(1, 1, tc.waiting, tc.inFlight).maxWaiting; got != tc.want {
			t.Errorf("%d waiting of %d requests: %d wait, want %d", tc.waiting, tc.inFlight, got, tc.want)
		}
	}
}

// Many callers at once, some of whom leave: never more than places are decoded,
// and nothing is left at the end.
func TestBodyLineManyCallers(t *testing.T) {
	c := newLineCaller(t, 3, 40)
	c.line.Hold = time.Hour
	var wg sync.WaitGroup
	var mu sync.Mutex
	decoded, most := 0, 0
	for i := range 600 {
		wg.Go(func() {
			ctx, cancel := context.WithTimeout(t.Context(), time.Duration(rand.IntN(30))*time.Millisecond)
			defer cancel()
			if i%7 == 0 {
				ctx = context.WithValue(ctx, bodyWaitKey{}, bodyWaitsUntilDeadline)
			}
			r := withOrgIdentity(httptest.NewRequestWithContext(ctx, http.MethodPost, "/", http.NoBody), fmt.Sprint(i%9))
			_, leave, ok := c.line.Enter(httptest.NewRecorder(), r, make([]byte, largeBody+rand.IntN(1<<16)))
			if !ok {
				return
			}
			mu.Lock()
			decoded++
			most = max(most, decoded)
			mu.Unlock()
			time.Sleep(time.Duration(rand.IntN(300)) * time.Microsecond)
			mu.Lock()
			decoded--
			mu.Unlock()
			leave()
		})
	}
	wg.Wait()
	if most > 3 {
		t.Errorf("%d bodies at once, want at most 3", most)
	}
	c.empty()
}
