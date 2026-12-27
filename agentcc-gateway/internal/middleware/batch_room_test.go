package middleware

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"math"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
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
	budget.tracker.releaseBatch(&BatchRoom{budget: budget.tracker, org: org}, 90)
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

// budgetForResults has 256, of which batches have 128. The numbers are what results take
// of it.
func budgetForResults(room, least, most int64) *BodyBudget {
	b := NewBodyBudget(256, 0, 0, 0)
	b.ResultsMayUse(room*plannedPerByte, least*plannedPerByte, most*plannedPerByte, math.MaxInt64)
	return b
}

// starts waits until an item of room may start, and ends the item.
func starts(ctx context.Context, room *BatchRoom, stop <-chan struct{}) {
	if ok, _ := room.Start(ctx, stop); ok {
		room.Ended(0)
	}
}

// openBatchOf is an open batch whose requests hold nothing. Its removal is added to gone.
func openBatchOf(b *BodyBudget, org string, gone *[]string) *BatchRoom {
	room := &BatchRoom{budget: b.tracker, org: bodyTenant{key: org, hasKey: true}}
	room.giveBack = func() { b.tracker.releaseBatch(room, 0) }
	room.drop = func() {
		room.Forget()
		*gone = append(*gone, org)
	}
	b.tracker.mu.Lock()
	defer b.tracker.mu.Unlock()
	b.tracker.kept.open = append(b.tracker.kept.open, room)
	return room
}

func wasRead(room *BatchRoom, all bool) { room.WasRead(all, room.drop) }

// 256 for all, of which batches have 128.
func TestKeptResultsTakeTheRoomOfBatches(t *testing.T) {
	const any, none = 1000, 0
	for name, c := range map[string]struct {
		room, least, kept int64
		one, other        int64 // the largest batch that fits: of the same organization, of another one
		call              int64 // the largest call of a third one, beside another call
	}{
		"nothing kept":                            {one: any, other: any, call: 255},
		"a part":                                  {kept: 40, one: 88, other: 88, call: 215},
		"seven eighths":                           {kept: 112, one: 16, other: 16, call: 143},
		"more than that":                          {kept: 113, one: none, other: 15, call: 142},
		"more than all":                           {kept: 1000, one: none, other: none, call: 127},
		"in the memory outside the budget":        {room: 100, kept: 100, one: any, other: any, call: 255},
		"more than that memory":                   {room: 100, kept: 150, one: 78, other: 78, call: 205},
		"more than seven eighths of both":         {room: 100, kept: 200, one: none, other: 28, call: 155},
		"a room of two floors has no such part":   {least: 64, kept: 127, one: 1, other: 1, call: 128},
		"a little more than two floors has again": {least: 63, kept: 127, one: none, other: 1, call: 128},
	} {
		t.Run(name, func(t *testing.T) {
			b := NewBodyBudget(256, 0, 96, 0)
			b.ResultsMayUse(c.room*plannedPerByte, c.least*plannedPerByte, (c.room+128)*plannedPerByte, 0)
			room := openBatchOf(b, "one", new([]string))
			fits := func(org string, n int64) bool {
				b.tracker.mu.Lock()
				defer b.tracker.mu.Unlock()
				all, ofOrg := b.tracker.batchFits(bodyTenant{key: org, hasKey: true}, n)
				return all && ofOrg
			}
			call := func(n int64) bool {
				b.tracker.mu.Lock()
				defer b.tracker.mu.Unlock()
				return b.tracker.fits(&waitingBody{n: n})
			}
			room.Keep(c.kept * plannedPerByte)
			for org, most := range map[string]int64{"one": c.one, "other": c.other} {
				if most > none && !fits(org, most) || most < any && fits(org, most+1) {
					t.Errorf("the largest batch of %s is not %d", org, most)
				}
			}
			if !call(256) {
				t.Error("results keep a call out that is alone")
			}
			b.tracker.hold(bodyTenant{}, 1)
			if !call(c.call) || call(c.call+1) {
				t.Errorf("the largest call beside another one is not %d", c.call)
			}
			b.tracker.release(bodyTenant{}, 1)
			room.Forget()
			room.Keep(1000 * plannedPerByte) // a late result of a batch that is gone
			if !fits("one", any) || !fits("other", any) || b.tracker.kept.all != 0 || len(b.tracker.kept.byOrg) > 0 {
				t.Errorf("after the batch is gone, %d are still counted", b.tracker.kept.all)
			}
		})
	}
}

