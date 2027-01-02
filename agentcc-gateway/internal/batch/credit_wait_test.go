package batch

import (
	"context"
	"errors"
	"fmt"
	"maps"
	"net/http"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// credit is an organization's balance that covers free calls at a time. A call of
// ownModel needs none.
type credit struct {
	mu      sync.Mutex
	free    int
	takes   time.Duration
	refused int
	running int
	most    int // calls that ran at once since the last look
	sent    map[string]int
	onTry   func() // before each refusal
	rows    map[*models.ChatCompletionRequest][]*testRow
}

// testRow is a try's row for the request log.
type testRow struct {
	mu              sync.Mutex
	refused, noBody bool
	sent            int
}

func (r *testRow) Send()       { r.mu.Lock(); defer r.mu.Unlock(); r.sent++ }
func (r *testRow) DropBodies() { r.mu.Lock(); defer r.mu.Unlock(); r.noBody = true }

// oneRowForEachItem fails the test unless each item that was tried has sent the row
// of its last try, and no other.
func (c *credit) oneRowForEachItem(t *testing.T, items int) {
	t.Helper()
	c.mu.Lock()
	defer c.mu.Unlock()
	if len(c.rows) != items {
		t.Errorf("%d items were tried, want %d", len(c.rows), items)
	}
	for _, rows := range c.rows {
		for i, row := range rows {
			row.mu.Lock()
			last := i == len(rows)-1
			if (row.sent == 1) != last || row.sent > 1 {
				t.Errorf("row %d of %d was sent %d times", i+1, len(rows), row.sent)
			}
			if !row.refused && row.noBody {
				t.Error("the row of an answer has no bodies")
			}
			row.mu.Unlock()
		}
	}
}

const ownModel = "own"

func newCredit(free int, takes time.Duration) *credit {
	return &credit{free: free, takes: takes, sent: map[string]int{}, rows: map[*models.ChatCompletionRequest][]*testRow{}}
}

func (c *credit) change(by int) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.free += by
}

func (c *credit) seen() (refused, sent, most int) {
	c.mu.Lock()
	defer c.mu.Unlock()
	for _, n := range c.sent {
		sent += n
	}
	most, c.most = c.most, c.running
	return c.refused, sent, most
}

func (c *credit) handle(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
	c.mu.Lock()
	own := req.Model == ownModel
	row := &testRow{}
	c.rows[req] = append(c.rows[req], row)
	if !own && c.free <= 0 {
		c.refused++
		row.refused = true
		onTry := c.onTry
		c.mu.Unlock()
		if onTry != nil {
			onTry()
		}
		time.Sleep(c.takes)
		models.LogRowTaker(ctx)(row)
		return nil, map[string]string{metaCreditHeld: "true", "cost": "0", "cost_known": "true"},
			&models.APIError{Status: http.StatusPaymentRequired, Code: "managed_credits_insufficient", Message: "held"}
	}
	if !own {
		c.free--
	}
	c.running++
	c.most = max(c.most, c.running)
	c.sent[req.Model]++
	c.mu.Unlock()
	time.Sleep(c.takes)
	c.mu.Lock()
	defer c.mu.Unlock()
	c.running--
	row.Send()
	resp, metadata, err := successHandler(context.WithoutCancel(ctx), req)
	if !own {
		c.free++
		metadata = map[string]string{metaCreditPaid: "true"}
	}
	return resp, metadata, err
}

var quickWait = creditWait{first: 2 * time.Millisecond, longest: 30 * time.Millisecond, end: 20 * time.Second}

// creditBatch is one batch of a processor that keeps it in memory, or in a store
// that all replicas share.
type creditBatch struct {
	p      *Processor
	wait   func() *Batch
	cancel func()
}

