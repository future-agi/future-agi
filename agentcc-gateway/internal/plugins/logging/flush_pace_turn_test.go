package logging

import (
	"context"
	"testing"
	"time"
)

func TestEncodeTurn_RestsAfterEachSlice(t *testing.T) {
	var rests []time.Duration
	behind := false
	p := &encodePacer{
		behind: func() bool { return behind },
		rest:   func(d time.Duration) { rests = append(rests, d) },
	}
	turn := p.begin()
	turn.since = time.Now().Add(time.Hour) // no work yet
	turn.step()
	if len(rests) != 0 {
		t.Fatalf("rested %v before a slice of work", rests)
	}
	turn.since = time.Now().Add(-2 * encodeSlice)
	turn.step()
	if len(rests) != 1 || rests[0] < 2*encodeRest*encodeSlice || rests[0] > maxEncodeRest {
		t.Fatalf("rests %v after %v of work, want one of at least %v", rests, 2*encodeSlice, 2*encodeRest*encodeSlice)
	}
	turn.since = time.Now().Add(-time.Minute)
	turn.step()
	if len(rests) != 2 || rests[1] != maxEncodeRest {
		t.Fatalf("rests %v, want a second one of %v", rests, maxEncodeRest)
	}

	// The next batch waits for its turn, and gets it once the flush is behind.
	begun := make(chan *encodeTurn)
	go func() { begun <- p.begin() }()
	select {
	case <-begun:
		t.Fatal("two batches had a turn at the same time")
	case <-time.After(20 * time.Millisecond):
	}
	behind = true
	turn.since = time.Now().Add(-time.Minute)
	turn.step()
	select {
	case other := <-begun:
		turn.step()
		other.step()
		turn.end()
		other.end()
	case <-time.After(30 * time.Second):
		t.Fatal("a flush that is behind still encodes one batch at a time")
	}
	if len(rests) != 2 {
		t.Errorf("rested while behind: %v", rests[2:])
	}

	var none *encodePacer
	turn = none.begin()
	turn.step()
	turn.end()
}

func TestLogFlusher_EncodingBehind(t *testing.T) {
	for name, tc := range map[string]struct {
		set  func(*LogFlusher)
		want bool
	}{
		"few records waiting": {func(f *LogFlusher) { enqueueN(f, 49) }, false},
		"buffer half full":    {func(f *LogFlusher) { enqueueN(f, 50) }, true},
		"events half full":    {func(f *LogFlusher) { enqueueShutdownEvents(f, 50) }, true},
		"records spilled":     {func(f *LogFlusher) { f.spill = []TraceRecord{{RequestID: "s"}} }, true},
		"closing":             {func(f *LogFlusher) { f.closed = true }, true},
		"half the interval":   {func(f *LogFlusher) { f.interval = 0 }, true},
	} {
		t.Run(name, func(t *testing.T) {
			f := NewLogFlusher("http://webhook.invalid", "", time.Hour, 100)
			tc.set(f)
			if got := f.newEncodePacer().behind(); got != tc.want {
				t.Errorf("behind = %v, want %v", got, tc.want)
			}
		})
	}
}

// A flush that falls behind while it encodes stops resting, and every record
// arrives once, those that came in the meantime with the next flush.
func TestLogFlusher_FlushThatFallsBehindStopsResting(t *testing.T) {
	sink := newBodyLimitedSink(t)
	const flushed, late = 40, 20
	f := NewLogFlusher(sink.URL, "", time.Hour, 2*late)
	for i := range flushed {
		f.Enqueue(largeChatRecord(i))
	}
	pace := f.newEncodePacer()
	rests := 0
	pace.rest = func(time.Duration) {
		rests++
		if rests == 3 {
			for i := range late {
				f.Enqueue(largeChatRecord(flushed + i))
			}
		}
	}
	f.flushPaced(pace)
	if rests != 3 {
		t.Errorf("%d rests, want none after the third, when the flush fell behind", rests)
	}
	f.flush()
	if n := f.Dropped(); n != 0 {
		t.Errorf("%d records dropped", n)
	}
	sink.requireEachOnce(t, flushed+late)
}

// After a failed flush the next ones do not rest, until one is delivered.
func TestLogFlusher_FlushAfterAFailureDoesNotRest(t *testing.T) {
	sink := newBodyLimitedSink(t)
	f := NewLogFlusher(sink.URL, "", time.Hour, 1000)
	restsOfAFlush := func() int {
		rests := 0
		pace := f.newEncodePacer()
		pace.rest = func(time.Duration) { rests++ }
		f.flushPaced(pace)
		return rests
	}
	down := func(v bool) {
		sink.mu.Lock()
		defer sink.mu.Unlock()
		sink.down = v
	}
	for i := range 20 {
		f.Enqueue(largeChatRecord(i))
	}

	down(true)
	if n := restsOfAFlush(); n == 0 {
		t.Fatal("the first flush never rested")
	}
	if n := restsOfAFlush(); n != 0 {
		t.Errorf("the flush after a failure rested %d times, want 0", n)
	}
	down(false)
	if n := restsOfAFlush(); n != 0 {
		t.Errorf("the second flush after a failure rested %d times, want 0", n)
	}
	sink.requireEachOnce(t, 20)
	for i := range 20 {
		f.Enqueue(largeChatRecord(20 + i))
	}
	if n := restsOfAFlush(); n == 0 {
		t.Error("a flush after a delivered one never rested")
	}
	if n := f.Dropped(); n != 0 {
		t.Errorf("%d records dropped", n)
	}
	sink.requireEachOnce(t, 40)
}

// Close ends the rest of a running flush, and every record arrives once.
func TestLogFlusherClose_EndsTheRestOfARunningFlush(t *testing.T) {
	sink := newBodyLimitedSink(t)
	f := NewLogFlusher(sink.URL, "", time.Hour, 1000)
	for i := range 30 {
		f.Enqueue(largeChatRecord(i))
	}
	resting := make(chan struct{}, 1)
	pace := f.newEncodePacer()
	pace.rest = func(time.Duration) {
		select {
		case resting <- struct{}{}:
		default:
		}
		f.restEncoding(time.Hour)
	}
	flushed := make(chan struct{})
	go func() { defer close(flushed); f.flushPaced(pace) }()
	select {
	case <-resting:
	case <-time.After(30 * time.Second):
		t.Fatal("the flush never rested")
	}
	f.Enqueue(largeChatRecord(30))
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	f.Close(ctx)
	<-flushed
	sink.requireEachOnce(t, 31)
}

func (s *bodyLimitedSink) requireEachOnce(t *testing.T, count int) {
	t.Helper()
	s.requireWholeTexts(t, count)
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.received != count {
		t.Errorf("%d log entries arrived for %d records", s.received, count)
	}
}
