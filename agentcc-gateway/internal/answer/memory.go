package answer

import (
	"bytes"
	"context"
	"errors"
	"io"
	"net"
	"net/http"
	"slices"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/room"
)

const (
	firstPiece = 4 << 10 // of a text whose length is not known
	mostPiece  = 1 << 20

	// usualText is the most that the reader of an ordinary answer reads.
	usualText = 10<<20 + 1

	// smallWork is the memory up to which the work on a small text needs no room.
	smallWork = 8 * SmallText

	// waitThatCounts is the part of the time for reading an answer, one tenth, from which
	// on a wait for memory can be why the time ended. Under load almost every large answer
	// waits a little.
	waitThatCounts = 10
)

// Memory is the memory for the answers of all requests. A text takes its part while it
// arrives, so the gateway reads no more of the answers than it can hold. When the text is
// here, the answer takes a part for all that the gateway makes of it, and gives back the
// part of the text. So nothing that holds a part for its work waits for one for a text.
type Memory struct {
	texts *room.Texts
	work  *room.Room
	most  int64 // that one answer gets of work

	small, begun *room.Room // see KeepSmall, nil without it
}

// NewMemory divides size bytes, nil without a limit.
func NewMemory(size int64) *Memory {
	if size <= 0 {
		return nil
	}
	texts := max(size/4, 4*usualText)
	work := max(size-texts, 8*usualText)
	last := work / 8
	return &Memory{texts: room.NewTexts(texts, usualText), work: room.New(work, 0).KeepLast(last), most: work - last}
}

// Borrow lets the answers use the memory of others when their own is full: that of texts
// for those that arrive, and that of work when slow clients hold up the next answer.
// They are two loans: a text that waits for work keeps what it has of the first.
func (m *Memory) Borrow(texts, work room.Lender) {
	m.texts.Borrow(texts)
	m.work.Borrow(work, usualText)
}

// Weight is what an answer needs for each byte of its text, the text included: while the
// gateway works on it, and while the client reads it.
type Weight struct{ Work, Sent int64 }

type holderKey struct{}

// holder is what the answers of one request hold.
type holder struct {
	memory *Memory
	caller string
	weight Weight
	client net.Conn // that the answers go to, nil when they do not or ToClient was not used
	outer  *holder  // of the request that this call runs in (WithOwnMemory), or nil

	mu      sync.Mutex
	unbound func()      // ends the bound of client, nil without one
	share   *room.Share // of the last answer that was read
	sent    int64       // what share keeps when the client reads
	reading int         // answers that are read now
	ended   bool
	waits   []wait
	done    providerDoneStamp // when the last answer was here
	places  []place           // of the provider calls that have not ended

	passes atomic.Bool  // a large event of a stream has gone into a channel (Taken)
	passed map[any]bool // by channel: whether the last event in it was large

	late     time.Duration // the waits of the answers that were here
	lateNow  int           // answers that are here and wait
	whenLate func(late time.Duration, waits bool)
}

// place is what a provider call holds of the calls that its provider may get at once.
type place struct {
	provider any
	leave    func()
	left     bool
}

// wait is one wait for memory.
type wait struct {
	from time.Time
	time time.Duration
}

// WithMemory returns ctx for a request of caller, whose answers take their parts of m.
// done gives back what the request holds.
func WithMemory(ctx context.Context, m *Memory, caller string, weight Weight) (_ context.Context, done func()) {
	h := &holder{memory: m, caller: caller, weight: weight}
	h.client, _ = ctx.Value(clientKey{}).(net.Conn)
	return context.WithValue(ctx, holderKey{}, h), h.finish
}

// WithOwnMemory returns ctx for a call that holds what it reads apart from the request
// of from: one that outlives that request, or that runs inside it. Inside it, the
// request must hold no answer: the call could wait for that memory for good.
func WithOwnMemory(ctx, from context.Context) (_ context.Context, done func()) {
	outer := holderOf(from)
	h := &holder{memory: outer.memory, caller: outer.caller, weight: outer.weight, outer: outer}
	return context.WithValue(ctx, holderKey{}, h), h.finish
}

func holderOf(ctx context.Context) *holder {
	if h, ok := ctx.Value(holderKey{}).(*holder); ok {
		return h
	}
	return &holder{}
}

func (h *holder) finish() {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.ended = true
	if h.whenLate != nil && h.lateNow > 0 { // a call that outlives the request waits
		h.whenLate(h.late, false)
	}
	h.whenLate = nil
	if h.unbound != nil { // the next answer on the connection can be of another kind
		h.unbound()
	}
	h.drop()
}

// drop gives back what the last answer holds; h.mu is held.
func (h *holder) drop() {
	if h.share != nil {
		h.share.Close()
		h.share = nil
	}
}

// Sent says that the answer to the request of ctx is encoded, so that only what the
// client still has to read is needed.
func Sent(ctx context.Context) {
	h := holderOf(ctx)
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.share != nil {
		h.share.Keep(h.sent)
	}
}

