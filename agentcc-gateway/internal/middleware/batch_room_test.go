package middleware

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// budgetHolds fails unless the budget counts total, and batches of it for open batches.
func budgetHolds(t *testing.T, when string, b *BodyBudget, total, batches int64) {
	t.Helper()
	b.tracker.mu.Lock()
	defer b.tracker.mu.Unlock()
	if b.tracker.total != total || b.tracker.batches != batches {
		t.Errorf("%s: %d counted and %d of it for batches, want %d and %d", when, b.tracker.total, b.tracker.batches, total, batches)
	}
	if total == 0 && len(b.tracker.byOrg)+len(b.tracker.batchesByOrg) > 0 {
		t.Errorf("%s: something is still counted for %v and %v", when, b.tracker.byOrg, b.tracker.batchesByOrg)
	}
}

func batchItems(texts ...string) []BatchItemSize {
	items := make([]BatchItemSize, len(texts))
	for i, text := range texts {
		items[i] = SizeOfBatchItem([]byte(text))
	}
	return items
}

func textItem(n int) string {
	return `{"messages":[{"role":"user","content":"` + strings.Repeat("a", n) + `"}]}`
}

func TestBatchesHoldAPartOfTheRoom(t *testing.T) {
	one, other := bodyTenant{key: "one", hasKey: true}, bodyTenant{key: "other", hasKey: true}
	third, platform := bodyTenant{key: "third", hasKey: true}, bodyTenant{key: "platform", hasKey: true, backend: true}
	type batch struct {
		org  bodyTenant
		n    int64
		fits bool
	}
	for name, batches := range map[string][]batch{
		"the part of one organization":       {{one, 40, true}, {one, 8, true}, {one, 1, false}, {other, 48, true}},
		"the part of all":                    {{one, 48, true}, {other, 48, true}, {third, 33, false}, {third, 32, true}, {third, 1, false}},
		"larger than an own part, alone":     {{one, 60, true}, {one, 1, false}, {other, 48, true}},
		"larger than an own part, second":    {{one, 1, true}, {one, 60, false}},
		"a text larger than the part of all": {{platform, 200, true}, {one, 1, false}},
		"the same beside another":            {{one, 1, true}, {platform, 200, false}},
		"the platform's own calls":           {{platform, 60, true}, {platform, 5, false}, {platform, 4, true}},
	} {
		t.Run(name, func(t *testing.T) {
			b := NewBodyBudget(256, 64, 96, 0).tracker // 128 for batches, 48 for those of one organization
			for i, c := range batches {
				if got := b.addBatch(c.org, c.n, new(atomic.Int64)); got != c.fits {
					t.Fatalf("batch %d, %d of %s: room %v, want %v", i, c.n, c.org.key, got, c.fits)
				}
			}
		})
	}
}

// Batches fill their part, and a large call of the same organization and of another one
// still gets room. They see what the batches hold.
func TestCallsHaveRoomBesideBatches(t *testing.T) {
	b := NewBodyBudget(256, 64, 96, 0).tracker
	one, other := bodyTenant{key: "one", hasKey: true}, bodyTenant{key: "other", hasKey: true}
	for _, org := range []bodyTenant{one, other} {
		if !b.addBatch(org, 48, new(atomic.Int64)) {
			t.Fatal("no room for the first batches")
		}
	}
	atOnce := WithBodyAlreadyRead(t.Context())
	for _, c := range []struct {
		org  bodyTenant
		n    int64
		fits bool
	}{{one, 49, false}, {one, 48, true}, {other, 48, true}} {
		if _, ok := b.add(atOnce, c.org, c.n, 0); ok != c.fits {
			t.Errorf("a call of %d of %s: room %v, want %v", c.n, c.org.key, ok, c.fits)
		}
	}
	// A batch gets nothing that calls hold, though its part has room for it.
	calls, third := bodyTenant{key: "calls"}, bodyTenant{key: "third", hasKey: true}
	b.hold(calls, 256+64-b.total)
	if b.addBatch(third, 32, new(atomic.Int64)) {
		t.Error("a batch got room that calls hold")
	}
	b.release(calls, 100)
	if !b.addBatch(third, 32, new(atomic.Int64)) {
		t.Error("a batch got no room when the calls had ended")
	}
}

