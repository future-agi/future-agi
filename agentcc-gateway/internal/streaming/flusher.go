package streaming

import (
	"io"
	"net/http"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
)

// Flusher sends a client the events of a stream. A flush can cost more than the work on
// the event. So events that arrive together leave together, before the relay waits for
// anything: for the provider, a check, a service. Then the stream gives way to others (line).
type Flusher struct {
	to    http.Flusher
	begun bool // the client has the first event
	waits bool // an event is written and not flushed
	busy  bool // the stream has worked on an event that the client does not get

	line    *line
	turn    turn
	relayed int           // bytes, in all, with those withheld
	fed     int           // of relayed, since waited began again
	waited  time.Duration // in the line, less the time out of it since then
	left    time.Time     // the line, the last time
	memory  int           // rests until the memory of the last large event is free
}

// NewFlusher flushes to, for the stream of.
func NewFlusher(to http.Flusher, of Stream) *Flusher {
	var l *line
	if disableLineForTest.Load() == 0 {
		l = streams
	}
	return &Flusher{to: to, line: l, turn: turn{of: of, next: make(chan struct{}, 1)}}
}

// Flush sends at once what is written.
func (f *Flusher) Flush() {
	f.waits = false
	f.to.Flush()
}

// Sent is called after an event of size bytes is written. The first one leaves at once, any
// other with the next Rest or Flush.
func (f *Flusher) Sent(size int) {
	f.relayed += size
	f.fed += size
	if size > answer.SmallText {
		f.memory = 2 // it is free when the next small event has been relayed
	}
	if f.waits = true; !f.begun {
		f.begun = true
		f.Flush()
	}
}

// Rest sends what is written and not flushed, and lets other work run. A relay calls it
// before each step that can wait. Safe on nil, a stream that has not started.
func (f *Flusher) Rest() {
	if f == nil || !f.waits && !f.busy {
		return
	}
	if f.busy = false; f.waits {
		f.Flush()
	}
	f.giveWay()
}

// Withheld is called after work on an event with size bytes of text that the client does not
// get, or not yet. There is nothing to flush, and the stream still gives way with the next Rest.
func (f *Flusher) Withheld(size int) {
	f.relayed += size
	f.fed += size
	f.busy = true
}

// End sends what is written and not flushed, when the relay is over. It waits for no turn: the
// client may leave during that. Safe on nil.
func (f *Flusher) End() {
	if f != nil && f.waits {
		f.Flush()
	}
}

// giveWay waits for the next turn of the stream. A held stream that waits long without
// getting on becomes overdue. The time that it waits for its provider makes up for that, or
// the stream of a slow provider would always go first.
func (f *Flusher) giveWay() {
	if f.line == nil {
		return
	}
	t, now := &f.turn, time.Now()
	f.waited = max(0, f.waited-now.Sub(f.left))
	if f.fed >= enough {
		f.waited, f.fed = 0, 0
	}
	switch {
	case f.memory > 0 || t.of.Held == nil || !t.of.Held():
		t.kind = openStream
	case f.relayed < smallHeld:
		t.kind = smallStream
	default:
		t.kind = largeStream
	}
	f.memory = max(0, f.memory-1)
	t.came, t.from = now, now.Add(-f.waited)
	f.line.wait(t)
	f.left = time.Now()
	f.waited += f.left.Sub(now)
}

// Before is r with a Rest before each read, for a relay that reads the provider itself.
func (f *Flusher) Before(r io.Reader) io.Reader { return restingReader{r, f} }

type restingReader struct {
	io.Reader
	f *Flusher
}

func (r restingReader) Read(p []byte) (int, error) {
	r.f.Rest()
	return r.Reader.Read(p)
}