// Elapsed is what the provider needed for a call of the request of ctx that began at start:
// until its last byte was here, or until now, less the time for which its answers have
// waited for memory until then. The waits after the last byte are not in it.
func Elapsed(ctx context.Context, start time.Time) time.Duration {
	end, ok := ProviderDone(ctx)
	if !ok || end.Before(start) {
		end = time.Now()
	}
	h := holderOf(ctx)
	h.mu.Lock()
	defer h.mu.Unlock()
	elapsed := end.Sub(start)
	for _, w := range h.waits {
		if !w.from.Before(start) && w.from.Before(end) {
			elapsed -= w.time
		}
	}
	return max(elapsed, 0) // two answers can wait at once
}

// Waited is how long the answers to the request of ctx have waited for memory in the waits
// that began after start and have ended.
func Waited(ctx context.Context, start time.Time) (sum time.Duration) {
	h := holderOf(ctx)
	h.mu.Lock()
	defer h.mu.Unlock()
	for _, w := range h.waits {
		if !w.from.Before(start) {
			sum += w.time
		}
	}
	return sum
}

// waitedError is the error of an answer that has waited for memory before it ended.
type waitedError struct{ error }

func (e waitedError) Unwrap() error { return e.error }

// HasWaited reports whether err ended an answer that the gateway had let wait for memory
// for a good part of its time. It can come from that wait, so it says nothing about the
// provider.
func HasWaited(err error) bool {
	var waited waitedError
	return errors.As(err, &waited)
}

// Read reads the body of resp to its end or to max bytes, whichever comes first, as
// io.ReadAll of a limited reader does. It fails with ErrTooManyEntries.
//
// It waits for memory while it reads, as long as the time of the call lasts. An answer
// that is here waits for the memory for the work on it without a limit, as for its turn:
// it is paid for. The text is counted in the turn of the request of ctx, before anything
// decodes it.
func Read(ctx context.Context, resp *http.Response, max int64) ([]byte, error) {
	return holderOf(ctx).read(ctx, resp, max, true)
}

// soundWeight is the Weight of an answer that nobody decodes: its pieces, and the whole.
var soundWeight = Weight{Work: 2, Sent: 1}

// ReadSound is Read for an answer that is no JSON text. Sound that the gateway has made
// from an answer that it has read already needs no more than that answer holds.
func ReadSound(ctx context.Context, sound io.ReadCloser, max int64) ([]byte, error) {
	h := holderOf(ctx)
	h.mu.Lock()
	made := h.share != nil
	h.mu.Unlock()
	if made {
		return io.ReadAll(io.LimitReader(sound, max))
	}
	return h.read(ctx, &http.Response{Body: sound, ContentLength: -1}, max, false)
}

func (h *holder) read(ctx context.Context, resp *http.Response, max int64, decoded bool) ([]byte, error) {
	h.begin()
	setProviderDone(ctx, nil)
	var share *room.Share
	var sent int64
	defer func() { h.end(share, sent) }()

	length := lengthOf(resp)
	a := arrival{holder: h, start: h.newStart(mostSmall(resp, length))}
	defer a.start.close()
	if h.memory != nil {
		most := max
		if length >= 0 {
			most = min(length, max)
		}
		a.text = h.memory.texts.Text(h.caller, most)
		defer a.text.Close()
	}
	calling := ctx
	if resp.Request != nil {
		calling = resp.Request.Context() // ends with the time limit of the client too
	}
	start := time.Now()
	err := a.read(calling, resp, max)
	if err != nil {
		end, ok := calling.Deadline()
		if !ok {
			end = time.Now()
		}
		if a.waited > 0 && a.waited >= end.Sub(start)/waitThatCounts {
			err = waitedError{err}
		}
		return a.whole(), err // nobody decodes it
	}
	MarkProviderDone(ctx)
	if a.text != nil {
		a.text.Arrived(a.size)
	}
	count, weight := &scan{}, soundWeight
	if decoded {
		weight = h.weight
		InTurn(ctx, int(a.size), func() {
			for _, piece := range a.pieces {
				if _, err = count.Write(piece); err != nil {
					return
				}
			}
		})
	}
	if err != nil {
		return nil, err
	}
	if work := weight.Work*a.size + count.memory; h.memory != nil && (a.size > SmallText || work > smallWork) {
		if share = a.start.work(work); share == nil {
			share, work = h.memory.work.Share(h.caller), min(work, h.memory.most)
		}
		if !share.Grow(work) {
			h.leaveProvider()
			h.isLate(1, 0)
			start = time.Now()
			_ = share.Wait(context.WithoutCancel(ctx), work) // has no end
			h.isLate(-1, h.wait(start))
		}
		sent = weight.Sent*a.size + count.memory
	}
	return a.whole(), nil
}