// The end of a batch lets a waiting call in.
func TestTheEndOfABatchLetsACallIn(t *testing.T) {
	defer func(d time.Duration) { bodyBudgetWait = d }(bodyBudgetWait)
	bodyBudgetWait = time.Minute
	budget := NewBodyBudget(256, 64, 96, 0)
	org := bodyTenant{key: "one", hasKey: true}
	if !budget.tracker.addBatch(org, 90, new(atomic.Int64)) {
		t.Fatal("no room for a batch alone")
	}
	in := make(chan bool, 1)
	go func() {
		_, ok := budget.tracker.add(t.Context(), org, 90, 0)
		in <- ok
	}()
	untilWaiting(t, budget.tracker, 1)
	budget.tracker.releaseBatch(org, 90)
	if !<-in {
		t.Error("the call got no room when the batch ended")
	}
	budgetHolds(t, "the batch has ended", budget, 90, 0)
}

// A batch never holds more than the part of all batches, so a large call of another
// organization gets in beside the largest one. Only a text is larger, on a small gateway.
func TestNoBatchHoldsMoreThanThePartOfAll(t *testing.T) {
	const mib = 1 << 20
	lists := func(n int) []BatchItemSize { // n requests of 1,000 empty messages
		return slices.Repeat(batchItems(`{"messages":[`+strings.Repeat(`{},`, 999)+`{}]}`), n)
	}
	texts := slices.Repeat(batchItems(textItem(10_000)), 1000)
	for name, c := range map[string]struct {
		limit   int64
		items   []BatchItemSize
		checks  CallerChecks
		atOnce  int
		refused bool
		call    bool // of 5 MiB, of another organization, beside the batch
	}{
		"lists":                          {75 * mib, lists(330), NoChecks, 10, false, true},
		"more lists":                     {75 * mib, lists(1000), NoChecks, 10, true, true},
		"lists with checks":              {75 * mib, lists(320), RewritingChecks, 10, false, true},
		"lists with checks, all at once": {75 * mib, lists(320), RewritingChecks, 320, true, true},
		"texts":                          {75 * mib, texts, RewritingChecks, 1000, false, true},
		"texts on a small gateway":       {16 * mib, texts, NoChecks, 1000, false, true},
		"texts larger than the limit":    {8 * mib, texts, NoChecks, 1000, false, false},
		"lists on a small gateway":       {16 * mib, lists(200), NoChecks, 10, true, true},
	} {
		t.Run(name, func(t *testing.T) {
			budget := NewBodyBudget(c.limit, c.limit*5/16, max(c.limit*3/8, 64*mib), 0)
			room, refusal := budget.RoomForBatch(t.Context(), auth.Identity{OrgID: "one"}, c.checks, c.items, c.atOnce)
			if c.refused {
				if room != nil || refusal == nil || refusal.Status != http.StatusRequestEntityTooLarge || refusal.Code != "too_many_entries" || !strings.Contains(refusal.Message, "smaller batches") {
					t.Errorf("room %v and answer %v, want a 413 that says to send smaller batches", room, refusal)
				}
				budgetHolds(t, "refused", budget, 0, 0)
			} else if room == nil {
				t.Fatalf("no room for the batch alone: %v", refusal)
			}
			_, ok := budget.tracker.add(WithBodyAlreadyRead(t.Context()), bodyTenant{key: "org:other", hasKey: true}, 5*mib, 0)
			if ok != c.call {
				t.Errorf("a call of another organization gets room %v beside %d of %d, want %v", ok, budget.tracker.batches, c.limit, c.call)
			}
		})
	}
}