func runCreditBatch(t *testing.T, store ReplicatedStore, handler BatchHandler, wait creditWait, requests []*models.ChatCompletionRequest) *creditBatch {
	t.Helper()
	if store == nil {
		p := NewProcessor(handler)
		t.Cleanup(p.Stop)
		p.creditWait = wait
		b := p.Submit(requests, 10)
		return &creditBatch{p: p, cancel: func() { p.Cancel(b.ID) }, wait: func() *Batch {
			waitFor(t, "the batch to finish", func() bool { return b.GetCompletedAt() != nil })
			return b
		}}
	}
	p := fastReplica(t, handler, store)
	p.creditWait = wait
	b, err := p.SubmitCtx(context.Background(), testOwner, requests, 10)
	if err != nil {
		t.Fatal(err)
	}
	return &creditBatch{p: p, wait: func() *Batch { return waitDone(t, p, b.ID) }, cancel: func() {
		if _, err := p.CancelByID(context.Background(), testOwner, b.ID); err != nil {
			t.Error(err)
		}
	}}
}

func inEachMode(t *testing.T, fn func(t *testing.T, store ReplicatedStore)) {
	t.Run("one replica", func(t *testing.T) { fn(t, nil) })
	forEachStore(t, fn)
}

func countStatus(b *Batch) map[string]int {
	n := map[string]int{}
	for _, r := range b.GetResults() {
		n[r.Status]++
	}
	return n
}

func TestItemsWaitForCreditThatOtherItemsHold(t *testing.T) {
	inEachMode(t, func(t *testing.T, store ReplicatedStore) {
		for _, tc := range []struct{ items, free, refusals int }{{10, 1, 9}, {10, 3, 7}, {1000, 1, 40}, {1000, 10, 0}} {
			t.Run(fmt.Sprintf("%d items, credit for %d", tc.items, tc.free), func(t *testing.T) {
				c := newCredit(tc.free, 2*time.Millisecond)
				b := runCreditBatch(t, store, c.handle, quickWait, namedRequests(tc.items)).wait()
				refused, sent, most := c.seen()
				t.Logf("%d refused tries", refused)
				if n := countStatus(b)["success"]; n != tc.items || sent != tc.items {
					t.Errorf("%d answers and %d calls sent, want %d of each", n, sent, tc.items)
				}
				if refused > tc.refusals || most != tc.free {
					t.Errorf("%d refused tries, want at most %d; %d calls ran at once, want %d", refused, tc.refusals, most, tc.free)
				}
				c.oneRowForEachItem(t, tc.items)
			})
		}
	})
}

// The credit is held outside the batch for as long as 30 of the longest waits: at
// the real steps, 15 minutes.
func TestItemsWaitForCreditHeldOutsideTheBatch(t *testing.T) {
	inEachMode(t, func(t *testing.T, store ReplicatedStore) {
		c := newCredit(0, time.Millisecond)
		requests := namedRequests(20)
		requests[4].Model = ownModel
		began := time.Now()
		b := runCreditBatch(t, store, c.handle, quickWait, requests)
		waitFor(t, "the item that needs no credit", func() bool { _, sent, _ := c.seen(); return sent == 1 })
		time.Sleep(30 * quickWait.longest)
		refused, sent, _ := c.seen()
		t.Logf("%d refused tries", refused)
		// The first tries and the short waits are at most 25. Then each of the longest waits
		// has one try, and a busy machine can sleep for more than 30 of them.
		most := 25 + int(time.Since(began)/quickWait.longest)
		if sent != 1 || refused > most || refused < 20 {
			t.Errorf("%d calls sent and %d refused tries while the credit was held, want 1 and 20 to %d", sent, refused, most)
		}
		c.change(1)
		if n := countStatus(b.wait())["success"]; n != 20 {
			t.Errorf("%d answers, want 20", n)
		}
	})
}

