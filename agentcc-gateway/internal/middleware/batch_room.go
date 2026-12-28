package middleware

import (
	"context"
	"log/slog"
	"math"
	"net/http"
	"slices"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// batchRoute is the route that takes a batch of an API key.
const batchRoute = "/v1/batches"

const (
	// batchPart is the part of the budget that the open batches hold at most, and the
	// part of what one org may hold that its batches do (capped at batchPart of the
	// room for all batches): the rest stays free for calls, which are over much sooner.
	batchPart = 0.5
	// keptPerByte is the memory that a batch keeps for each byte of its requests, on
	// top of their list entries.
	keptPerByte = 1.5
	// batchItemMemory is what one request of a batch costs on top of its text and lists.
	batchItemMemory = 390
	// runningNeeds is how often the result of a running item counts near the memory limit of
	// the gateway: its answer is read, decoded and written there.
	runningNeeds = 3
)

func partForBatches(n int64) int64 { return int64(float64(n) * batchPart) }

// BatchItemSize is what one request of a batch takes: the bytes of its text, and the
// memory of its list entries for each CallerChecks.
type BatchItemSize struct {
	bytes   int64
	entries [RewritingChecks + 1]int64
}

// SizeOfBatchItem measures the JSON text of one request of a batch.
func SizeOfBatchItem(raw []byte) BatchItemSize {
	size := BatchItemSize{bytes: int64(len(raw))}
	count := countEntries(chatLists, raw)
	count.maps = max(count.maps-1, 0) // the request itself is in batchItemMemory
	for checks := range size.entries {
		size.entries[checks], _, _, _ = count.memory(CallerChecks(checks))
	}
	return size
}

// batchCharge is what a batch of items counts for while it is open: the memory that
// its requests keep, and what the atOnce largest of them need when they run. It is
// never more than the body of the batch counts for. bytes is the text of the items.
func batchCharge(items []BatchItemSize, checks CallerChecks, atOnce int) (n, bytes int64) {
	var entries, kept, running int64
	each := make([]int64, len(items))
	for i, item := range items {
		bytes += item.bytes
		entries += item.entries[checks] + batchItemMemory
		kept += item.entries[NoChecks] + batchItemMemory
		each[i] = max(item.bytes, item.entries[checks]/plannedPerByte)
	}
	kept += int64(keptPerByte * float64(bytes))
	slices.Sort(each)
	for _, n := range each[len(each)-min(atOnce, len(each)):] {
		running += n
	}
	return min(max(bytes, entries/plannedPerByte), kept/plannedPerByte+running), bytes
}

// BatchRoom is what a batch holds of the budget: the room for its requests while it is
// open, and that of its results for as long as the gateway's memory has them.
type BatchRoom struct {
	giveBack func()
	budget   *bodyBudgetTracker
	org      bodyTenant
	// budget.mu is held for the rest.
	kept        int64 // see Keep
	ended, gone bool
	waiting     []chan bool // see Start; true lets the item start, false is no memory
	running     int64       // items that have started and have no result yet
	expected    int64       // what they count for, see expect
	results     int64       // of the items that have ended, and the bytes of those
	resultBytes int64
	waited      bool
	full        sync.Once
	readAt      time.Time // see WasRead
	drop        func()
}

// GiveBack ends what the batch holds. A second call does nothing.
func (b *BatchRoom) GiveBack() { b.giveBack() }

type roomOfBatchKey struct{}

// ForItems marks the context of the batch's items: the batch holds their room, so they
// ask for none. An item that waited for room could wait for its own batch.
func (b *BatchRoom) ForItems(ctx context.Context) context.Context {
	return context.WithValue(ctx, roomOfBatchKey{}, true)
}

// RoomForBatch gets the room that a batch of id holds while it is open, for its items,
// of which atOnce run at once. What the submit call ctx is of holds already becomes a
// part of it. It does not wait: without room, the error is the answer. A batch can stay
// open for hours, so one that needs more than the part of all batches never runs, except
// for its text alone. The room is nil when nothing is counted.
func (b *BodyBudget) RoomForBatch(ctx context.Context, id auth.Identity, checks CallerChecks, items []BatchItemSize, atOnce int) (*BatchRoom, *models.APIError) {
	if b == nil || b.tracker.totalLimit <= 0 {
		return nil, nil
	}
	call, _ := ctx.Value(bodyRoomKey{}).(*bodyRoom)
	if call == nil { // a control-plane call is not counted
		call = &bodyRoom{}
		call.org.key, _, call.org.backend = tenantOfKey(id)
		call.org.hasKey = true
	}
	n, bytes := batchCharge(items, checks, atOnce)
	if most := max(partForBatches(b.tracker.totalLimit), bytes); n > most {
		slog.WarnContext(ctx, "batch has too many list entries", "requests", len(items), "at_once", atOnce, "body_bytes", bytes, "expected_bytes", n, "limit_bytes", most)
		return nil, errTooManyEntries(tooManyEntriesOfBatch)
	}
	n = min(n, b.tracker.totalLimit)
	if !b.tracker.addBatch(call.org, n, &call.charged) {
		return nil, b.tracker.errTooManyBatches(call.org)
	}
	room := &BatchRoom{budget: b.tracker, org: call.org}
	room.giveBack = sync.OnceFunc(func() { b.tracker.releaseBatch(room, n) })
	b.tracker.mu.Lock()
	b.tracker.kept.open = append(b.tracker.kept.open, room)
	b.tracker.mu.Unlock()
	return room, nil
}

// RefusedBatch answers the submit of a batch that gets no room whatever its requests
// are, before its body is read, and reports whether it did. The length of the body
// tells the least that the batch would hold. The organization's own part counts only
// when r names it already. A batch with an idempotency key can be one that the gateway
// has, which needs no room.
func (b *BodyBudget) RefusedBatch(w http.ResponseWriter, r *http.Request) bool {
	if b == nil || b.tracker.totalLimit <= 0 || r.ContentLength <= 0 || r.Header.Get("Idempotency-Key") != "" {
		return false
	}
	org, n := bodyTenantOf(r), int64(keptPerByte*float64(r.ContentLength))/plannedPerByte
	b.tracker.mu.Lock()
	_, fits := b.tracker.canGo(org, func() (all, ofOrg bool) { return b.tracker.batchFits(org, n) })
	b.tracker.mu.Unlock()
	if !fits {
		writeGateError(w, r, b.tracker.errTooManyBatches(org))
	}
	return !fits
}

const tooManyEntriesOfBatch = "The requests of this batch have too many list entries; please send them as several smaller batches"

func (b *bodyBudgetTracker) errTooManyBatches(org bodyTenant) *models.APIError {
	refusal := &models.APIError{
		Status:     http.StatusServiceUnavailable,
		Type:       models.ErrTypeServer,
		Code:       "server_overloaded",
		Message:    "Too many batches are still running; please send this one again later",
		RetryAfter: "30",
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.kept.borrowed() > 0 || b.kept.byOrg[org.key] > b.kept.ofOrg {
		refusal.Message = "The gateway still keeps the results of earlier batches and has no room for this one. Read those results, or send this batch again later."
	}
	return refusal
}

// batchFits says whether the open batches and the results in memory leave n for one more
// of org; b.mu is held. A batch larger than the part of its org, or a text larger than the
// part of all, runs when no other batch has something of that part.
func (b *bodyBudgetTracker) batchFits(org bodyTenant, n int64) (all, ofOrg bool) {
	most := partForBatches(b.totalLimit)
	held := b.batches + b.kept.borrowed()
	all = held <= 0 || n <= most-held
	if b.kept.byOrg[org.key] > b.kept.ofOrg {
		return all, false
	}
	if held = b.batchesByOrg[org.key]; held <= 0 || b.orgMax <= 0 || !org.hasKey {
		return all, true
	}
	return all, n <= min(partForBatches(b.mostOfOrg(org)), partForBatches(most))-held
}

// addBatch charges n to a batch of org, and reports whether it fits. What its call holds
// already, charged, becomes a part of n in the same step. When it is short of room, batches
// whose results were read go for it.
func (b *bodyBudgetTracker) addBatch(org bodyTenant, n int64, charged *atomic.Int64) bool {
	b.mu.Lock()
	own := charged.Load()
	more := max(n-own, 0)
	gone, ok := b.canGo(org, func() (all, ofOrg bool) {
		all, ofOrg = b.batchFits(org, n)
		return all && (more <= 0 || b.fits(&waitingBody{org: org, n: more, own: own})), ofOrg
	})
	if ok {
		b.hold(org, more)
		charged.Add(more - n)
		b.batches += n
		b.batchesByOrg[org.key] += n
	}
	b.unlockAndDrop(gone)
	return ok
}

// releaseBatch gives back the n that the requests of room's batch hold.
func (b *bodyBudgetTracker) releaseBatch(room *BatchRoom, n int64) {
	org := room.org
	b.mu.Lock()
	b.kept.open = slices.DeleteFunc(b.kept.open, func(o *BatchRoom) bool { return o == room })
	room.ended = true
	b.kept.ended += room.kept
	b.startItems()
	b.batches -= n
	if b.batchesByOrg[org.key] -= n; b.batchesByOrg[org.key] <= 0 {
		delete(b.batchesByOrg, org.key)
	}
	b.mu.Unlock()
	b.release(org, n)
}

// keptResults counts the memory of the results that batches keep, in bytes. They fill
// room, which no other limit plans for, and then borrow what the open batches leave of
// their part of the budget. A new batch needs them below that, and so do the open ones:
// see mayStart.
type keptResults struct {
	room  int64
	most  int64 // room, and all that they can borrow
	ofOrg int64 // the most of one organization
	all   int64
	ended int64 // the part of all that batches which have ended keep
	// running is what the results of the running items will take, as far as one can tell.
	// Only the start of an item and the loans look at it.
	running int64
	whole   int64 // the most of all when only open batches keep results
	byOrg   map[string]int64
	open    []*BatchRoom // the oldest first
	read    []*BatchRoom // see WasRead; the first read first
}

func newKeptResults() keptResults {
	const unlimited = math.MaxInt64
	return keptResults{room: unlimited, most: unlimited, ofOrg: unlimited, whole: unlimited, byOrg: make(map[string]int64)}
}

// borrowed is what the results take of the budget.
func (k *keptResults) borrowed() int64 { return k.borrowedBy(k.all) }

func (k *keptResults) borrowedBy(all int64) int64 { return max(all-k.room, 0) / plannedPerByte }

func (k *keptResults) add(b *BatchRoom, n int64) {
	k.all += n
	if b.ended {
		k.ended += n
	}
	if k.byOrg[b.org.key] += n; k.byOrg[b.org.key] <= 0 {
		delete(k.byOrg, b.org.key)
	}
}

// ResultsMayUse gives the results that batches keep room bytes on top of the batches'
// part of the budget, and no more than most in all. Those of one organization leave an
// eighth to the others, unless all is no more than two times least. The oldest open batch
// may go on up to whole while no batch has ended. Without most, results have no limit.
func (b *BodyBudget) ResultsMayUse(room, least, most, whole int64) {
	if b == nil || most == 0 {
		return
	}
	k := &b.tracker.kept
	k.room = room
	k.most = max(room, min(room+partForBatches(b.tracker.totalLimit)*plannedPerByte, most))
	k.whole = max(k.most, whole)
	if k.most > 2*least {
		k.ofOrg = k.most - k.most/8
	}
}

// partOfResults is what the results take of the budget, never more than the batches'
// part: the rest stays free for calls. b.mu is held.
func (b *bodyBudgetTracker) partOfResults(borrowed int64) int64 {
	return min(borrowed, max(partForBatches(b.totalLimit)-b.batches, 0))
}

// Keep counts n more bytes for results of the batch. It never refuses: they are in memory
// already, and paid for.
func (b *BatchRoom) Keep(n int64) {
	b.budget.mu.Lock()
	if !b.gone {
		b.count(n)
	}
	b.budget.mu.Unlock()
	b.budget.tellBorrowers() // the loan can be wanted back now
}

// Forget ends what the results count for: the gateway no longer has the batch.
func (b *BatchRoom) Forget() {
	b.budget.mu.Lock()
	b.forget()
	b.budget.wakeWaiters(time.Now())
	b.budget.mu.Unlock()
	b.budget.tellBorrowers()
}

func (b *BatchRoom) forget() {
	k := &b.budget.kept
	k.read = slices.DeleteFunc(k.read, func(r *BatchRoom) bool { return r == b })
	b.count(-b.kept)
	b.gone = true
	b.budget.startItems()
}

// count adds n to what the results count for. budget.mu is held.
func (b *BatchRoom) count(n int64) {
	b.kept += n
	b.budget.kept.add(b, n)
}

// firstResult is what the result of an item counts for until its batch has a result.
const firstResult = 1 << 20

// Start waits until one more item of the batch may start. When ok, the item counts for the
// result that it will have, until Ended. When full, the memory has no room for that result
// and nothing is left that could make some. Both are false when ctx or stop ends first.
func (b *BatchRoom) Start(ctx context.Context, stop <-chan struct{}) (ok, full bool) {
	if ctx.Err() != nil {
		return false, false
	}
	t, ready := b.budget, make(chan bool, 1)
	t.mu.Lock()
	b.waiting = append(b.waiting, ready)
	t.startItems()
	t.mu.Unlock()
	for waits := true; waits; {
		b.makeRoom()
		select {
		case ok = <-ready:
			return ok, b.isFull(!ok)
		case <-time.After(time.Second): // results that were read can go now
		case <-ctx.Done():
			waits = false
		case <-stop:
			waits = false
		}
	}
	t.mu.Lock()
	i := slices.Index(b.waiting, ready)
	if i >= 0 {
		b.waiting = slices.Delete(b.waiting, i, i+1)
	}
	t.mu.Unlock()
	if i >= 0 {
		return false, false
	}
	ok = <-ready // it came just now
	return ok, b.isFull(!ok)
}

// isFull is full, which the log says once for each batch.
func (b *BatchRoom) isFull(full bool) bool {
	if full {
		b.full.Do(func() {
			slog.Warn("the results of one batch fill the memory: its other requests end with an error. Redis keeps all results outside the memory")
		})
	}
	return full
}

// Ended ends what an item that has started counts for, and counts the n bytes of its
// result in the same step. n is 0 for an item without a result.
func (b *BatchRoom) Ended(n int64) {
	b.budget.mu.Lock()
	b.running--
	if n > 0 {
		b.results++
		b.resultBytes += n
	}
	b.expect()
	if !b.gone {
		b.count(n)
	}
	b.budget.startItems()
	b.budget.mu.Unlock()
	b.budget.tellBorrowers()
}

// StillFits asks again for an item that has started and waited for its turn. When false, it
// counts for nothing any more.
func (b *BatchRoom) StillFits() bool {
	b.budget.mu.Lock()
	b.running--
	b.expect()
	ok := b.mayStart()
	if ok {
		b.running++
		b.expect()
	} else {
		b.budget.startItems()
	}
	b.budget.mu.Unlock()
	return ok
}

// nextResult is the mean result of the batch so far.
func (b *BatchRoom) nextResult() int64 {
	if b.results == 0 {
		return firstResult
	}
	return b.resultBytes / b.results
}

// expect counts the running items of the batch anew. budget.mu is held.
func (b *BatchRoom) expect() {
	n := b.running * b.nextResult()
	b.budget.kept.running += n - b.expected
	b.expected = n
}

// makeRoom lets results that were read go when an item of the batch waits and that helps.
func (b *BatchRoom) makeRoom() {
	t := b.budget
	t.mu.Lock()
	if len(b.waiting) == 0 {
		t.mu.Unlock()
		return
	}
	gone, ok := t.canGo(b.org, func() (all, ofOrg bool) { return b.mayStart(), true })
	all, ended := t.kept.all, t.kept.ended
	forOthers := ended > 0 || slices.Index(t.kept.open, b) > 0
	waits := !ok && !b.waited && forOthers && all > t.kept.most/2
	b.waited = b.waited || waits
	t.unlockAndDrop(gone)
	if waits {
		slog.Warn("the results of batches fill the memory they may use: an open batch waits until older ones end, or until results expire or were read. Redis keeps all results outside the memory, a folder in state_dir.path those of ended batches", "result_bytes", all, "ended_result_bytes", ended)
	}
}

// startItems starts the items that may start, one of each batch in turn: its first result
// tells how large the others are. Items of the oldest batch that do not fit when nothing
// else can end or be read get no memory. It follows each change to what the results count
// for; b.mu is held.
func (b *bodyBudgetTracker) startItems() {
	k := &b.kept
	for again := true; again; {
		again = false
		for _, room := range k.open {
			if len(room.waiting) > 0 && room.mayStart() {
				room.waiting[0] <- true
				room.waiting = room.waiting[1:]
				room.running++
				room.expect()
				again = true
			}
		}
	}
	if k.running > 0 || k.ended > 0 || len(k.open) == 0 {
		return
	}
	for _, room := range k.open[1:] {
		if len(room.waiting) == 0 {
			return // it starts, or ends and can make room: this comes again then
		}
	}
	oldest := k.open[0]
	for _, item := range oldest.waiting {
		item <- false
	}
	oldest.waiting = nil
}

// mayStart keeps half of the room to finish batches: past that, only the oldest open one
// goes on. Running items alone never hold up a batch that runs none, as long as their
// results have room. When no batch has ended, nothing that waits for a reader takes room, so the
// oldest goes on as long as the memory of the gateway has room. budget.mu is held.
func (b *BatchRoom) mayStart() bool {
	k := &b.budget.kept
	all, next := k.all+k.running, b.nextResult()
	if all <= k.most/2 || b.running == 0 && k.all <= k.most/2 && all+next <= k.most {
		return true
	}
	return len(k.open) > 0 && k.open[0] == b && (all <= k.most || k.ended == 0 && k.all+runningNeeds*k.running+next <= k.whole)
}

// keptAfterRead is how long the results of a batch stay at least once they were read: the
// caller can still ask for them again.
const keptAfterRead = time.Minute

// WasRead starts keptAfterRead: the caller has got all results of the batch, or, when all
// is false, asks for them. The latter counts only after a read of all. When memory is
// short, the batch can go after that, and drop removes it.
func (b *BatchRoom) WasRead(all bool, drop func()) {
	b.budget.mu.Lock()
	defer b.budget.mu.Unlock()
	k := &b.budget.kept
	if !b.gone && (all || slices.Contains(k.read, b)) {
		k.read = append(slices.DeleteFunc(k.read, func(r *BatchRoom) bool { return r == b }), b)
		b.readAt, b.drop = time.Now(), drop
	}
}

// canGo finds the batches that can go after a read, so that there is enough for all and
// for org: the first read first, and no more than it needs. When they are not enough, or
// one was read less than keptAfterRead ago, none goes. b.mu is held.
func (b *bodyBudgetTracker) canGo(org bodyTenant, enough func() (all, ofOrg bool)) (rooms []*BatchRoom, ok bool) {
	all, ofOrg := enough()
	for _, room := range b.kept.read {
		if all && ofOrg || time.Since(room.readAt) < keptAfterRead {
			break
		}
		if !all || room.org.key == org.key {
			b.kept.add(room, -room.kept)
			rooms = append(rooms, room)
			all, ofOrg = enough()
		}
	}
	for _, room := range rooms {
		b.kept.add(room, room.kept)
	}
	if !all || !ofOrg {
		return nil, false
	}
	return rooms, true
}

// unlockAndDrop takes rooms out of the count, unlocks b.mu and removes their batches. It
// is the end of each change to what batches hold, so those that borrow hear of it.
func (b *bodyBudgetTracker) unlockAndDrop(rooms []*BatchRoom) {
	for _, room := range rooms {
		room.forget()
	}
	b.mu.Unlock()
	b.tellBorrowers()
	for _, room := range rooms {
		room.drop()
	}
}
