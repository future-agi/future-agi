package answer

import (
	"bytes"
	"context"
	"encoding/binary"
	"errors"
	"io"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"
)

const sse = "text/event-stream"

// sseEvent is an event of size bytes.
func sseEvent(size int) string { return "data: " + strings.Repeat("x", size-8) + "\n\n" }

// frameOf is a message of an AWS event stream of size bytes.
func frameOf(size int) string {
	return string(binary.BigEndian.AppendUint32(nil, uint32(size))) + strings.Repeat("\n", size-4)
}

// noPause is for a stream whose call has no limit that rests.
func noPause() func() { return func() {} }

// events is a stream of the request of ctx, and a function that reads it as an adapter
// does: it comes for more, and piece bytes arrive.
func events(ctx context.Context, kind string) (*Events, func(text string, piece int) error) {
	e := NewEvents(ctx, kind, noPause)
	return e, func(text string, piece int) error {
		for len(text) > 0 {
			n := min(piece, len(text))
			if err := e.Next(ctx); err != nil {
				return err
			}
			if err := e.Arrived(ctx, []byte(text[:n])); err != nil {
				return err
			}
			text = text[n:]
		}
		return nil
	}
}

func TestTheEndsOfEventsAreFound(t *testing.T) {
	for name, tc := range map[string]struct {
		ends  func() func([]byte) (int, int)
		text  string
		sizes []int
		open  int
	}{
		"lines":            {func() func([]byte) (int, int) { return new(lines).ends }, "event: a\ndata: b\n\n: c\n\ndata", []int{18, 5}, 4},
		"carriage returns": {func() func([]byte) (int, int) { return new(lines).ends }, "event: a\r\ndata: b\r\n\r\ndata: c\r\n", []int{21}, 9},
		"frames":           {func() func([]byte) (int, int) { return new(frames).ends }, frameOf(16) + frameOf(300) + frameOf(17)[:9], []int{16, 300}, 9},
	} {
		for piece := 1; piece <= len(tc.text); piece++ {
			ends, open, left := tc.ends(), 0, tc.sizes
			for text := []byte(tc.text); len(text) > 0; {
				n, ended := min(piece, len(text)), 0
				if ended, open = ends(text[:n]); ended > 0 {
					want := 0
					for want < ended && len(left) > 0 { // some can end in one piece
						want, left = max(want, left[0]), left[1:]
					}
					if ended != want {
						t.Fatalf("%s in pieces of %d: an event of %d bytes, want %d", name, piece, ended, want)
					}
				}
				text = text[n:]
			}
			if open != tc.open || len(left) > 0 && piece == 1 {
				t.Errorf("%s in pieces of %d: %d bytes are open, want %d; not ended: %v", name, piece, open, tc.open, left)
			}
		}
	}
}

// A stream of small events waits for nothing and allocates nothing.
func TestSmallEventsTakeNothing(t *testing.T) {
	m := NewMemory(1)
	full := m.texts.Text("others", 4*usualText)
	_, _ = full.Take(t.Context(), 4*usualText)
	ctx, done := WithMemory(t.Context(), m, "a", chatWeight)
	defer done()
	h := holderOf(ctx)
	h.mu.Lock() // a small event that takes it hangs here
	defer h.mu.Unlock()
	e, out := NewEvents(ctx, sse, noPause), make(chan int, 1)
	out <- 1
	text := []byte(sseEvent(SmallText))
	if n := testing.AllocsPerRun(100, func() {
		if err := errors.Join(e.Next(ctx), e.Arrived(ctx, text)); err != nil {
			t.Fatal(err)
		}
		Taken(ctx, out, len(text))
	}); n > 0 {
		t.Errorf("a small event allocates %v times", n)
	}
}

// Streams whose events all grow at the same time, in a room that holds the largest one
// once, end one after the other.
func TestStreamsThatGrowTogetherAllEnd(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m := NewMemory(1)
		var all sync.WaitGroup
		for i := range 12 {
			all.Go(func() {
				ctx, done := WithMemory(t.Context(), m, string(rune('a'+i%3)), chatWeight)
				defer done()
				e, read := events(ctx, sse)
				defer e.Close()
				for _, size := range []int{200_000, mib, 100, 2 * mib, 5 * mib, 9 * mib, 300, 9 * mib} {
					if err := read(sseEvent(size), 100_000); err != nil {
						t.Error(err)
					}
					time.Sleep(time.Second) // the client reads it
				}
			})
		}
		all.Wait()
		allFree(t, m)
	})
}