func TestWhatABatchCountsFor(t *testing.T) {
	list := `{"messages":[` + strings.Repeat(`{},`, 999) + `{}]}` // much more memory than text
	small, large := textItem(100_000), textItem(500_000)
	texts := append(slices.Repeat([]string{small}, 39), large)
	slices.Reverse(texts[20:])
	bytes := func(text string) int64 { return int64(len(text)) }
	const messages = 1000
	for name, c := range map[string]struct {
		items  []BatchItemSize
		checks CallerChecks
		atOnce int
		want   int64
	}{
		// What they keep, and the ten largest.
		"texts, ten at once": {batchItems(texts...), NoChecks, 10, (39*bytes(small)+bytes(large))*3/2/5 + 40*(390+3*48+585)/5 + 9*bytes(small) + bytes(large)},
		// Never more than the text of all.
		"texts, all at once":  {batchItems(texts...), NoChecks, 1000, 39*bytes(small) + bytes(large)},
		"a list, one at once": {batchItems(list), NoChecks, 1, (390 + 48 + messages*585) / 5},
		// What they keep without the checks, and what one needs with them.
		"lists and checks": {batchItems(slices.Repeat([]string{list}, 20)...), RewritingChecks, 1, 20*(bytes(list)*3/2+390+48+messages*585)/5 + (48+messages*630)/5},
	} {
		t.Run(name, func(t *testing.T) {
			if got, _ := batchCharge(c.items, c.checks, c.atOnce); got < c.want-2 || got > c.want+2 { // rounding
				t.Errorf("counts for %d, want %d", got, c.want)
			}
		})
	}
}

// The items counted one by one are the lists of the whole body.
func TestBatchItemsCountAsTheBodyDoes(t *testing.T) {
	texts := []string{textItem(10), `null`, `{}`, ` {"metadata":{"a":{"b":1},"c":[{"d":2},3]},"response_format":{"type":"x"},"tools":[{"function":{"parameters":{"e":[4]}}}]}`, `{"messages":[{"content":["a",{"text":"b"}],"tool_calls":[{}]},null],"stop":["x","y"],"tools":[{}]}`, `{"logit_bias":{"1":2},"n":3}`}
	body := []byte(`{"requests":[` + strings.Join(texts, ",") + `]}`)
	count := countEntries(entryLists["/v1/batches"], body)
	items := batchItems(texts...)
	for checks := NoChecks; checks <= RewritingChecks; checks++ {
		want, _, _, _ := count.memory(checks)
		got := int64(objectMemory + keyMemory) // the body itself and its "requests"
		for _, item := range items {
			got += item.entries[checks] + batchItemMemory
		}
		if got != want {
			t.Errorf("checks %d: the items take %d, the body %d", checks, got, want)
		}
	}
}

// submitBatch sends a batch of texts through the budget. submitted gets its room while
// its call is in progress.
func submitBatch(budget *BodyBudget, chunked bool, submitted func(*BatchRoom, *models.APIError), texts ...string) *httptest.ResponseRecorder {
	h := budget.Limit(0)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if _, err := io.ReadAll(r.Body); errors.Is(err, ErrInFlightBodyBudgetExceeded) {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		room, refusal := budget.RoomForBatch(r.Context(), auth.Identity{}, NoChecks, batchItems(texts...), 1)
		submitted(room, refusal)
	}))
	r := withOrgIdentity(httptest.NewRequest(http.MethodPost, "/v1/batches", strings.NewReader(`{"requests":[`+strings.Join(texts, ",")+`]}`)), "one")
	if chunked {
		r.ContentLength = -1
	}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	return w
}

// What a submit call holds becomes the room of its batch, whichever of them ends first.
func TestTheRoomOfASubmitPassesToItsBatch(t *testing.T) {
	texts := []string{textItem(1000), textItem(1000), textItem(1000), textItem(1000)}
	body := int64(len(`{"requests":[]}`) + 4*len(texts[0]) + 3)
	held, _ := batchCharge(batchItems(texts...), NoChecks, 1)
	if held >= body {
		t.Fatalf("the batch counts for %d of %d, want less", held, body)
	}
	for _, chunked := range []bool{false, true} {
		budget := NewBodyBudget(1<<20, 1<<18, 0, 0)
		var room *BatchRoom
		submitBatch(budget, chunked, func(got *BatchRoom, _ *models.APIError) {
			room = got
			budgetHolds(t, "submitted", budget, body, held)
		}, texts...)
		budgetHolds(t, "the call has ended", budget, held, held)
		var both sync.WaitGroup
		for range 2 {
			both.Go(room.GiveBack)
		}
		both.Wait()
		budgetHolds(t, "the batch has ended", budget, 0, 0)

		submitBatch(budget, chunked, func(room *BatchRoom, _ *models.APIError) {
			room.GiveBack()
			budgetHolds(t, "the batch ended first", budget, body-held, 0)
		}, texts...)
		budgetHolds(t, "the call ended last", budget, 0, 0)
	}
}

