package middleware

import (
	"context"
	"log/slog"
	"net/http"
	"slices"
	"sync"
	"sync/atomic"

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

// BatchRoom is what an open batch holds of the budget.
type BatchRoom struct{ giveBack func() }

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
		return nil, errTooManyBatches()
	}
	return &BatchRoom{giveBack: sync.OnceFunc(func() { b.tracker.releaseBatch(call.org, n) })}, nil
}

// RefusedBatch answers the submit of a batch that gets no room whatever its requests
// are, before its body is read, and reports whether it did. The length of the body
// tells the least that the batch would hold. The organization's own part counts only
// when r names it already.
func (b *BodyBudget) RefusedBatch(w http.ResponseWriter, r *http.Request) bool {
	if b == nil || b.tracker.totalLimit <= 0 || r.ContentLength <= 0 {
		return false
	}
	b.tracker.mu.Lock()
	fits := b.tracker.batchFits(bodyTenantOf(r), int64(keptPerByte*float64(r.ContentLength))/plannedPerByte)
	b.tracker.mu.Unlock()
	if !fits {
		writeGateError(w, r, errTooManyBatches())
	}
	return !fits
}

const tooManyEntriesOfBatch = "The requests of this batch have too many list entries; please send them as several smaller batches"

func errTooManyBatches() *models.APIError {
	return &models.APIError{
		Status:     http.StatusServiceUnavailable,
		Type:       models.ErrTypeServer,
		Code:       "server_overloaded",
		Message:    "Too many batches are still running; please send this one again later",
		RetryAfter: "30",
	}
}

// batchFits says whether the open batches leave n for one more of org; b.mu is held. A
// batch larger than the part of its org, or a text larger than the part of all, runs when
// no other batch has something of that part.
func (b *bodyBudgetTracker) batchFits(org bodyTenant, n int64) bool {
	all := partForBatches(b.totalLimit)
	if b.batches > 0 && n > all-b.batches {
		return false
	}
	held := b.batchesByOrg[org.key]
	if held <= 0 || b.orgMax <= 0 || !org.hasKey {
		return true
	}
	return n <= min(partForBatches(b.mostOfOrg(org)), partForBatches(all))-held
}

// addBatch charges n to a batch of org, and reports whether it fits. What its call holds
// already, charged, becomes a part of n in the same step.
func (b *bodyBudgetTracker) addBatch(org bodyTenant, n int64, charged *atomic.Int64) bool {
	b.mu.Lock()
	defer b.mu.Unlock()
	own := charged.Load()
	more := max(n-own, 0)
	if !b.batchFits(org, n) || more > 0 && !b.fits(&waitingBody{org: org, n: more, own: own}) {
		return false
	}
	b.hold(org, more)
	charged.Add(more - n)
	b.batches += n
	b.batchesByOrg[org.key] += n
	return true
}

// releaseBatch gives back the n that a batch of org holds.
func (b *bodyBudgetTracker) releaseBatch(org bodyTenant, n int64) {
	b.mu.Lock()
	b.batches -= n
	if b.batchesByOrg[org.key] -= n; b.batchesByOrg[org.key] <= 0 {
		delete(b.batchesByOrg, org.key)
	}
	b.mu.Unlock()
	b.release(org, n)
}