// An event gives back its part when the client has it: after the small one that follows.
func TestALargeEventKeepsItsPartUntilTheClientHasIt(t *testing.T) {
	for name, kind := range map[string]string{"lines": sse, "frames": "application/vnd.amazon.eventstream"} {
		t.Run(name, func(t *testing.T) {
			event := sseEvent
			if name == "frames" {
				event = frameOf
			}
			m := NewMemory(1)
			ctx, done := WithMemory(t.Context(), m, "a", chatWeight)
			e, read := events(ctx, kind)
			check := func(when string, text, work bool) {
				t.Helper()
				if (e.text != nil) != text || (e.share != nil) != work {
					t.Errorf("%s: holds a text %t and work %t, want %t and %t", when, e.text != nil, e.share != nil, text, work)
				}
			}
			next := func(text string) {
				t.Helper()
				if err := read(text, 10_000); err != nil {
					t.Fatal(err)
				}
			}
			large := event(300_000)
			next(event(100) + large[:100_000])
			arrives := e.text
			next(large[100_000:200_000])
			check("the first large event arrives", true, false)
			if held := e.text.Held(); e.text != arrives || held < 200_000 || held > 400_000 {
				t.Errorf("200,000 bytes hold %d", held)
			}
			next(large[200_000:])
			check("it is here", false, true)
			if held := e.share.Held(); held != eventWeight*300_000 {
				t.Errorf("300,000 bytes hold %d", held)
			}
			next(large)
			check("another one of its size", false, true)
			next(event(100))
			_ = e.Next(ctx)
			check("a small one was passed on", false, false)
			next(event(100) + large)
			e.Close()
			next(large)
			next(large[:200_000]) // Close can come from elsewhere, before the last read
			next(large[200_000:210_000])
			check("after Close", false, false)
			done()
			allFree(t, m)
		})
	}
}

// An event that arrives waits for memory only when the ones before it have been passed on.
func TestALargeEventHoldsUpNoneBeforeIt(t *testing.T) {
	m := NewMemory(1)
	full := m.texts.Text("others", 4*usualText)
	_, _ = full.Take(t.Context(), 4*usualText)
	ctx, done := WithMemory(t.Context(), m, "a", chatWeight)
	defer done()
	call, leave := context.WithTimeout(ctx, 20*time.Millisecond)
	defer leave()
	e := NewEvents(call, sse, noPause)
	defer e.Close()
	if err := e.Arrived(call, []byte(sseEvent(100)+sseEvent(2 * SmallText)[:SmallText+100])); err != nil || call.Err() != nil {
		t.Errorf("the events before it waited: %v", err)
	}
	if err := e.Next(call); !errors.Is(err, context.DeadlineExceeded) {
		t.Errorf("it did not wait: %v", err)
	}
}

// When its call ends, a stream that waits ends at once and gives back what it holds.
func TestAWaitOfAStreamEndsWithItsCall(t *testing.T) {
	broken := errors.New("the client left")
	for name, fill := range map[string]func(m *Memory) (free func()){
		"for its text": func(m *Memory) func() {
			full := m.texts.Text("others", 4*usualText)
			_, _ = full.Take(context.Background(), 4*usualText)
			return full.Close
		},
		"for its work": func(m *Memory) func() {
			full := m.work.Share("others")
			full.Grow(m.most)
			return full.Close
		},
		"for the client": nil,
	} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				m, free := NewMemory(1), func() {}
				if fill != nil {
					free = fill(m)
				}
				ctx, done := WithMemory(t.Context(), m, "a", chatWeight)
				call, leave := context.WithCancelCause(ctx)
				time.AfterFunc(time.Hour, func() { leave(broken) })
				e, read := events(call, sse)
				start := time.Now()
				err := read(sseEvent(3*mib), mib)
				if fill == nil {
					out := make(chan int, 1)
					out <- 1
					Taken(call, out, 3*mib)
				} else if !errors.Is(err, context.Canceled) || !HasWaited(err) {
					t.Errorf("the wait ended with %v", err)
				}
				if took := time.Since(start); took != time.Hour {
					t.Errorf("it ended after %v, the call after an hour", took)
				}
				if fill != nil && Elapsed(ctx, start) != 0 {
					t.Errorf("the provider needed %v", Elapsed(ctx, start))
				}
				e.Close()
				done()
				free()
				allFree(t, m)
			})
		})
	}
}