// Results take no more than the batches' half from calls, also beside open batches.
func TestResultsAndOpenBatchesShareTheirHalf(t *testing.T) {
	b := budgetForResults(0, 256, 128)
	if !b.tracker.addBatch(bodyTenant{key: "one"}, 100, new(atomic.Int64)) {
		t.Fatal("no room for the batch")
	}
	openBatchOf(b, "one", new([]string)).Keep(1000 * plannedPerByte)
	atOnce := WithBodyAlreadyRead(t.Context())
	for _, c := range []struct {
		n    int64
		fits bool
	}{{156, true}, {1, false}} {
		if _, ok := b.tracker.add(atOnce, bodyTenant{key: "calls"}, c.n, 0); ok != c.fits {
			t.Errorf("a call of %d: room %v, want %v", c.n, ok, c.fits)
		}
	}
	b.tracker.release(bodyTenant{key: "calls"}, 156)
	for _, c := range []struct {
		n    int64
		fits bool
	}{{1, true}, {128, false}, {127, true}} {
		if _, ok := b.tracker.add(atOnce, bodyTenant{key: "calls"}, c.n, 0); ok != c.fits {
			t.Errorf("a call of %d beside others: room %v, want %v", c.n, ok, c.fits)
		}
	}
}

func TestACallWaitsForResultsToGo(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		b := budgetForResults(0, 256, 128)
		room := openBatchOf(b, "one", new([]string))
		room.Keep(100 * plannedPerByte)
		b.tracker.hold(bodyTenant{}, 1)
		in := make(chan bool, 1)
		go func() {
			_, ok := b.tracker.add(t.Context(), bodyTenant{}, 200, 0)
			in <- ok
		}()
		synctest.Wait()
		if len(in) > 0 {
			t.Fatal("the call did not wait")
		}
		room.Forget()
		if !<-in {
			t.Error("the call got no room when the results were gone")
		}
	})
}

// goOn reports which of the batches may start one more item.
func goOn(rooms ...*BatchRoom) string {
	var on strings.Builder
	ctx, cancel := context.WithCancel(context.Background())
	for i, room := range rooms {
		started := make(chan struct{})
		go func() {
			starts(ctx, room, nil)
			if ctx.Err() == nil {
				close(started)
			}
		}()
		synctest.Wait()
		select {
		case <-started:
			fmt.Fprint(&on, i+1)
		default:
		}
	}
	cancel()
	synctest.Wait()
	return on.String()
}

// Half of the room is for all open batches, the rest to finish the oldest. Once batches
// have ended, it is the most for that one too.
func TestTheOldestBatchHasTheSecondHalfOfTheRoom(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		b, gone := budgetForResults(0, 0, 128), new([]string)
		one, two, other := openBatchOf(b, "one", gone), openBatchOf(b, "one", gone), openBatchOf(b, "other", gone)
		is := func(when, want string) {
			t.Helper()
			if got := goOn(one, two, other); got != want {
				t.Errorf("%s: the batches %q go on, want %q", when, got, want)
			}
		}
		wakes := func(room *BatchRoom, when func()) {
			on := make(chan struct{})
			go func() {
				starts(t.Context(), room, nil)
				close(on)
			}()
			synctest.Wait()
			when()
			<-on
		}
		one.Keep(64 * plannedPerByte)
		is("half", "123")
		two.Keep(1)
		is("more than half", "1")
		one.Keep(1000 * plannedPerByte)
		is("more than all, and none has ended", "1")
		one.Keep(-1000 * plannedPerByte)
		wakes(two, one.GiveBack)
		other.Keep(64*plannedPerByte - 1)
		is("all", "2")
		other.Keep(1)
		is("more than all, and one has ended", "")
		wakes(two, one.Forget)
		wakes(other, two.GiveBack)
	})
}

// Batches that were sent together end one after the other. The first can need more than the
// room, by no more than its own results. When each is read, all end.
func TestBatchesThatWereSentTogetherEnd(t *testing.T) {
	const batches, items, item, room = 12, 10, 4, 128
	for name, read := range map[string]bool{"nobody reads": false, "each is read": true} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				b, gone := budgetForResults(0, 0, room), new([]string)
				ctx, cancel := context.WithCancel(t.Context())
				defer synctest.Wait()
				defer cancel()
				var ended atomic.Int32
				var most int64
				for range batches {
					batch := openBatchOf(b, "one", gone)
					go func() {
						for range items {
							if ok, _ := batch.Start(ctx, nil); !ok {
								return
							}
							time.Sleep(time.Second)
							batch.Ended(item * plannedPerByte)
							b.tracker.mu.Lock()
							most = max(most, b.tracker.kept.all/plannedPerByte)
							b.tracker.mu.Unlock()
						}
						batch.GiveBack()
						ended.Add(1)
						if read {
							wasRead(batch, true)
						}
					}()
				}
				time.Sleep(time.Hour)
				if n := ended.Load(); n == 0 || read && n != batches {
					t.Errorf("%d of %d batches have ended", n, batches)
				}
				b.tracker.mu.Lock()
				defer b.tracker.mu.Unlock()
				if most > room+items*item {
					t.Errorf("up to %d were in memory, want no more than %d and one batch", most, room)
				}
			})
		})
	}
}

