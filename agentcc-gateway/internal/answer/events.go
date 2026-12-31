package answer

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"io"
	"net/http"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/room"
)

// What a large event of a stream needs for each byte, as measured. Five are for the gateway,
// while it is read, decoded and encoded again. Up to four more are for the connection to the
// client, unless that has a bound (holder.eventWeight): then it takes only a small part of
// a fixed size.
const (
	eventWeight      = 9
	boundEventWeight = 5
)

// nearlyLarge is how much of an event a stream reads before it waits for memory. With one
// byte more, a reader of lines doubles its buffer.
const nearlyLarge = SmallText - 1

// Events counts the events of one stream while they arrive. One of SmallText bytes or more
// takes its part of the memory for answers, as a whole answer does (Read). For smaller ones
// it only looks for their ends.
type Events struct {
	ends   func(p []byte) (ended, open int)
	pause  func() (goOn func())
	holder *holder
	weight Weight // zero until the first large event of a stream
	late   bool   // the client gets nothing before the work on the last event has ended
	open   int    // what has arrived of the next event
	small  bool   // a small event has ended, and no large one has begun since
	holds  bool   // a large event has taken memory since the last give-back of Next
	begun  time.Time
	waited time.Duration

	mu      sync.Mutex // for Close, which can come at any time
	closed  bool
	text    *room.Text // of the event that arrives; share is nil then
	start   start      // of the event that arrives, only for a text that brings one answer
	share   *room.Share
	inSmall bool // share is in the room for small answers
	reads   bool // see holder.begin
}

// NewEvents is for a stream of the media type kind that the request of ctx reads, nil
// when it has no events or there is no limit. pause is called when the stream waits for
// memory, and what it returns when it goes on.
func NewEvents(ctx context.Context, kind string, pause func() (goOn func())) *Events {
	switch kind {
	case "text/event-stream":
		return newEvents(ctx, new(lines).ends, pause)
	case "application/vnd.amazon.eventstream":
		return newEvents(ctx, new(frames).ends, pause)
	}
	return nil
}

func newEvents(ctx context.Context, ends func(p []byte) (ended, open int), pause func() (goOn func())) *Events {
	h := holderOf(ctx)
	if h.memory == nil {
		return nil
	}
	return &Events{ends: ends, pause: pause, holder: h, begun: time.Now()}
}

// NewAnswerEvents is NewEvents for the text of resp when it brings one answer: the last of
// its events, or the text itself when it has none. The client gets the answer when it is
// ready (Sent), so it needs what other answers to its request need.
func NewAnswerEvents(ctx context.Context, resp *http.Response, events bool, pause func() (goOn func())) *Events {
	open := 0
	ends := func(p []byte) (int, int) {
		open += len(p)
		return 0, open
	}
	length := lengthOf(resp)
	if events {
		ends, length = new(lines).ends, -1
	}
	e := newEvents(ctx, ends, pause)
	if e != nil {
		e.weight, e.late = e.holder.weight, true
		if length <= smallAnswer {
			e.start = e.holder.newStart(mostSmall(resp, length))
		}
	}
	return e
}

// Whole says that the text has ended, and with it the event that was still open.
func (e *Events) Whole(ctx context.Context) error {
	if e == nil || e.open <= SmallText {
		return nil
	}
	return e.take(ctx, int64(e.open), true)
}

// Next says that the reader comes for more. It has passed on the events that have ended,
// and when a small one was among them, it has passed on the large one before it too
// (Taken): the part of that one goes back. For a large event that has begun to arrive,
// Next waits for memory as long as the call of ctx lasts.
func (e *Events) Next(ctx context.Context) error {
	if e == nil {
		return nil
	}
	if e.small && e.holds {
		e.holds = false
		e.mu.Lock()
		e.giveBack()
		e.mu.Unlock()
	}
	if e.open == nearlyLarge && !e.late && !e.holds { // the part of the event before can be enough
		return e.take(ctx, 2*SmallText, false) // for the buffer that the reader gets now
	}
	if e.open > SmallText {
		return e.take(ctx, int64(e.open), false)
	}
	return nil
}

// UpTo is the part of p that the next read may fill, so that a stream waits (Next) before
// the buffer of its reader grows for a large event. One that still holds the part of the
// event before goes on in it.
func (e *Events) UpTo(p []byte) []byte {
	if e == nil || e.open >= nearlyLarge {
		return p
	}
	return p[:min(len(p), nearlyLarge-e.open)]
}

// Arrived counts p, which has just arrived. A large event that ends in it gets the memory
// for the work on it before anything decodes it.
func (e *Events) Arrived(ctx context.Context, p []byte) error {
	if e == nil || len(p) == 0 {
		return nil
	}
	var ended int
	ended, e.open = e.ends(p)
	e.small = e.small || ended > 0
	if ended > SmallText {
		return e.take(ctx, int64(ended), true)
	}
	return nil
}

