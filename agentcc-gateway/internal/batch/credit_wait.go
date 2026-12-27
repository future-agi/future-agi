package batch

import (
	"context"
	"errors"
	"log/slog"
	"net/http"
	"slices"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// metaCreditHeld is the metadata key a BatchHandler sets when the item was
// refused, before it was sent to any model, because calls in flight hold the
// organization's credit. The item can be sent again when one of them has ended.
const metaCreditHeld = "credit_held"

// metaCreditPaid is the key it sets on an answer that the organization's credit
// paid for. No other answer shows that credit is free.
const metaCreditPaid = "credit_paid"

// creditWait is how long an item refused for held credit waits when no call of
// its own batch runs: first, then twice as long each time, at most longest. When
// credit paid for no item in the time end after a refusal, a refusal is the item's
// result. end is above the life of a hold that a stopped gateway leaves behind
// (managed.hold_ttl).
type creditWait struct{ first, longest, end time.Duration }

var defaultCreditWait = creditWait{first: 2 * time.Second, longest: 30 * time.Second, end: 20 * time.Minute}

// places are the calls a batch runs at once; next tells who gets a free one. A
// refusal for held credit leaves only the places of the calls that still run, so
// the batch tries again when one of them ends and not before. Answered items open
// the others again, one at a time.
type places struct {
	wait creditWait
	room Room        // see Room.Start; nil when nothing is counted
	full atomic.Bool // the room is: no other item of the batch starts
	// gate has the places of all batches. A place here comes with one there.
	gate   *sharedPlaces
	tenant string

	mu         sync.Mutex
	most       int // max_concurrency
	open       int
	running    int
	items      []int // not started yet, see runAll
	run        func(item int)
	waiting    []chan struct{} // items that were refused
	answered   int             // items since a place opened or an item was refused
	need       int             // answered items that open a place: most, and at most 8 times most
	opened     bool            // the items are the first since a place opened
	pause      time.Duration
	paused     bool
	refusedAt  time.Time // the first refusal since credit last paid for an item, zero when none
	over       bool      // the wait is over: a refusal is a result
	triedAgain int
}

func newPlaces(n int, wait creditWait) *places {
	if wait == (creditWait{}) {
		wait = defaultCreditWait
	}
	return &places{wait: wait, most: n, open: n, need: n}
}

// runAll calls run for each of items, in a goroutine that starts when the item has its
// place: one that waits costs no stack. It returns when all have ended. Once ctx or stop
// ends, the others start too, and first tells each of them that it may not be sent.
func (p *places) runAll(ctx context.Context, stop <-chan struct{}, items []int, run func(item int)) {
	var wg sync.WaitGroup
	wg.Add(len(items))
	p.mu.Lock()
	p.items, p.run = items, func(item int) {
		defer wg.Done()
		run(item)
	}
	p.next()
	p.mu.Unlock()
	ended := make(chan struct{})
	go func() {
		wg.Wait()
		close(ended)
	}()
	select {
	case <-ended:
		return
	case <-ctx.Done():
	case <-stop:
	}
	p.mu.Lock()
	for _, item := range p.items {
		p.running++
		go p.run(item)
	}
	p.items = nil
	p.mu.Unlock()
	<-ended
}

// take waits for a place, for an item that was refused, and then as mayRun.
func (p *places) take(ctx context.Context, stop <-chan struct{}) bool {
	ready := make(chan struct{})
	p.mu.Lock()
	p.waiting = append(p.waiting, ready)
	p.next()
	p.mu.Unlock()
	select {
	case <-ready:
	case <-ctx.Done():
	case <-stop:
	}
	return p.mayRun(ctx, stop, ready)
}

// first is take for an item that runAll started, which has its place.
func (p *places) first(ctx context.Context, stop <-chan struct{}) bool {
	return p.mayRun(ctx, stop, nil)
}

// mayRun waits for what an item needs besides its place here: the memory of a result, and
// a place among all batches. It reports false, and holds none, once ctx or stop ends, or
// the memory is full.
func (p *places) mayRun(ctx context.Context, stop <-chan struct{}, ready chan struct{}) bool {
	for {
		// Memory first: an item that waits for it keeps no place from the batches that may go on.
		ok := !p.full.Load()
		if ok && p.room != nil {
			var full bool
			if ok, full = p.room.Start(ctx, stop); full {
				p.full.Store(true)
			}
		}
		ended := ctx.Err() != nil
		select {
		case <-stop:
			ended = true
		default:
		}
		if !ok {
			break
		}
		if ended || !p.gate.take(ctx, stop, p) {
			p.noResult()
			break
		}
		// Results that came while it waited for the place can have filled the memory.
		if p.room == nil || p.room.StillFits() {
			return true
		}
		p.gate.leave(p)
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	if i := slices.Index(p.waiting, ready); i >= 0 {
		p.waiting = slices.Delete(p.waiting, i, i+1)
	} else {
		p.running--
		p.next()
	}
	return false
}

// noResult gives back the memory that take got for an item that has no result.
func (p *places) noResult() {
	if p.room != nil {
		p.room.Ended(0)
	}
}

// next gives the free places to the items that wait: first to those that were not sent
// yet, then to those that were refused. p.mu is held.
func (p *places) next() {
	for !p.paused && p.running < p.open {
		switch {
		case len(p.items) > 0:
			go p.run(p.items[0])
			p.items = p.items[1:]
		case len(p.waiting) > 0:
			close(p.waiting[0])
			p.waiting = p.waiting[1:]
		default:
			return
		}
		p.running++
	}
}

// release gives back the place of an item that has its result.
func (p *places) release(paid bool) {
	p.gate.leave(p)
	p.mu.Lock()
	defer p.mu.Unlock()
	p.running--
	if paid {
		p.refusedAt, p.pause, p.paused, p.over = time.Time{}, 0, false, false
	}
	p.answered++
	if p.answered >= p.need {
		if p.opened { // the last place that opened was of use
			p.need = p.most
		}
		p.answered, p.opened = 0, p.open < p.most
		if p.opened {
			p.open++
		}
	}
	p.next()
}

// refused gives back the place of an item refused for held credit, which takes
// one again. It reports false, and the item keeps its place, when the wait is over.
// All places are open then: the other items are refused at once or need no credit.
func (p *places) refused() bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.refusedAt.IsZero() {
		p.refusedAt = time.Now()
	}
	if p.over || p.running == 1 && time.Since(p.refusedAt) >= p.wait.end {
		p.over, p.open = true, p.most
		return false
	}
	p.gate.leave(p)
	p.noResult()
	p.triedAgain++
	p.running--
	if p.opened { // too early: open the next one later
		p.need = min(2*p.need, 8*p.most)
	}
	p.open, p.answered, p.opened = max(p.running, 1), 0, false
	if p.running == 0 { // a call outside the batch holds the credit
		p.pause = min(max(2*p.pause, p.wait.first), p.wait.longest)
		p.paused = true
		time.AfterFunc(p.pause, func() {
			p.mu.Lock()
			defer p.mu.Unlock()
			p.paused = false
			p.next()
		})
	}
	return true
}

// logTries tells how many tries have no row in the request log (itemLog).
func (p *places) logTries(batchID string) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.triedAgain > 0 {
		slog.Info("batch: items waited for credit that calls in flight hold", "batch_id", batchID, "refused_tries", p.triedAgain)
	}
}

