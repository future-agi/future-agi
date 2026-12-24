package logging

import (
	"sync"
	"time"
)

// A flush encodes thousands of records at once. While that keeps the CPUs
// busy, the Go scheduler looks for network events only about every 10 ms, and
// one request waits for many of them. In a container with a CPU limit it also
// uses the limit up, and the whole gateway stands still until the next 100 ms
// period. So a flush made the requests around it slow. A flush therefore rests
// after each encodeSlice of work, encodeRest times as long as it worked. It
// must sleep: after runtime.Gosched it is runnable at once, and the CPU never
// gets idle enough to look at the network.
//
// The work is measured by the clock, so it includes the time such a container
// stands still. maxEncodeRest keeps one rest from growing with that. It is long
// enough for waiting requests to go on.
const (
	encodeSlice   = 500 * time.Microsecond
	encodeRest    = 3
	maxEncodeRest = 20 * time.Millisecond
)

// encodePacer spreads the encoding of one flush over time. While it paces, one
// batch encodes at a time, or the batches would fill each other's rests. Once
// the flush is behind, it neither rests nor takes turns.
type encodePacer struct {
	mu     sync.Mutex // held by the batch whose turn it is
	behind func() bool
	rest   func(time.Duration)
}

// newEncodePacer paces a flush that starts now, for at most half the flush
// interval: a flush that rested on into the next one would keep the records
// of both in memory.
func (f *LogFlusher) newEncodePacer() *encodePacer {
	until := time.Now().Add(f.interval / 2)
	return &encodePacer{
		behind: func() bool { return !time.Now().Before(until) || f.encodingBehind() },
		rest:   f.restEncoding,
	}
}

// encodeTurn is one batch's turn to encode. Without a pacer, or once the flush
// is behind, it does nothing.
type encodeTurn struct {
	pacer *encodePacer // nil when not paced (any more)
	since time.Time    // when the current stretch of work began
}

// begin waits for the turn. The caller ends it.
func (p *encodePacer) begin() *encodeTurn {
	if p == nil {
		return &encodeTurn{}
	}
	p.mu.Lock()
	t := &encodeTurn{pacer: p, since: time.Now()}
	if p.behind() {
		t.end()
	}
	return t
}

// step is called between two records, and rests when it is time to.
func (t *encodeTurn) step() {
	if t.pacer == nil {
		return
	}
	worked := time.Since(t.since)
	if worked < encodeSlice {
		return
	}
	if t.pacer.behind() {
		t.end()
		return
	}
	t.pacer.rest(min(encodeRest*worked, maxEncodeRest))
	t.since = time.Now()
}

func (t *encodeTurn) end() {
	if t.pacer != nil {
		t.pacer.mu.Unlock()
		t.pacer = nil
	}
}

// encodingBehind reports whether a flush must encode without rests: Close has
// begun, or the records or events that arrived since the flush began fill half
// of maxBuffer.
func (f *LogFlusher) encodingBehind() bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	waiting := max(len(f.buffer), len(f.events))
	return f.closed || len(f.spill) > 0 || 2*waiting >= f.maxBuffer
}

// restEncoding waits for d, or until Close begins.
func (f *LogFlusher) restEncoding(d time.Duration) {
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-t.C:
	case <-f.stop:
	}
}