func TestTheWaitForCreditEndsWhenNoItemIsAnswered(t *testing.T) {
	inEachMode(t, func(t *testing.T, store ReplicatedStore) {
		c := newCredit(0, 0)
		wait := quickWait
		wait.end = 200 * time.Millisecond
		begin := time.Now()
		b := runCreditBatch(t, store, c.handle, wait, namedRequests(40)).wait()
		if took := time.Since(begin); took > 10*wait.end {
			t.Errorf("the batch took %v; want one wait of %v for all items, not one for each", took, wait.end)
		}
		for i, r := range b.GetResults() {
			if r.Status != "error" || !strings.Contains(r.Error, "held") || !r.CostKnown {
				t.Errorf("item %d: %+v, want its refusal", i, r)
			}
		}
		c.oneRowForEachItem(t, 40)
	})
}

// The credit is held outside the batch until the end. Each item that needs none is
// answered, and does not make the others wait longer.
func TestItemsThatNeedNoCreditAreAnsweredBeforeTheWaitEnds(t *testing.T) {
	inEachMode(t, func(t *testing.T, store ReplicatedStore) {
		c := newCredit(0, 0)
		requests := namedRequests(200)
		for i := 9; i < len(requests); i += 10 {
			requests[i].Model = ownModel
		}
		wait := quickWait
		wait.end = 300 * time.Millisecond
		begin := time.Now()
		b := runCreditBatch(t, store, c.handle, wait, requests).wait()
		if took := time.Since(begin); took > 6*wait.end {
			t.Errorf("the batch took %v; want one wait of %v, not one for each answer", took, wait.end)
		}
		for i, r := range b.GetResults() {
			if want := map[bool]string{true: "success", false: "error"}[requests[i].Model == ownModel]; r.Status != want {
				t.Errorf("item %d: %+v, want %s", i, r, want)
			}
		}
		c.oneRowForEachItem(t, 200)
	})
}

func TestTheEndOfABatchEndsTheWaitForCredit(t *testing.T) {
	slow := creditWait{first: time.Hour, longest: time.Hour, end: time.Hour}
	for _, tc := range []struct {
		name string
		end  func(b *creditBatch)
		want map[string]int
	}{
		{"cancel", func(b *creditBatch) { b.cancel() }, map[string]int{"cancelled": 20}},
		// The next replica runs the items that were not tried.
		{"stop", func(b *creditBatch) { b.p.Stop() }, map[string]int{"error": 10, "success": 10}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			inEachMode(t, func(t *testing.T, store ReplicatedStore) {
				want, items := maps.Clone(tc.want), 20
				if store == nil && tc.name == "stop" { // nobody takes the batch over
					items = 10
					delete(want, "success")
				}
				c := newCredit(0, 50*time.Millisecond) // ten tries at once
				b := runCreditBatch(t, store, c.handle, slow, namedRequests(items))
				waitFor(t, "ten refusals", func() bool { refused, _, _ := c.seen(); return refused == 10 })
				time.Sleep(100 * time.Millisecond)
				tc.end(b)
				if store != nil {
					fastReplica(t, successHandler, store) // finishes what a stopped replica left
				}
				done := b.wait()
				if got := countStatus(done); !maps.Equal(got, want) {
					t.Errorf("results %v, want %v", got, want)
				}
				for i, r := range done.GetResults() {
					if r.Status == "error" && !strings.Contains(r.Error, "held") {
						t.Errorf("item %d: %+v, want its refusal", i, r)
					}
				}
				if refused, sent, _ := c.seen(); refused != 10 || sent != 0 {
					t.Errorf("%d refused tries and %d calls sent, want 10 and 0", refused, sent)
				}
				c.oneRowForEachItem(t, 10)
				for _, rows := range c.rows {
					if !rows[0].noBody {
						t.Error("the row of an item that waited still has its bodies")
					}
				}
			})
		})
	}
}