// itemLog gives an item one row in the request log, however often it is sent: it
// holds the row of a refused try until the item is sent again or has its result.
// So a batch holds at most one row, without bodies, for each waiting item. A batch
// that a caller sends has at most 1,000 items.
type itemLog struct {
	mu   sync.Mutex
	row  models.LogRow
	done bool
}

// take is the models.LogRowTaker of the item's calls.
func (l *itemLog) take(row models.LogRow) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.done { // the item did not wait for this call (callWithinDeadline)
		row.Send()
		return
	}
	l.row = row
}

// wait keeps the row for an item that waits, without the bodies.
func (l *itemLog) wait() {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.row != nil {
		l.row.DropBodies()
	}
}

// drop forgets the row: the item is sent again.
func (l *itemLog) drop() {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.row = nil
}

// end sends the row that is left: the item has its result.
func (l *itemLog) end() {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.done = true
	if l.row != nil {
		l.row.Send()
		l.row = nil
	}
}

// creditHeld reports whether err is the refusal of a call whose credit is held
// by other calls in flight. No other 402 passes by itself.
func creditHeld(err error) bool {
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) || apiErr.Status != http.StatusPaymentRequired || apiErr.Code != "managed_credits_insufficient" {
		return false
	}
	meta, _ := apiErr.Metadata.(map[string]any)
	return meta["limit_source"] == models.LimitSourceInFlight
}