// take makes the stream hold what an event needs of which size bytes are here. It never
// waits while the stream holds a part for its work.
func (e *Events) take(ctx context.Context, size int64, whole bool) error {
	e.small, e.holds = false, true
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.closed {
		return nil
	}
	h := e.holder
	if !e.reads {
		h.begin()
		e.reads = true
	}
	if e.weight.Work == 0 {
		e.weight = h.eventWeight()
	}
	work := min(e.weight.Work*size, h.memory.most)
	if e.share != nil {
		fits := !e.inSmall || size <= e.start.most && work <= smallAnswerWork
		if e.share.Held() >= work || fits && e.share.Grow(work) {
			return nil
		}
		e.giveBack()
	}
	here := false // the event has its place as a small one
	if size <= e.start.most {
		here = e.start.held() >= size || e.start.grow(2*size) // the buffers of the readers double too
		if here && !whole {
			return nil
		}
		if here {
			if e.share = e.start.work(work); e.share != nil {
				e.inSmall = true
				return nil
			}
		}
	}
	if e.text == nil {
		e.text = h.memory.texts.Text(h.caller, usualText)
	}
	held := e.text.Held()
	if held >= size && !whole {
		return nil
	}
	defer e.pause()()
	start, waited, err := time.Now(), false, error(nil)
	if held < size && !here {
		e.start.leave()
		waited, err = e.text.Take(ctx, 2*size-held)
		e.start.close()
	}
	if err == nil && whole {
		e.text.Arrived(size)
		e.share = h.memory.work.Share(h.caller)
		if !e.share.Grow(work) {
			waited, err = true, e.share.Wait(ctx, work)
		}
		if !e.late {
			e.share.Keep(work) // the client can be slow from now on
		}
		e.text.Close()
		e.text = nil
		e.start.close()
	}
	if waited {
		e.waited += h.wait(start)
	}
	return e.Failed(err)
}

// Failed is err, which ended the stream. It is marked (HasWaited) when it can come from
// the waits for memory.
func (e *Events) Failed(err error) error {
	if e == nil || err == nil || err == io.EOF || e.waited == 0 || e.waited < time.Since(e.begun)/waitThatCounts {
		return err
	}
	return waitedError{err}
}

// giveBack gives back what the stream holds; e.mu is held.
func (e *Events) giveBack() {
	if e.text != nil {
		e.text.Close()
	}
	if e.share != nil {
		e.share.Close()
	}
	e.start.close()
	e.text, e.share, e.inSmall = nil, nil, false
}

// Close ends the stream. The client can still read the last events, so what they hold
// stays until the request ends.
func (e *Events) Close() {
	if e == nil {
		return
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	e.closed = true
	if !e.reads {
		return
	}
	e.reads = false
	share := e.share
	e.share = nil
	e.giveBack()
	var held int64
	if share != nil {
		held = share.Held() / e.weight.Work * e.weight.Sent
	}
	e.holder.end(share, held)
}

// longestLook is the longest time between two looks of Taken.
const longestLook = 50 * time.Millisecond

// Taken is for an event of size bytes that has just gone into events. After a large one, and
// after the small one that follows it, it waits until events is empty or ctx ends. So at
// most one large event waits there, and the small one tells that it has left.
func Taken[T any](ctx context.Context, events chan<- T, size int) {
	h, ok := ctx.Value(holderKey{}).(*holder)
	if !ok || size <= SmallText && !h.passes.Load() {
		return
	}
	h.passes.Store(true)
	h.mu.Lock()
	last := h.passed[events]
	if h.passed == nil {
		h.passed = make(map[any]bool)
	}
	h.passed[events] = size > SmallText
	h.mu.Unlock()
	for look := time.Millisecond; (last || size > SmallText) && len(events) > 0; look = min(2*look, longestLook) {
		select {
		case <-time.After(look):
		case <-ctx.Done():
			return
		}
	}
}

// EventInTurn runs work, which computes on an event of size bytes, in a turn of the
// request of ctx when the event is large. Unlike an answer (InTurn), it does not count for
// what comes after it.
func EventInTurn(ctx context.Context, size int, work func()) {
	if t, _ := ctx.Value(turnsKey{}).(*turns); t != nil && size > SmallText {
		defer t.take(size)()
	}
	work()
}

// UnmarshalEvent is json.Unmarshal of the data of an event, in its turn.
func UnmarshalEvent(ctx context.Context, data string, v any) (err error) {
	EventInTurn(ctx, len(data), func() { err = json.Unmarshal([]byte(data), v) })
	return err
}

// lines finds the ends of server-sent events: a line without text ends one.
type lines struct {
	open int
	line int // of open, what belongs to the last line, without a carriage return
}

// ends is the size of the largest event that ends in p, 0 when none does, and what has
// arrived of the next one.
func (l *lines) ends(p []byte) (ended, open int) {
	for len(p) > 0 {
		end := bytes.IndexByte(p, '\n')
		text := p
		if end >= 0 {
			text = p[:end]
		}
		l.line += len(text)
		if n := len(text); n > 0 && text[n-1] == '\r' {
			l.line--
		}
		if end < 0 {
			l.open += len(p)
			break
		}
		l.open += end + 1
		if l.line == 0 {
			ended = max(ended, l.open)
			l.open = 0
		}
		l.line, p = 0, p[end+1:]
	}
	return ended, l.open
}

// frames finds the ends of the messages of an AWS event stream, which begin with their
// size in four bytes.
type frames struct {
	size [4]byte
	open int
}

func (f *frames) ends(p []byte) (ended, open int) {
	for len(p) > 0 {
		if f.open < len(f.size) {
			n := copy(f.size[f.open:], p)
			f.open, p = f.open+n, p[n:]
			continue
		}
		size := max(int(binary.BigEndian.Uint32(f.size[:])), len(f.size)+1)
		n := min(size-f.open, len(p))
		if f.open, p = f.open+n, p[n:]; f.open == size {
			ended, f.open = max(ended, size), 0
		}
	}
	return ended, f.open
}