func TestAKeyRevokedDuringTheWaitForCreditStartsNothing(t *testing.T) {
	inEachMode(t, func(t *testing.T, store ReplicatedStore) {
		keys, k := callerTestKeys()
		c := newCredit(0, 0)
		c.onTry = func() {
			if refused, _, _ := c.seen(); refused == 3 {
				keys.Revoke(k.ID)
				c.change(1)
			}
		}
		var b *Batch
		if store == nil {
			p := NewProcessor(c.handle, WithKeyStore(keys, true))
			t.Cleanup(p.Stop)
			p.creditWait = quickWait
			b = p.SubmitAs(r7Requests(1), 1, "", apiKeyTestCaller(t, p, k))
			waitFor(t, "the batch to finish", func() bool { return b.GetCompletedAt() != nil })
		} else {
			p := fastReplica(t, c.handle, store)
			WithKeyStore(keys, true)(p)
			p.creditWait = quickWait
			var err error
			if b, err = p.SubmitWithKeyAs(context.Background(), apiKeyTestCaller(t, p, k), "", "", r7Requests(1), 1); err != nil {
				t.Fatal(err)
			}
			b = waitDoneFor(t, p, callerTestKeyOrg, b.ID)
		}
		if refused, sent, _ := c.seen(); refused != 3 || sent != 0 || b.GetStatus() != "cancelled" || countStatus(b)["cancelled"] != 1 {
			t.Errorf("%d refused tries, %d calls sent, batch %s %v; want 3, 0 and cancelled", refused, sent, b.GetStatus(), countStatus(b))
		}
		c.oneRowForEachItem(t, 1)
	})
}

// A cancel on another replica reaches the store first: the next try finds it there.
func TestACancelOnAnotherReplicaStopsAnItemThatWaitsForCredit(t *testing.T) {
	forEachStore(t, func(t *testing.T, store ReplicatedStore) {
		c := newCredit(0, 0)
		p := newSharedProcessor(c.handle, store, time.Hour, time.Hour, 50*time.Millisecond)
		t.Cleanup(p.Stop)
		p.creditWait = creditWait{first: 200 * time.Millisecond, longest: 200 * time.Millisecond, end: time.Hour}
		other := fastReplica(t, successHandler, store)
		b, err := p.SubmitCtx(context.Background(), testOwner, namedRequests(1), 1)
		if err != nil {
			t.Fatal(err)
		}
		waitFor(t, "a refusal", func() bool { refused, _, _ := c.seen(); return refused == 1 })
		if _, err := other.CancelByID(context.Background(), testOwner, b.ID); err != nil {
			t.Fatal(err)
		}
		c.change(1)
		done := waitDone(t, other, b.ID)
		if _, sent, _ := c.seen(); sent != 0 || countStatus(done)["cancelled"] != 1 {
			t.Errorf("%d calls sent, results %v; want none sent and the item cancelled", sent, countStatus(done))
		}
		c.oneRowForEachItem(t, 1)
	})
}

func TestPlacesOpenAgainWhenCreditIsFree(t *testing.T) {
	inEachMode(t, func(t *testing.T, store ReplicatedStore) {
		c := newCredit(1, time.Millisecond)
		b := runCreditBatch(t, store, c.handle, quickWait, namedRequests(1000))
		waitFor(t, "50 calls", func() bool { _, sent, _ := c.seen(); return sent > 50 })
		c.change(9)
		b.wait()
		if _, _, most := c.seen(); most != 10 {
			t.Errorf("%d calls ran at once with credit for ten, want 10", most)
		}
	})
}

