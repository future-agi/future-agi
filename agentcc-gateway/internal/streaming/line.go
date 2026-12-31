package streaming

import (
	"math"
	"runtime"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/metrics"
)

// Stream is what the line knows of a stream (line).
type Stream struct {
	Since time.Time       // its request began then
	Org   string          // the organization that it belongs to
	Done  <-chan struct{} // closed when nobody needs more of it: it only has to end
	Held  func() bool     // whether its client gets nothing for now; nil when it never waits
}

// line is where the streams of the gateway wait for their turn to relay. A provider can be
// faster than its client, and then its stream always has work. So a stream gives way when
// it has relayed what was there, and the usher lets one go on, and then all other work that
// is ready. That is how a small piece of work never waits for more than one stream, however
// many there are. A stream that is alone goes on at once.
//
// The order is that of rank. But while both held and open streams wait, neither gets more
// than inARow turns in a row.
type line struct {
	start sync.Once
	wake  chan struct{}

	mu     sync.Mutex
	busy   bool             // the usher lets other work go on, or a stream waits
	all    []place          // in no order
	held   int              // of all, those that are held
	row    int              // turns in a row of held streams, or of open ones
	ofHeld bool             // which
	looked int64            // when the usher last looked for streams that have ended
	orgs   map[string]int32 // where in last an organization is, that has large streams; empty when nobody waits
	last   []int64          // the last turn of its large streams

	turns [len(turnNames)]atomic.Int64
}

const (
	inARow    = 3                // turns of held streams, or of open ones, while the other wait
	overdue   = 20 * time.Second // that a held stream waits in all before it is overdue
	enough    = 16 << 10         // bytes relayed, after which that time begins again
	smallHeld = 64 << 10         // bytes of a held stream that is still small
	lookEvery = 10 * time.Millisecond
)

// kind is what a stream is in the line.
type kind int8

const (
	openStream kind = iota // its client waits for each event, or other streams for its memory
	smallStream
	largeStream
)

// turn is what a stream waits for in the line.
type turn struct {
	of   Stream
	kind kind
	came time.Time
	from time.Time // came, less the time that it has waited before
	next chan struct{}
}

// place is a turn as the usher reads it, for each stream that waits and at every turn. So
// it is small, and its times are nanoseconds since began.
type place struct {
	kind  kind
	ended bool
	from  int64
	key   int64 // of its place among the streams of its kind
	org   int32 // in line.orgs, of a large stream
	turn  *turn
}

// The ranks of the line, the first first, and why it was the turn of a stream in the metrics.
const (
	endedRank   = iota // it only has to end; the longest first, as when overdue
	overdueRank        // it is held, and has waited too long
	openRank           // in the order in which they came
	smallRank          // held; as they came
	largeRank          // held; the organization with the oldest turn first, and of it the oldest request, so its memory is soon free
)

var turnNames = [...]string{"ended", "overdue", "open", "held"} // by rank; the last is for both small and large

var (
	streams            = newLine()
	began              = time.Now()
	disableLineForTest atomic.Int32
)

// DisableLineForTest bypasses the process-wide streaming usher goroutine for
// testing/synctest bubbles, where an outside-bubble usher cannot touch bubbled
// channels. Call the returned function to restore the previous setting.
func DisableLineForTest() func() {
	disableLineForTest.Add(1)
	var once sync.Once
	return func() { once.Do(func() { disableLineForTest.Add(-1) }) }
}

func newLine() *line {
	return &line{wake: make(chan struct{}, 1), looked: math.MinInt64 / 2, orgs: map[string]int32{}}
}

func placeOf(t *turn) place {
	p := place{kind: t.kind, from: int64(t.from.Sub(began)), key: int64(t.came.Sub(began)), turn: t}
	if t.kind == largeStream {
		p.key = int64(t.of.Since.Sub(began))
	}
	p.look()
	return p
}

func (p *place) look() {
	select {
	case <-p.turn.of.Done:
		p.ended = true
	default:
	}
}