// Taken lets one large event at most wait in the channel, and small ones as many as fit.
func TestOneLargeEventWaitsForTheClient(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ctx, done := WithMemory(t.Context(), NewMemory(1), "a", chatWeight)
		defer done()
		out, passed := make(chan int, 64), atomic.Int32{}
		go func() {
			for _, size := range []int{1, 2, 3, mib, 4, 5, mib, mib} {
				out <- size
				Taken(ctx, out, size)
				passed.Add(1)
			}
			close(out)
		}()
		for _, want := range []int32{3, 3, 3, 3, 4, 6, 6, 7} { // before each one that the client takes
			time.Sleep(time.Second)
			synctest.Wait()
			if got := passed.Load(); got != want {
				t.Errorf("%d events passed on, want %d", got, want)
			}
			<-out
		}
	})
}

// A stream without a limit, or of another kind, counts nothing.
func TestAStreamWithoutEventsCountsNothing(t *testing.T) {
	ctx, done := WithMemory(t.Context(), NewMemory(1), "a", chatWeight)
	defer done()
	for _, e := range []*Events{NewEvents(t.Context(), sse, noPause), NewEvents(ctx, "application/json", noPause)} {
		_ = e.Next(ctx)
		if err := e.Arrived(ctx, bytes.Repeat([]byte("x"), 3*mib)); e != nil || err != nil || e.Failed(io.EOF) != io.EOF {
			t.Errorf("%v, %v", e, err)
		}
		e.Close()
	}
}

// A stream reads up to one byte below a large event and waits there. An event that ends at
// that size takes a part only until the next one has ended, and a smaller one takes none.
func TestAStreamWaitsAtTheEdgeOfALargeEvent(t *testing.T) {
	for size, takes := range map[int]bool{1000: false, nearlyLarge - 1: false, nearlyLarge: false, SmallText: true, SmallText + 1: true, mib: true} {
		m := NewMemory(1)
		ctx, done := WithMemory(t.Context(), m, "a", chatWeight)
		e, p := NewEvents(ctx, sse, noPause), make([]byte, 128<<10)
		took := false
		read := func(text string) {
			for len(text) > 0 {
				if err := e.Next(ctx); err != nil {
					t.Fatal(err)
				}
				if now := e.text != nil || e.share != nil; now != took {
					if took = now; e.open != nearlyLarge && now {
						t.Errorf("%d bytes: a part after %d", size, e.open)
					}
					if now && e.text.Held() != 4*SmallText {
						t.Errorf("%d bytes: a part of %d first, want %d", size, e.text.Held(), 4*SmallText)
					}
				}
				n := copy(e.UpTo(p), text)
				if n == 0 || !took && e.open+n > nearlyLarge {
					t.Fatalf("%d bytes: reads %d after %d", size, n, e.open)
				}
				if err := e.Arrived(ctx, []byte(text[:n])); err != nil {
					t.Fatal(err)
				}
				text = text[n:]
			}
		}
		read(sseEvent(size))
		if took != takes {
			t.Errorf("%d bytes: took a part %v, want %v", size, took, takes)
		}
		read(sseEvent(100))
		read(sseEvent(100))
		if took {
			t.Errorf("%d bytes: still holds its part after two small events", size)
		}
		e.Close()
		done()
		allFree(t, m)
	}
}

// A large event that follows another large one without a small one between keeps the part of
// that one as long as it is enough. It does not wait, and it takes no more.
func TestALargeEventStartsInThePartOfTheOneBefore(t *testing.T) {
	m := NewMemory(1)
	ctx, done := WithMemory(t.Context(), m, "a", chatWeight)
	defer done()
	e, p := NewEvents(ctx, sse, noPause), make([]byte, 128<<10)
	defer e.Close()
	read := func(text string) (most int64) {
		for len(text) > 0 {
			if err := e.Next(ctx); err != nil {
				t.Fatal(err)
			}
			if e.share != nil {
				most = max(most, e.share.Held())
			}
			n := copy(e.UpTo(p), text)
			if err := e.Arrived(ctx, []byte(text[:n])); err != nil {
				t.Fatal(err)
			}
			text = text[n:]
		}
		return most
	}
	const size = 70_000
	read(sseEvent(size))
	part := e.share.Held()
	if most := read(sseEvent(size)); part != e.weight.Work*size || most != part || e.share.Held() != part {
		t.Errorf("the second event holds %d at most, then %d; the first one %d", most, e.share.Held(), part)
	}
}