// Only a refusal for held credit, before the item was sent to a model, is tried
// again.
func TestOnlyARefusalForHeldCreditIsTriedAgain(t *testing.T) {
	refusal := func(status int, code, source string) *models.APIError {
		return models.ErrLimit(status, models.ErrTypePaymentRequired, code, "no", models.PaymentMeta{LimitSource: source})
	}
	for _, tc := range []struct {
		name       string
		refusal    *models.APIError
		dispatched bool
		tries      int
	}{
		{"held credit", refusal(402, "managed_credits_insufficient", models.LimitSourceInFlight), false, 2},
		{"held credit, after a call", refusal(402, "managed_credits_insufficient", models.LimitSourceInFlight), true, 1},
		{"a balance that is too small", refusal(402, "managed_credits_insufficient", models.LimitSourceCredits), false, 1},
		{"no balance", refusal(402, "managed_credits_exhausted", models.LimitSourceCredits), false, 1},
		{"a budget", refusal(402, "budget_exceeded", models.LimitSourceBudget), false, 1},
		{"another code", refusal(402, "budget_exceeded", models.LimitSourceInFlight), false, 1},
		{"another status", refusal(429, "managed_credits_insufficient", models.LimitSourceInFlight), false, 1},
		{"no reason", &models.APIError{Status: 402, Code: "managed_credits_insufficient"}, false, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var mu sync.Mutex
			var ids []string
			b := runCreditBatch(t, nil, RunAsChatRequest(func() http.Handler {
				return http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
					mu.Lock()
					defer mu.Unlock()
					ids = append(ids, fmt.Sprintf("request-%d", len(ids)+1))
					w.Header().Set("x-agentcc-request-id", ids[len(ids)-1])
					if len(ids) > 1 { // no try gives a row: the batch does not need one
						_, _ = w.Write([]byte(`{}`))
						return
					}
					if !tc.dispatched {
						w.Header().Set(models.HeaderDispatched, "false")
					}
					models.WriteError(w, tc.refusal)
				})
			}), quickWait, namedRequests(1)).wait()
			mu.Lock()
			defer mu.Unlock()
			if len(ids) != tc.tries {
				t.Errorf("%d tries, want %d", len(ids), tc.tries)
			}
			if r := b.GetResults()[0]; (r.Status == "success") != (tc.tries == 2) || r.RequestID != ids[len(ids)-1] {
				t.Errorf("result %+v, want that of the last try", r)
			}
		})
	}
}

func TestPlacesAreGivenInTheOrderAsked(t *testing.T) {
	p := newPlaces(1, creditWait{})
	if !p.take(t.Context(), nil) {
		t.Fatal("no place")
	}
	var mu sync.Mutex
	var got []int
	var wg sync.WaitGroup
	for i := range 5 {
		wg.Go(func() {
			p.take(context.Background(), nil)
			mu.Lock()
			got = append(got, i)
			mu.Unlock()
			p.release(true)
		})
		waitFor(t, "the item to wait", func() bool { p.mu.Lock(); defer p.mu.Unlock(); return len(p.waiting) == i+1 })
	}
	p.release(true)
	wg.Wait()
	if !slices.IsSorted(got) || len(got) != 5 {
		t.Errorf("order %v, want 0 to 4", got)
	}
}

func TestAnItemThatStopsWaitingLeavesThePlaceToTheNext(t *testing.T) {
	stopped := make(chan struct{})
	close(stopped)
	for _, taken := range []bool{false, true} {
		t.Run(fmt.Sprintf("place taken=%v", taken), func(t *testing.T) {
			p := newPlaces(1, creditWait{})
			if taken {
				p.take(t.Context(), nil)
			}
			if p.take(t.Context(), stopped) {
				t.Fatal("got a place after the stop")
			}
			if taken {
				p.release(true)
			}
			ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
			defer cancel()
			if !p.take(ctx, nil) {
				t.Error("the next item gets no place")
			}
		})
	}
}

// A place that opened too early opens later the next time, after at most eight
// times max_concurrency answers. One that was of use starts that again.
func TestAPlaceOpensLaterEachTimeItOpenedTooEarly(t *testing.T) {
	p := newPlaces(2, creditWait{})
	untilOpen := func() (answers int) {
		answers = 1 // refuse
		for p.open < 2 {
			p.take(t.Context(), nil)
			p.release(true)
			answers++
		}
		return answers
	}
	refuse := func() {
		p.take(t.Context(), nil)
		p.take(t.Context(), nil)
		p.refused()
		p.release(false)
	}
	var got []int
	for range 6 {
		refuse()
		got = append(got, untilOpen())
	}
	for range 16 {
		p.take(t.Context(), nil)
		p.release(true)
	}
	refuse()
	got = append(got, untilOpen())
	if want := []int{2, 4, 8, 16, 16, 16, 2}; !slices.Equal(got, want) {
		t.Errorf("answers before a place opened: %v, want %v", got, want)
	}
}

