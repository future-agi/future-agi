package answer

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"io"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/room"
)

// eventWeight is what a large event of a stream needs for each byte, as measured: five in
// the gateway, while it is read, decoded and encoded again, and two in the connection to
// a client that reads slowly.
const eventWeight = 7

// Events counts the events of one stream while they arrive. One of more than SmallText
// bytes takes its part of the memory for answers, as a whole answer does (Read). For
// smaller ones it only looks for their ends.
type Events struct {
	ends   func(p []byte) (ended, open int)
	holder *holder
	small  bool // a small event has ended, and no large one has begun since
	holds  bool // a large event has taken memory since the last give-back of Next
	begun  time.Time
	waited time.Duration

	mu    sync.Mutex // for Close, which can come at any time
	text  *room.Text // of the event that arrives; share is nil then
	share *room.Share
	reads bool // see holder.begin
}

// NewEvents is for a stream of the media type kind that the request of ctx reads, nil
// when it has no events or there is no limit.
func NewEvents(ctx context.Context, kind string) *Events {
	h := holderOf(ctx)
	if h.memory == nil {
		return nil
	}
	switch kind {
	case "text/event-stream":
		return &Events{ends: new(lines).ends, holder: h, begun: time.Now()}
	case "application/vnd.amazon.eventstream":
		return &Events{ends: new(frames).ends, holder: h, begun: time.Now()}
	}
	return nil
}

// Next says that the reader comes for more. It has passed on the events that have ended,
// and when a small one was among them, the client has the large one before it (Taken). The
// part of that one stays while more large ones follow.
func (e *Events) Next() {
	if e == nil || !e.small || !e.holds {
		return
	}
	e.holds = false
	e.mu.Lock()
	defer e.mu.Unlock()
	e.giveBack()
}

// Arrived counts p, which has just arrived. For a large event it waits for memory, as long
// as the call of ctx lasts, and never while it holds a part for its work.
func (e *Events) Arrived(ctx context.Context, p []byte) error {
	if e == nil {
		return nil
	}
	ended, open := e.ends(p)
	e.small = e.small || ended > 0
	if size := max(ended, open); size > SmallText {
		e.small, e.holds = false, true
		return e.take(ctx, int64(size), size == ended)
	}
	return nil
}

// take makes the stream hold what an event needs of which size bytes are here.
func (e *Events) take(ctx context.Context, size int64, whole bool) error {
	e.mu.Lock()
	defer e.mu.Unlock()
	h := e.holder
	if !e.reads {
		h.begin()
		e.reads = true
	}
	work := min(eventWeight*size, h.memory.most)
	if e.share != nil {
		if e.share.Held() >= work || e.share.Grow(work) {
			return nil
		}
		e.giveBack()
	}
	if e.text == nil {
		e.text = h.memory.texts.Text(h.caller, usualText)
	}
	start, waited, err := time.Now(), false, error(nil)
	if held := e.text.Held(); held < size {
		waited, err = e.text.Take(ctx, 2*size-held) // the buffers of the readers double too
	}
	if err == nil && whole {
		e.text.Arrived(size)
		e.share = h.memory.work.Share(h.caller)
		if !e.share.Grow(work) {
			waited, err = true, e.share.Wait(ctx, work)
		}
		e.share.Keep(work) // the client can be slow from now on
		e.text.Close()
		e.text = nil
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
	e.text, e.share = nil, nil
}

// Close ends the stream. The client can still read the last events, so what they hold
// stays until the request ends.
func (e *Events) Close() {
	if e == nil {
		return
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	if !e.reads {
		return
	}
	e.reads = false
	share := e.share
	e.share = nil
	e.giveBack()
	var held int64
	if share != nil {
		held = share.Held()
	}
	e.holder.end(share, held)
}

// longestLook is the longest time between two looks of Taken.
const longestLook = 50 * time.Millisecond

// Taken is for an event of size bytes that has just gone into events. After a large one, and
// after the small one that follows it, it waits until events is empty or ctx ends. So one
// large event at most waits there for the client, and the small one tells that the client
// has it.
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
