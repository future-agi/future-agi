package streaming

import (
	"io"
	"net/http"
	"runtime"
)

// Flusher sends a client the events of a stream. A flush can cost more than the work on
// the event. So events that arrive together leave together, before the relay waits for
// anything: for the provider, a check, a service.
type Flusher struct {
	to    http.Flusher
	begun bool // the client has the first event
	waits bool // an event is written and not flushed
}

// NewFlusher flushes to.
func NewFlusher(to http.Flusher) *Flusher { return &Flusher{to: to} }

// Flush sends at once what is written.
func (f *Flusher) Flush() {
	f.waits = false
	f.to.Flush()
}

// Sent is called after an event is written. The first one leaves at once, any other with
// the next Rest or Flush.
func (f *Flusher) Sent() {
	if f.waits = true; !f.begun {
		f.begun = true
		f.Flush()
	}
}

// Rest sends what is written and not flushed, and lets other work run. A relay calls it
// before each step that can wait. Safe on nil, a stream that has not started.
func (f *Flusher) Rest() {
	if f != nil && f.waits {
		f.Flush()
		// A provider that is faster than its client never makes the stream wait. So the stream
		// gives way by itself.
		runtime.Gosched()
	}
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