func TestThePauseGrowsUntilCreditPaysForAnItem(t *testing.T) {
	p := newPlaces(1, creditWait{first: time.Millisecond, longest: 5 * time.Millisecond, end: time.Hour})
	var got []time.Duration
	for _, try := range []string{"refused", "refused", "own key", "refused", "refused", "credit", "refused"} {
		p.take(t.Context(), nil)
		if try != "refused" {
			p.release(try == "credit")
			continue
		}
		p.refused()
		got = append(got, p.pause)
	}
	if want := []time.Duration{1e6, 2e6, 4e6, 5e6, 1e6}; !slices.Equal(got, want) {
		t.Errorf("pauses %v, want %v", got, want)
	}
}

func TestAnAnsweredItemStartsTheEndOfTheWaitAgain(t *testing.T) {
	inEachMode(t, func(t *testing.T, store ReplicatedStore) {
		c := newCredit(1, 10*time.Millisecond)
		wait := quickWait
		wait.end = 300 * time.Millisecond
		b := runCreditBatch(t, store, c.handle, wait, namedRequests(60))
		waitFor(t, "40 answers", func() bool { _, sent, _ := c.seen(); return sent > 40 })
		c.change(-1)
		time.Sleep(50 * time.Millisecond)
		c.change(1)
		if n := countStatus(b.wait())["success"]; n != 60 {
			t.Errorf("%d answers, want 60", n)
		}
	})
}

func TestAnItemWaitsForACallOfItsBatchHoweverLongItRuns(t *testing.T) {
	p := newPlaces(3, creditWait{first: time.Hour, longest: time.Hour, end: 10 * time.Millisecond})
	for range 3 {
		p.take(t.Context(), nil)
	}
	p.refused()
	time.Sleep(20 * time.Millisecond)
	if !p.refused() {
		t.Error("a refusal ended the wait while a call of the batch ran")
	}
	if p.refused() {
		t.Error("a refusal did not end the wait when no call of the batch ran")
	}
	if p.open != 3 {
		t.Errorf("%d places are open after the wait, want 3", p.open)
	}
	p.take(t.Context(), nil)
	if p.refused() {
		t.Error("the wait began again without an answer that credit paid for")
	}
}

// However long the batch ran before, on items that need no credit or that credit
// paid for, the first refusal is not the end of the wait.
func TestTheEndOfTheWaitCountsFromTheFirstRefusal(t *testing.T) {
	p := newPlaces(1, creditWait{first: time.Millisecond, longest: time.Millisecond, end: 10 * time.Millisecond})
	for _, paid := range []bool{false, true} {
		p.take(t.Context(), nil)
		p.release(paid)
		time.Sleep(20 * time.Millisecond)
		p.take(t.Context(), nil)
		if !p.refused() {
			t.Fatalf("after an answer (paid by credit: %v), the first refusal ended the wait", paid)
		}
		time.Sleep(20 * time.Millisecond)
		p.take(t.Context(), nil)
		if p.refused() {
			t.Fatalf("after an answer (paid by credit: %v), the wait did not end", paid)
		}
		p.release(false)
	}
}

