package logging

import (
	"sync"
	"time"
)

// A flush encodes thousands of records at once. While that keeps a CPU busy,
// the Go scheduler looks for network events only about every 10 ms, and one
// request waits for many of them, so on a small gateway a flush made the
// requests around it slow. A flush therefore rests after each encodeSlice of
// work, encodeRest times as long as it worked. It must sleep: after
// runtime.Gosched it is runnable at once, and the CPU never gets idle enough
// to look at the network.
const (
	encodeSlice = 500 * time.Microsecond
	encodeRest  = 3
)

// encodePacer spreads the encoding of one flush over time. Its lock lets one
// batch encode at a time, or the batches would fill each other's rests; the
// sends stay concurrent. A nil pacer never rests.
type encodePacer struct {
	mu    sync.Mutex
	since time.Time // when the current stretch of work began
	rest  func(time.Duration)
}

func (f *LogFlusher) newEncodePacer() *encodePacer {
	return &encodePacer{rest: f.restEncoding}
}

// begin starts a stretch of work, and end ends it.
func (p *encodePacer) begin() {
	if p != nil {
		p.mu.Lock()
		p.since = time.Now()
	}
}

func (p *encodePacer) end() {
	if p != nil {
		p.mu.Unlock()
	}
}

// step is called between two records, and rests when it is time to.
func (p *encodePacer) step() {
	if p == nil {
		return
	}
	if worked := time.Since(p.since); worked >= encodeSlice {
		p.rest(encodeRest * worked)
		p.since = time.Now()
	}
}

// restEncoding waits for d. It returns at once when Close has begun, and when
// the records or events that arrived since the flush began fill half of
// maxBuffer: a flush that is behind must catch up before any are refused.
func (f *LogFlusher) restEncoding(d time.Duration) {
	f.mu.Lock()
	waiting := max(len(f.buffer), len(f.events))
	hurry := f.closed || len(f.spill) > 0 || 2*waiting >= f.maxBuffer
	f.mu.Unlock()
	if hurry {
		return
	}
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-t.C:
	case <-f.stop:
	}
}