// rank is where the stream is in the line: the lower rank goes first, then the lower key.
// Between large streams, the last turn of their organization comes before the key.
func (p *place) rank(now int64) (rank int, key int64) {
	switch {
	case p.ended:
		return endedRank, p.from
	case p.kind == openStream:
		return openRank, p.key
	case now-p.from > int64(overdue):
		return overdueRank, p.from
	case p.kind == smallStream:
		return smallRank, p.key
	}
	return largeRank, p.key
}

// wait returns when it is the turn of t.
func (l *line) wait(t *turn) {
	l.start.Do(func() { go l.usher() })
	p := placeOf(t)
	l.mu.Lock()
	if !l.busy {
		l.busy = true
		l.mu.Unlock()
		rank, _ := p.rank(int64(t.came.Sub(began)))
		l.count(rank)
		l.wake <- struct{}{}
		return
	}
	l.join(p)
	l.mu.Unlock()
	<-t.next
}

func (l *line) join(p place) {
	if p.kind != openStream {
		l.held++
	}
	if p.kind == largeStream {
		org, known := l.orgs[p.turn.of.Org]
		if !known {
			org = int32(len(l.last))
			l.orgs[p.turn.of.Org] = org
			l.last = append(l.last, math.MinInt64)
		}
		p.org = org
	}
	l.all = append(l.all, p)
}

func (l *line) usher() {
	for range l.wake {
		for {
			runtime.Gosched() // behind all that is ready
			t := l.take(time.Now())
			if t == nil {
				break
			}
			t.next <- struct{}{}
		}
	}
}

// take is the turn of the stream that goes on, nil when none waits.
func (l *line) take(at time.Time) *turn {
	now := int64(at.Sub(began))
	l.mu.Lock()
	defer l.mu.Unlock()
	if len(l.all) == 0 {
		l.busy = false
		clear(l.orgs)
		l.last = l.last[:0]
		return nil
	}
	if now-l.looked >= int64(lookEvery) {
		l.looked = now
		for i := range l.all {
			l.all[i].look()
		}
	}
	others := l.row >= inARow && 0 < l.held && l.held < len(l.all)
	first, rank, last, key := -1, largeRank+1, int64(0), int64(0)
	for i := range l.all {
		p := &l.all[i]
		if others && (p.kind != openStream) == l.ofHeld {
			continue
		}
		r, k := p.rank(now)
		if r > rank {
			continue
		}
		at := int64(0)
		if r == largeRank {
			at = l.last[p.org]
		}
		if r < rank || at < last || at == last && k < key {
			first, rank, last, key = i, r, at, k
		}
	}
	p, end := l.all[first], len(l.all)-1
	l.all[first], l.all[end] = l.all[end], place{}
	l.all = l.all[:end]
	held := p.kind != openStream
	if held {
		l.held--
	}
	if held != l.ofHeld {
		l.row, l.ofHeld = 0, held
	}
	l.row++
	if p.kind == largeStream {
		l.last[p.org] = now
	}
	l.count(rank)
	return p.turn
}

func (l *line) count(rank int) { l.turns[min(rank, len(turnNames)-1)].Add(1) }

// Metrics is the metrics.Collector of the line of the streams.
func Metrics() []metrics.Family { return streams.metrics() }

func (l *line) metrics() []metrics.Family {
	l.mu.Lock()
	waiting := len(l.all)
	l.mu.Unlock()
	turns := metrics.Family{Name: "agentcc_stream_turns_total", Type: "counter", Help: "Times that a stream went on, by why it was its turn (open, held, overdue, ended)"}
	for rank, name := range turnNames {
		turns.Samples = append(turns.Samples, metrics.Sample{Labels: map[string]string{"kind": name}, Value: float64(l.turns[rank].Load())})
	}
	return []metrics.Family{
		{Name: "agentcc_streams_waiting", Type: "gauge", Help: "Streams that wait for their turn to relay", Samples: []metrics.Sample{{Value: float64(waiting)}}},
		turns,
	}
}