// Without a key, a batch that all replicas can read runs on the one that took it.
func TestItemsOfABatchInTheSharedStoreWaitForCredit(t *testing.T) {
	slow := creditWait{first: time.Hour, longest: time.Hour, end: time.Hour}
	for _, tc := range []struct {
		name string
		free int
		wait creditWait
		end  func(p *Processor, id string)
		want []string
	}{
		{"credit for one", 1, quickWait, nil, []string{"success"}},
		{"cancel", 0, slow, func(p *Processor, id string) { _, _ = p.CancelFor(id, sharedOrg) }, []string{"cancelled"}},
		// The stop ends the batch and the wait at the same time.
		{"stop", 0, slow, func(p *Processor, _ string) { p.Stop() }, []string{"cancelled", "error"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			c := newCredit(tc.free, 20*time.Millisecond)
			store := newMemStore()
			p := newSharedReplica(t, store, "replica-a", c.handle, realClock{})
			p.creditWait = tc.wait
			b, err := p.SubmitFor(namedRequests(10), 10, "", sharedCaller)
			if err != nil {
				t.Fatal(err)
			}
			if tc.end != nil {
				waitFor(t, "ten refusals", func() bool { refused, _, _ := c.seen(); return refused == 10 })
				time.Sleep(50 * time.Millisecond)
				tc.end(p, b.ID)
			}
			waitFor(t, "the batch to finish", func() bool { return b.GetCompletedAt() != nil })
			b.mu.Lock()
			results := slices.Clone(b.Results)
			b.mu.Unlock()
			for i, r := range results {
				text := r.text // of an item that ended after the stop had stored the batch
				if r.inStore {
					store.mu.Lock()
					text = store.results[b.ID][i]
					store.mu.Unlock()
				}
				if !slices.Contains(tc.want, r.Status) || r.Status == "error" && !strings.Contains(string(text), "held") {
					t.Errorf("item %d: %s %s, want one of %v", i, r.Status, text, tc.want)
				}
			}
			c.oneRowForEachItem(t, 10)
		})
	}
}

func TestARowThatComesAfterTheItemEndedIsSent(t *testing.T) {
	var l itemLog
	l.end()
	row := &testRow{}
	l.take(row)
	if row.sent != 1 {
		t.Errorf("the row was sent %d times, want 1", row.sent)
	}
}

// awayStore fails each MarkStarted after the first ones.
type awayStore struct {
	ReplicatedStore
	works atomic.Int32
}

func (s *awayStore) MarkStarted(ctx context.Context, l Lease, idx int, maxAge time.Duration) (bool, error) {
	if s.works.Add(-1) < 0 {
		return false, errors.New("the store is away")
	}
	return s.ReplicatedStore.MarkStarted(ctx, l, idx, maxAge)
}

// The replica that hands the batch back has marked the items as started, so the
// next one would call them interrupted.
func TestItemsThatWaitForCreditKeepTheirRefusalWhenTheBatchIsHandedBack(t *testing.T) {
	forEachStore(t, func(t *testing.T, store ReplicatedStore) {
		away := &awayStore{ReplicatedStore: store}
		away.works.Store(3)
		c := newCredit(0, 50*time.Millisecond)
		p := replicaReapingEvery(t, c.handle, away, time.Hour)
		p.creditWait = quickWait
		b, err := p.SubmitCtx(context.Background(), testOwner, namedRequests(3), 3)
		if err != nil {
			t.Fatal(err)
		}
		waitFor(t, "the batch to be handed back", func() bool { return away.works.Load() < 0 })
		done := waitDone(t, fastReplica(t, successHandler, store), b.ID)
		for i, r := range done.GetResults() {
			if r.Status != "error" || !strings.Contains(r.Error, "held") {
				t.Errorf("item %d: %+v, want its refusal", i, r)
			}
		}
		c.oneRowForEachItem(t, 3)
	})
}

func TestOnlyAnAnswerThatCreditPaidForShowsFreeCredit(t *testing.T) {
	for _, tc := range []struct {
		name, mode, cost string
		paid             bool
	}{
		{"credit", models.BillingModeManaged, "0.001", true},
		{"a cached answer", models.BillingModeManaged, "", false},
		{"the organization's own key", "byok", "0.001", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_, metadata, err := RunAsChatRequest(func() http.Handler {
				return http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
					w.Header().Set("x-agentcc-billing-mode", tc.mode)
					if tc.cost != "" {
						w.Header().Set("x-agentcc-cost", tc.cost)
					}
					_, _ = w.Write([]byte(`{}`))
				})
			})(t.Context(), namedRequests(1)[0])
			if paid := metadata[metaCreditPaid] != ""; err != nil || paid != tc.paid {
				t.Errorf("paid by credit: %v (%v), want %v", paid, err, tc.paid)
			}
		})
	}
}