// begin gives back what an earlier answer of the request holds. It waits for no other
// answer while it holds something.
func (h *holder) begin() {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.drop()
	h.reading++
}

// end keeps share until the request ends. When another answer is read at the same time,
// that one could wait for it, so then nothing is kept.
func (h *holder) end(share *room.Share, sent int64) {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.reading--
	if share == nil {
		return
	}
	if h.ended || h.reading > 0 {
		share.Close()
		return
	}
	h.drop()
	h.share, h.sent = share, sent
}

// HoldsPlace says that a call of the request of ctx has got its place at provider, and that
// leave gives it back. An answer that is here and waits for memory gives it back before
// the call ends: the provider is free for others.
func HoldsPlace(ctx context.Context, provider any, leave func()) {
	h := holderOf(ctx)
	h.mu.Lock()
	h.places = append(h.places, place{provider: provider, leave: leave})
	h.mu.Unlock()
	setProviderDone(ctx, nil) // the answer of this call is not here yet
}

// LeavesPlace says that such a call has ended, and reports whether its place was given
// back already.
func LeavesPlace(ctx context.Context, provider any) bool {
	h := holderOf(ctx)
	h.mu.Lock()
	defer h.mu.Unlock()
	last := -1
	for i, p := range h.places {
		if p.provider == provider && (last < 0 || p.left || !h.places[last].left) {
			last = i
		}
	}
	if last < 0 {
		return false
	}
	left := h.places[last].left
	h.places = slices.Delete(h.places, last, last+1)
	return left
}

// leaveProvider gives back the place of the last provider call that still has one.
func (h *holder) leaveProvider() {
	h.mu.Lock()
	defer h.mu.Unlock()
	for i := len(h.places) - 1; i >= 0; i-- {
		if p := &h.places[i]; !p.left {
			p.left = true
			p.leave()
			return
		}
	}
}

// wait keeps the wait since from, and returns how long it was.
func (h *holder) wait(from time.Time) time.Duration {
	h.mu.Lock()
	defer h.mu.Unlock()
	w := wait{from, time.Since(from)}
	h.waits = append(h.waits, w)
	return w.time
}

// WhenLate names a function to call when an answer of the request of ctx is here and begins
// to wait, and when none waits any more. late is how long they have waited until then. The
// answers of a call that runs inside the request count too. It is not called after the
// request has ended.
func WhenLate(ctx context.Context, tell func(late time.Duration, waits bool)) {
	h := holderOf(ctx)
	h.mu.Lock()
	h.whenLate = tell
	h.mu.Unlock()
}

func (h *holder) isLate(answers int, more time.Duration) {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.lateNow += answers
	h.late += more
	if h.whenLate != nil {
		h.whenLate(h.late, h.lateNow > 0)
	}
	if h.outer != nil {
		h.outer.isLate(answers, more)
	}
}

// arrival is a text while it arrives.
type arrival struct {
	holder *holder
	text   *room.Text // nil without a limit
	start  start
	pieces [][]byte
	size   int64
	waited time.Duration
}

// read reads the body of resp in pieces. One whose length is known takes its memory at
// once. Else each piece is as large as all before it, and the first SmallText bytes are
// free.
func (a *arrival) read(ctx context.Context, resp *http.Response, most int64) error {
	body, next := io.LimitReader(resp.Body, most), int64(firstPiece)
	taken := int64(SmallText)
	if length := min(resp.ContentLength, most); length >= 0 && !resp.Uncompressed {
		next = length + 1 // one more finds the end
		if length > SmallText {
			if err := a.take(ctx, length, length); err != nil {
				return err
			}
			taken = length
		}
	}
	for {
		if more := a.size + next - 1 - taken; more > 0 {
			if err := a.take(ctx, more, a.size+next-1); err != nil {
				return err
			}
			taken += more
		}
		piece, n := make([]byte, next), 0
		var err error
		for n < len(piece) && err == nil {
			var got int
			got, err = body.Read(piece[n:])
			n += got
		}
		a.pieces, a.size = append(a.pieces, piece[:n]), a.size+int64(n)
		if err == io.EOF {
			return nil
		}
		if err != nil {
			return err
		}
		next = min(max(a.size, firstPiece), mostPiece)
	}
}

// take gets the text n bytes more. It has at most size bytes then.
func (a *arrival) take(ctx context.Context, n, size int64) error {
	if a.text == nil || size <= a.start.most && a.start.grow(a.start.held()+n) {
		return nil
	}
	a.start.leave()
	start := time.Now()
	waited, err := a.text.Take(ctx, a.start.held()+n)
	a.start.close()
	if waited {
		a.waited += a.holder.wait(start)
	}
	return err
}

// whole is the text in one piece. The pieces are not used after it.
func (a *arrival) whole() []byte {
	if len(a.pieces) == 1 {
		return a.pieces[0]
	}
	return bytes.Join(a.pieces, nil)
}