// endedBatches are batches that have ended and keep n each.
func endedBatches(b *BodyBudget, gone *[]string, n int64, orgs ...string) []*BatchRoom {
	rooms := make([]*BatchRoom, len(orgs))
	for i, org := range orgs {
		rooms[i] = openBatchOf(b, org, gone)
		rooms[i].Keep(n * plannedPerByte)
		rooms[i].GiveBack()
	}
	return rooms
}

// New batches come before results that were read a minute ago: the first read goes first,
// and no more than the new batch needs.
func TestResultsThatWereReadGoForANewBatch(t *testing.T) {
	for name, c := range map[string]struct {
		n    int64 // what it holds, else 20
		do   func(a, b, c *BatchRoom)
		gone string // "" when it is refused
	}{
		"nobody read them": {do: func(_, _, _ *BatchRoom) { time.Sleep(50 * time.Minute) }},
		"read a minute ago": {do: func(_, b, _ *BatchRoom) {
			wasRead(b, true)
			time.Sleep(time.Minute)
		}, gone: "b"},
		"read less than a minute ago": {do: func(_, b, _ *BatchRoom) {
			wasRead(b, true)
			time.Sleep(time.Minute - 1500*time.Millisecond)
		}},
		"the first read goes": {do: func(a, b, c *BatchRoom) {
			wasRead(c, true)
			wasRead(a, true)
			wasRead(b, true)
			time.Sleep(time.Minute)
		}, gone: "c"},
		"two go when it needs them": {n: 60, do: func(a, b, c *BatchRoom) {
			wasRead(c, true)
			wasRead(a, true)
			wasRead(b, true)
			time.Sleep(time.Minute)
		}, gone: "c,a"},
		"it waits for the second of two": {n: 60, do: func(a, b, _ *BatchRoom) {
			wasRead(a, true)
			time.Sleep(50 * time.Second)
			wasRead(b, true)
			time.Sleep(20 * time.Second)
		}},
		"one is not enough and nobody read the others": {n: 60, do: func(a, _, _ *BatchRoom) {
			wasRead(a, true)
			time.Sleep(10 * time.Second)
		}},
		"larger than all of the room": {n: 200, do: func(a, b, c *BatchRoom) {
			wasRead(a, true)
			wasRead(b, true)
			time.Sleep(time.Minute)
		}},
		"a second read starts the minute again": {do: func(a, b, _ *BatchRoom) {
			wasRead(a, true)
			time.Sleep(10 * time.Second)
			wasRead(b, true)
			time.Sleep(20 * time.Second)
			wasRead(a, true)
			time.Sleep(30 * time.Second)
		}},
		"asked for again, and not read to the end": {do: func(a, b, _ *BatchRoom) {
			wasRead(a, true)
			wasRead(b, true)
			time.Sleep(time.Minute)
			wasRead(a, false)
		}, gone: "b"},
		"asked for, and never read to the end": {do: func(a, b, c *BatchRoom) {
			for _, room := range []*BatchRoom{a, b, c} {
				wasRead(room, false)
			}
			time.Sleep(time.Minute)
		}},
	} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				budget, gone := budgetForResults(0, 256, 128), new([]string) // 128 for batches
				rooms := endedBatches(budget, gone, 40, "a", "b", "c")
				c.do(rooms[0], rooms[1], rooms[2])
				n := c.n
				if n == 0 {
					n = 20
				}
				if in := budget.tracker.addBatch(bodyTenant{key: "a", hasKey: true}, n, new(atomic.Int64)); in != (c.gone != "") {
					t.Errorf("the new batch gets in: %v", in)
				}
				if got := strings.Join(*gone, ","); got != c.gone {
					t.Errorf("the batches of %q are gone, want %q", got, c.gone)
				}
				if kept := budget.tracker.kept.all; kept != int64(120-40*len(*gone))*plannedPerByte || kept != budget.tracker.kept.ended {
					t.Errorf("%d counted, %d of ended batches", kept, budget.tracker.kept.ended)
				}
			})
		})
	}
}

// When only the part of its own organization is full, those of others stay.
func TestANewBatchRemovesNoResultsOfOthersForItsOwnPart(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		b, gone := budgetForResults(100, 0, 228), new([]string) // 199 of 228 for one organization
		for _, room := range endedBatches(b, gone, 10, "other", "one") {
			wasRead(room, true)
		}
		endedBatches(b, gone, 195, "one")
		time.Sleep(time.Minute)
		if !b.tracker.addBatch(bodyTenant{key: "one", hasKey: true}, 1, new(atomic.Int64)) || !slices.Equal(*gone, []string{"one"}) {
			t.Errorf("the batches of %v are gone, want the one of the same organization", *gone)
		}
	})
}

