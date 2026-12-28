package streaming

import (
	"errors"
	"io"
	"runtime"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
)

type flushLog []string

func (l *flushLog) Flush() { *l = append(*l, "flush") }

// readLog gives one part a read.
type readLog struct {
	log   *flushLog
	parts []string
}

func (r *readLog) Read(p []byte) (int, error) {
	if *r.log = append(*r.log, "read"); len(r.parts) == 0 {
		return 0, io.EOF
	}
	n := copy(p, r.parts[0])
	r.parts = r.parts[1:]
	return n, nil
}

// The first event leaves at once, the others before the next read.
func TestFlusherFlushesBeforeItWaits(t *testing.T) {
	log := &flushLog{}
	out := NewFlusher(log)
	events := NewEventReader(out.Before(&readLog{log, []string{"data: 1\n\ndata: 2\n\nda", "ta: 3\n\n", "data: 4\n\ndata: 5\n\n"}}))
	for {
		ev, err := events.Next()
		if errors.Is(err, io.EOF) {
			break
		}
		*log = append(*log, string(ev.Data()))
		out.Sent()
	}
	if got, want := strings.Join(*log, " "), "read 1 flush 2 flush read 3 flush read 4 5 flush read"; got != want {
		t.Errorf("got  %s\nwant %s", got, want)
	}
	out.Rest() // nothing waits any more
	if n := len(*log); (*log)[n-1] != "read" {
		t.Errorf("a flush without an event: %v", slices.Clip(*log))
	}
	(*Flusher)(nil).Rest()
}

// fullReader always has the next events.
type fullReader struct {
	events string
	reads  *atomic.Int64
	stop   *atomic.Bool
}

func (r fullReader) Read(p []byte) (int, error) {
	if r.stop.Load() {
		return 0, io.EOF
	}
	r.reads.Add(1)
	return copy(p, r.events), nil
}

type noFlush struct{}

func (noFlush) Flush() {}

// Work that needs the processor several times, each time for a moment, gets it between the
// events of streams that never wait.
func TestStreamsThatNeverWaitLetOtherWorkRun(t *testing.T) {
	defer runtime.GOMAXPROCS(runtime.GOMAXPROCS(1))
	const streams, turns = 8, 20
	var reads atomic.Int64
	var stop atomic.Bool
	var wg sync.WaitGroup
	for range streams {
		wg.Go(func() {
			out := NewFlusher(noFlush{})
			events := NewEventReader(out.Before(fullReader{strings.Repeat("data: {}\n\n", 20), &reads, &stop}))
			for {
				if _, err := events.Next(); err != nil {
					return
				}
				out.Sent()
			}
		})
	}
	for reads.Load() < streams {
		runtime.Gosched()
	}
	before := reads.Load()
	for range turns {
		runtime.Gosched()
	}
	took := reads.Load() - before
	stop.Store(true)
	wg.Wait()
	t.Logf("%d reads of %d streams in %d turns", took, streams, turns)
	if took > 20*streams*turns {
		t.Errorf("the streams read %d times while other work got %d turns", took, turns)
	}
}