// A batch that is too small for its call to be counted holds its room all the same.
func TestASmallBatchHoldsRoom(t *testing.T) {
	budget := NewBodyBudget(1<<20, 1<<18, 0, 0)
	var room *BatchRoom
	submitBatch(budget, false, func(got *BatchRoom, _ *models.APIError) { room = got }, textItem(1))
	held, _ := batchCharge(batchItems(textItem(1)), NoChecks, 1)
	budgetHolds(t, "open", budget, held, held)
	room.GiveBack()
	budgetHolds(t, "ended", budget, 0, 0)
}

type unreadableBody struct{ t *testing.T }

func (b unreadableBody) Read([]byte) (int, error) {
	b.t.Error("the body was read")
	return 0, io.EOF
}

func wantsTooManyBatches(t *testing.T, w *httptest.ResponseRecorder) {
	t.Helper()
	if w.Code != http.StatusServiceUnavailable || w.Header().Get("Retry-After") != "30" || !strings.Contains(w.Body.String(), "server_overloaded") {
		t.Errorf("%d, Retry-After %q: %s, want 503 server_overloaded with 30", w.Code, w.Header().Get("Retry-After"), w.Body.String())
	}
}

// A declared length that already asks for too much is refused with the body unread, and
// at once; with the least that it could hold, it goes on.
func TestABatchWithoutRoomIsRefusedUnread(t *testing.T) {
	budget := NewBodyBudget(256<<10, 64<<10, 96<<10, 0)
	h := budget.Limit(0)(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusAccepted) }))
	send := func(path string, length int64, body io.Reader) *httptest.ResponseRecorder {
		r := withOrgIdentity(httptest.NewRequest(http.MethodPost, path, body), "one")
		r.ContentLength = length
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		return w
	}
	budget.tracker.addBatch(bodyTenant{key: "org:one", hasKey: true}, 40<<10, new(atomic.Int64)) // 8 KiB of its part are left

	wantsTooManyBatches(t, send("/v1/batches", 28<<10, unreadableBody{t}))
	budgetHolds(t, "refused", budget, 40<<10, 40<<10)
	if w := send("/v1/batches", 26<<10, http.NoBody); w.Code != http.StatusAccepted {
		t.Errorf("a batch that may fit = %d, want it to go on", w.Code)
	}
	if w := send("/v1/chat/completions", 28<<10, http.NoBody); w.Code != http.StatusAccepted {
		t.Errorf("a call of the same length = %d, want it to go on", w.Code)
	}
	if w := send("/v1/batches", -1, http.NoBody); w.Code != http.StatusAccepted {
		t.Errorf("a batch of unknown length = %d, want it to go on", w.Code)
	}

	texts := []string{textItem(26 << 10)}
	for _, chunked := range []bool{false, true} { // now the items tell
		submitBatch(budget, chunked, func(room *BatchRoom, refusal *models.APIError) {
			if room != nil || refusal == nil || refusal.RetryAfter != "30" {
				t.Errorf("chunked %v: room %v and answer %v, want a refusal", chunked, room, refusal)
			}
		}, texts...)
		budgetHolds(t, "refused after the body", budget, 40<<10, 40<<10)
	}
}