// A batch is refused before its body is read only when no removal would let it in, and
// that removes nothing yet. One with an idempotency key goes on: it can be a repeat.
func TestRefusedBatchKnowsWhatCanGo(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		b, gone := budgetForResults(0, 256, 128), new([]string)
		rooms := endedBatches(b, gone, 65, "one", "one")
		refused := func(key string) string {
			r := httptest.NewRequest(http.MethodPost, "/v1/batches", nil)
			r.ContentLength = 100
			r.Header.Set("Idempotency-Key", key)
			w := httptest.NewRecorder()
			if !b.RefusedBatch(w, r) {
				return ""
			}
			return w.Header().Get("Retry-After")
		}
		if got := refused(""); got != "30" {
			t.Errorf("nobody read the results: Retry-After %q, want 30", got)
		}
		if got := refused("k"); got != "" {
			t.Errorf("a possible repeat is refused with Retry-After %q", got)
		}
		wasRead(rooms[0], true)
		time.Sleep(20 * time.Second)
		if got := refused(""); got != "30" {
			t.Errorf("read 20 s ago: Retry-After %q, want 30", got)
		}
		time.Sleep(40 * time.Second)
		if got := refused(""); got != "" || len(*gone) > 0 || b.tracker.kept.all != 130*plannedPerByte {
			t.Errorf("read a minute ago: Retry-After %q, %v gone, %d counted", got, *gone, b.tracker.kept.all)
		}
	})
}

// An open batch that waits for the results of ended ones takes those that were read, also
// when nobody submits a new batch.
func TestAnOpenBatchGoesOnWhenResultsWereRead(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		b, gone := budgetForResults(0, 256, 128), new([]string)
		rooms := endedBatches(b, gone, 65, "a", "b")
		start := time.Now()
		went := make(chan time.Duration, 1)
		go func() {
			starts(t.Context(), openBatchOf(b, "open", gone), nil)
			went <- time.Since(start)
		}()
		time.Sleep(10 * time.Second)
		wasRead(rooms[1], true)
		time.Sleep(time.Hour)
		if on := <-went; on != 70*time.Second || !slices.Equal(*gone, []string{"b"}) {
			t.Errorf("it went on after %s, and the batches of %v are gone; want 1m10s and b", on, *gone)
		}
	})
}

func TestABatchThatIsGoneIsNotRead(t *testing.T) {
	b := budgetForResults(0, 0, 128)
	room := endedBatches(b, new([]string), 1, "one")[0]
	wasRead(room, true)
	room.Forget()
	wasRead(room, true)
	if n := len(b.tracker.kept.read); n > 0 {
		t.Errorf("%d batches wait to go", n)
	}
}

// The log says once for each batch that it waits, and what the operator can do.
func TestAnItemThatWaitsForResultsStops(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		var log bytes.Buffer
		defer slog.SetDefault(slog.Default())
		slog.SetDefault(slog.New(slog.NewTextHandler(&log, nil)))
		b, gone := budgetForResults(0, 256, 128), new([]string)
		endedBatches(b, gone, 130, "one")
		stop := make(chan struct{})
		go func() {
			time.Sleep(time.Minute)
			close(stop)
		}()
		start := time.Now()
		room := openBatchOf(b, "one", gone)
		starts(t.Context(), room, stop)
		if waited := time.Since(start); waited != time.Minute {
			t.Errorf("it waited %s, want until the stop after 1m", waited)
		}
		starts(t.Context(), room, stop)
		if n := strings.Count(log.String(), "state_dir.path"); n != 1 {
			t.Errorf("%d lines say what to do, want 1: %s", n, &log)
		}
	})
}

// A limit for bodies that is larger than the memory leaves results no more than the
// memory, and never less than their room.
func TestResultsNeverPlanForMoreThanTheMemory(t *testing.T) {
	for name, c := range map[string]struct{ room, memory, most int64 }{
		"the memory is larger":           {memory: 200, most: 128},
		"the part of the bodies is more": {memory: 100, most: 100},
		"no memory is left":              {room: 40, memory: -50, most: 40},
	} {
		b, gone := budgetForResults(c.room, 0, c.memory), new([]string)
		openBatchOf(b, "oldest", gone).Keep(c.most / 2 * plannedPerByte)
		room := openBatchOf(b, "later", gone)
		if !room.mayStart() {
			t.Errorf("%s: with half of %d the later batch waits", name, c.most)
		}
		room.Keep(plannedPerByte)
		if room.mayStart() {
			t.Errorf("%s: with more than half of %d the later batch goes on", name, c.most)
		}
	}
}