// An item asks for no room when its batch holds it, also for its list entries, and an
// item with too many of them is still refused.
func TestItemsOfABatchWithRoomAskForNone(t *testing.T) {
	budget := NewBodyBudget(100_000, 25_000, 0, 0)
	if !budget.tracker.addBatch(bodyTenant{}, 90_000, new(atomic.Int64)) {
		t.Fatal("no room for a batch alone")
	}
	h := budget.Limit(0)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		if RoomForEntries(w, r, "/v1/chat/completions", func() CallerChecks { return NoChecks }, body) {
			w.WriteHeader(http.StatusOK)
		}
	}))
	entries := func(n int) string { return `{"messages":[` + strings.Repeat(`{},`, n) + `{}]}` }
	for name, c := range map[string]struct {
		body         string
		alone, batch int
	}{
		"a long text":      {textItem(60_000), http.StatusServiceUnavailable, http.StatusOK},
		"a long list":      {entries(1000), http.StatusServiceUnavailable, http.StatusOK},
		"too many entries": {entries(3000), http.StatusRequestEntityTooLarge, http.StatusRequestEntityTooLarge},
	} {
		for ofBatch, want := range map[bool]int{false: c.alone, true: c.batch} {
			r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(c.body))
			if ofBatch {
				r = r.WithContext((&BatchRoom{}).ForItems(r.Context()))
			}
			w := httptest.NewRecorder()
			h.ServeHTTP(w, r)
			if w.Code != want {
				t.Errorf("%s, of the batch %v = %d, want %d", name, ofBatch, w.Code, want)
			}
			budgetHolds(t, name, budget, 90_000, 90_000)
		}
	}
}

func TestBatchesAreNotCountedWithoutALimit(t *testing.T) {
	for name, budget := range map[string]*BodyBudget{
		"no limit":                       NewBodyBudget(0, 0, 0, 0),
		"a limit for organizations only": NewBodyBudget(0, 100, 100, 0),
	} {
		room, refusal := budget.RoomForBatch(context.Background(), auth.Identity{OrgID: "one"}, NoChecks, batchItems(textItem(1000)), 1)
		if room != nil || refusal != nil {
			t.Errorf("%s: room %v and answer %v, want none", name, room, refusal)
		}
		r := httptest.NewRequest(http.MethodPost, "/v1/batches", unreadableBody{t})
		r.ContentLength = 1 << 30
		if budget.RefusedBatch(httptest.NewRecorder(), r) {
			t.Errorf("%s: the batch was refused", name)
		}
	}
}

// On a small gateway (1 GiB), one organization's batches are capped at half of the room
// for all batches, so a second organization still gets in. At 4 GiB nothing changes, and
// one larger batch still runs when no other batch is open.
func TestSmallGatewayLeavesBatchRoomForAnotherOrg(t *testing.T) {
	const mib = 1 << 20
	one := bodyTenant{key: "one", hasKey: true}
	other := bodyTenant{key: "other", hasKey: true}
	for name, c := range map[string]struct {
		totalLimit int64
		orgMax     int64
		orgCap     int64
		first      int64
		second     int64
	}{
		"1 GiB, no memory cache": {82 * mib, 64 * mib, 20*mib + 512<<10, 10 * mib, 10*mib + 512<<10},
		"1 GiB, memory cache on": {54 * mib, 64 * mib, 13*mib + 512<<10, 7 * mib, 6*mib + 512<<10},
		"4 GiB":                  {256 * mib, 96 * mib, 48 * mib, 40 * mib, 8 * mib},
	} {
		t.Run(name, func(t *testing.T) {
			b := NewBodyBudget(c.totalLimit, c.totalLimit/16*5, c.orgMax, 0).tracker
			if !b.addBatch(one, c.first, new(atomic.Int64)) {
				t.Fatalf("first batch of %d did not fit", c.first)
			}
			if !b.addBatch(one, c.second, new(atomic.Int64)) {
				t.Fatalf("second batch of %d did not fit within %d", c.second, c.orgCap)
			}
			if b.addBatch(one, 1, new(atomic.Int64)) {
				t.Fatalf("one organization exceeded its batch cap %d", c.orgCap)
			}
			if !b.addBatch(other, c.orgCap, new(atomic.Int64)) {
				t.Fatalf("second organization could not get %d beside the first", c.orgCap)
			}
		})
	}

	t.Run("one larger batch still runs alone on 1 GiB", func(t *testing.T) {
		b := NewBodyBudget(82*mib, 82*mib/16*5, 64*mib, 0).tracker
		if !b.addBatch(one, 30*mib, new(atomic.Int64)) {
			t.Fatal("a single larger batch did not fit when no other batch was open")
		}
		if b.addBatch(one, 1, new(atomic.Int64)) {
			t.Fatal("a second batch of the same organization fit past its cap")
		}
		if !b.addBatch(other, 11*mib, new(atomic.Int64)) {
			t.Fatal("another organization could not use the remaining batch room")
		}
	})
}
