package server

import (
	"bytes"
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"math/rand/v2"
	"net/http"
	"net/http/httptest"
	"runtime"
	"runtime/debug"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// chatEvents is a stream of at least n bytes, whose text does not repeat.
func chatEvents(seed uint64, n int) []byte {
	r := rand.New(rand.NewPCG(seed, 0))
	var out bytes.Buffer
	for out.Len() < n {
		word := make([]byte, 2+r.IntN(7))
		for i := range word {
			word[i] = byte('a' + r.IntN(26))
		}
		fmt.Fprintf(&out, `data: {"id":"c1","object":"chat.completion.chunk","created":1760000000,"model":"gpt-4o","choices":[{"index":0,"delta":{"content":" %s"}}]}`+"\n\n", word)
	}
	return out.Bytes()
}

// base64Event is one event with n bytes of a picture or of sound.
func base64Event(n int) []byte {
	raw, r := make([]byte, n), rand.New(rand.NewPCG(1, 2))
	for i := range raw {
		raw[i] = byte(r.Uint32())
	}
	return fmt.Appendf(nil, `data: {"b64_json":%q}`+"\n\n", base64.StdEncoding.EncodeToString(raw))
}

// The bytes come out as they went in, whatever the size of the writes and of the whole.
// Streams that are held at the same time do not mix, whether their blocks are packed or not.
func TestAHeldBufferGivesBackWhatItTook(t *testing.T) {
	events := chatEvents(1, 3*heldBlockSize)
	inputs := map[string][]byte{
		"nothing":                        nil,
		"one byte":                       events[:1],
		"a block less one byte":          events[:heldBlockSize-1],
		"a block":                        events[:heldBlockSize],
		"a block and one byte":           events[:heldBlockSize+1],
		"three blocks":                   events[:3*heldBlockSize],
		"a large event":                  base64Event(3 << 20),
		"a large event between the rest": bytes.Join([][]byte{events[:1000], base64Event(1 << 20), events}, nil),
	}
	var wg sync.WaitGroup
	all := &heldMemory{packOver: 1 << 20} // some blocks are packed, others not
	for name, in := range inputs {
		for _, step := range []int{7, 1000, heldBlockSize, heldBlockSize + 1, len(in) + 1} {
			wg.Go(func() {
				b := heldBuffer{all: all}
				for rest := in; len(rest) > 0; {
					n := min(step, len(rest))
					if k, err := b.Write(rest[:n]); k != n || err != nil {
						t.Errorf("%s: Write took %d of %d bytes: %v", name, k, n, err)
					}
					rest = rest[n:]
				}
				var out bytes.Buffer
				if err := b.writeTo(&out); err != nil {
					t.Errorf("%s: %v", name, err)
				}
				if b.Len() != len(in) || !bytes.Equal(out.Bytes(), in) {
					t.Errorf("%s in writes of %d bytes: %d bytes came out and Len is %d, want the %d that went in", name, step, out.Len(), b.Len(), len(in))
				}
			})
		}
	}
	wg.Wait()
	if n := all.taken.Load(); n != 0 {
		t.Errorf("%d bytes are still counted", n)
	}
}

// heapOf is what the heap holds after fill, over what it held before. It collects twice,
// as a sync.Pool keeps what it has over one collection.
func heapOf(fill func() any) int64 {
	var before, after runtime.MemStats
	runtime.GC()
	runtime.GC()
	runtime.ReadMemStats(&before)
	kept := fill()
	runtime.GC()
	runtime.GC()
	runtime.ReadMemStats(&after)
	runtime.KeepAlive(kept)
	return int64(after.HeapAlloc) - int64(before.HeapAlloc)
}

// holdOne is a stream that is held for client, with the blocks of others in all.
func holdOne(t *testing.T, all *heldMemory, client http.ResponseWriter) *heldStream {
	rc := models.AcquireRequestContext()
	t.Cleanup(rc.Release)
	return newHeldStream(rc, client, all)
}

// What held streams take is little more than their size, and a small part of it once
// they take much together. A short stream takes no more than it needs.
func TestAHeldStreamTakesLittleMemory(t *testing.T) {
	const streams, size, short = 16, 1 << 20, 2000
	events := chatEvents(1, size)
	hold := func(n int, all *heldMemory, in []byte) int64 {
		return heapOf(func() any {
			held := make([]*heldStream, n)
			for i := range held {
				held[i] = holdOne(t, all, httptest.NewRecorder())
				for ev := range bytes.SplitAfterSeq(in, []byte("\n\n")) {
					_, _ = held[i].Write(ev)
				}
			}
			return held
		})
	}
	for packOver, most := range map[int64]int64{0: size * 5 / 4, 1: size / 4} {
		if got := hold(streams, &heldMemory{packOver: packOver}, events); got > streams*most {
			t.Errorf("packed over %d bytes: %d streams of %d KiB take %d KiB, want %d at most", packOver, streams, size>>10, got>>10, streams*most>>10)
		}
	}
	if got := hold(short, new(heldMemory), events[:500]); got > short*8<<10 {
		t.Errorf("%d streams of 500 bytes take %d KiB, want 8 KiB each at most", short, got>>10)
	}
}

// Blocks are packed only while those of all streams take more than the share, and the
// blocks of one stream keep their order.
func TestBlocksArePackedOnlyWhenHeldStreamsTakeMuch(t *testing.T) {
	all := &heldMemory{packOver: 2 * heldBlockSize}
	in := chatEvents(1, 6*heldBlockSize)
	kinds := func(s *heldStream) (out string) {
		for _, block := range s.buf.blocks {
			out += map[bool]string{true: "packed ", false: "plain "}[block.packed]
		}
		return out
	}
	client := httptest.NewRecorder()
	first, second, third := holdOne(t, all, client), holdOne(t, all, httptest.NewRecorder()), holdOne(t, all, httptest.NewRecorder())
	_, _ = first.Write(in[:5*heldBlockSize+10])
	_, _ = second.Write(in[:heldBlockSize])
	if got := kinds(first) + "| " + kinds(second); got != "plain plain plain packed packed | packed " {
		t.Errorf("the blocks are %s", got)
	}
	first.release()
	if !bytes.Equal(client.Body.Bytes(), in[:5*heldBlockSize+10]) {
		t.Error("plain and packed blocks do not come out as they went in")
	}
	if _, _ = third.Write(in[:heldBlockSize]); kinds(third) != "plain " {
		t.Errorf("after a stream has gone out the next block is %s", kinds(third))
	}
	never := holdOne(t, new(heldMemory), httptest.NewRecorder())
	if _, _ = never.Write(in); strings.Contains(kinds(never), "packed") {
		t.Error("a block is packed without a share")
	}
}

// However a held stream ends, nothing of it stays counted.
func TestAnEndedStreamIsNoLongerCounted(t *testing.T) {
	in := chatEvents(1, 5*heldBlockSize)
	ends := map[string]func(*heldStream){
		"release":        func(s *heldStream) { s.release() },
		"release twice":  func(s *heldStream) { s.release(); s.release() },
		"discard":        func(s *heldStream) { s.discard(); s.discard() },
		"over the limit": func(s *heldStream) { _, _ = s.Write(make([]byte, maxHeldStreamBytes)) },
		"a tail over it": func(s *heldStream) { holdTail(s, maxHeldStreamBytes) },
		"a failed write": func(s *heldStream) {
			s.w = &slowClient{ResponseRecorder: httptest.NewRecorder(), held: s, failAt: 2}
			s.release()
		},
		"nothing": nil, // the request ends all the same
		"a panic": func(*heldStream) { panic("in the handler") },
	}
	all := &heldMemory{packOver: 2 * heldBlockSize}
	run := func(end func(*heldStream), ended func()) {
		rc := models.AcquireRequestContext()
		defer func() {
			if p := recover(); p != nil && p != "in the handler" {
				panic(p)
			}
		}()
		defer rc.Release()
		s := newHeldStream(rc, httptest.NewRecorder(), all)
		_, _ = s.Write(in)
		if end != nil {
			end(s)
			ended()
		}
	}
	for name, end := range ends {
		run(end, func() {
			if n := all.taken.Load(); n != 0 {
				t.Errorf("%s: %d bytes are still counted before the request ends", name, n)
			}
		})
		if n := all.taken.Load(); n != 0 {
			t.Fatalf("%s: %d bytes are still counted", name, n)
		}
	}
	var wg sync.WaitGroup
	for range 200 / len(ends) {
		for _, end := range ends {
			wg.Go(func() { run(end, func() {}) })
		}
	}
	wg.Wait()
	if n := all.taken.Load(); n != 0 {
		t.Errorf("after 200 streams at the same time %d bytes are still counted", n)
	}
}

// slowClient looks at what is still held whenever something is written to it, and
// fails at the write of the given number.
type slowClient struct {
	*httptest.ResponseRecorder
	held   *heldStream
	left   []int // blocks that are still held, at each write
	failAt int
}

func (c *slowClient) Write(p []byte) (int, error) {
	n := 0
	for _, block := range c.held.buf.blocks {
		if block.data != nil {
			n++
		}
	}
	c.left = append(c.left, n)
	if len(c.left) == c.failAt {
		return 0, errors.New("the client is gone")
	}
	return c.ResponseRecorder.Write(p)
}

// A block is let go before the client gets it. After a write that failed nothing more
// is written, one line is logged and nothing is held.
func TestAReleasedStreamHoldsLessAndLess(t *testing.T) {
	for failAt, want := range map[int]string{0: "[3 2 1 0 0]", 2: "[3 2]"} {
		logged := captureEveryLogLine(t)
		c := &slowClient{ResponseRecorder: httptest.NewRecorder(), failAt: failAt}
		c.held = holdOne(t, &heldMemory{packOver: heldBlockSize}, c)
		in := chatEvents(1, 4*heldBlockSize+10)
		_, _ = c.held.Write(in)
		c.held.release()
		if got := fmt.Sprint(c.left); got != want {
			t.Errorf("blocks still held at each write: %s, want %s", got, want)
		}
		if failAt == 0 && !bytes.Equal(c.Body.Bytes(), in) {
			t.Error("the client did not get what was held")
		}
		if n := strings.Count(logged(), "error writing a held stream"); n != min(failAt, 1) {
			t.Errorf("%d lines about the failed write, want %d", n, min(failAt, 1))
		}
		if c.held.buf.Len() != 0 || c.held.buf.blocks != nil || c.held.buf.last != nil {
			t.Error("a released stream still holds something")
		}
	}
}

// The limit counts what the provider sent, not what it takes. A stream over it, one whose
// tail takes it over and one that is dropped let go of everything.
func TestTheLimitOfAHeldStreamCountsItsBytes(t *testing.T) {
	full := chatEvents(1, maxHeldStreamBytes)[:maxHeldStreamBytes]
	client := httptest.NewRecorder()
	held := holdOne(t, &heldMemory{packOver: 1 << 20}, client)
	_, _ = held.Write(full)
	holdTail(held, 0)
	if held.over {
		t.Fatal("a stream of the limit is over it")
	}
	held.release()
	if !bytes.Equal(client.Body.Bytes(), full) {
		t.Errorf("the client got %d bytes, want the %d that were held", client.Body.Len(), len(full))
	}
	for name, end := range map[string]func(*heldStream){
		"one byte more": func(s *heldStream) { _, _ = s.Write([]byte("x")) },
		"a tail":        func(s *heldStream) { holdTail(s, 1) },
		"dropped":       func(s *heldStream) { s.discard() },
	} {
		client := httptest.NewRecorder()
		held := holdOne(t, &heldMemory{packOver: 1 << 20}, client)
		_, _ = held.Write(full)
		end(held)
		if held.over != (name != "dropped") || held.buf.Len() != 0 || held.buf.blocks != nil || held.buf.last != nil {
			t.Errorf("%s: over %v, and %d bytes are still held", name, held.over, held.buf.Len())
		}
		if held.release(); client.Body.Len() != 0 {
			t.Errorf("%s: the client got %d bytes", name, client.Body.Len())
		}
	}
}

// On every route that holds a stream, a long answer with one large event goes out as it
// would without the check, and nothing of it goes out when the check blocks its end.
func TestStreamHold_ALongAnswerIsReadAsAShortOne(t *testing.T) {
	long := []string{string(base64Event(2 * heldBlockSize))}
	for i := range 400 {
		long = append(long, fmt.Sprintf("Line %d of the answer. ", i))
	}
	for _, rt := range heldRoutes {
		t.Run(rt.name, func(t *testing.T) {
			run := func(action string, end []string) (*postBlockGateway, string) {
				g := newPostBlockGateway(t, postBlockSetup{
					orgCheck: true, action: action, checkTimeout: 30 * time.Second,
					upstream: serveStreamedAnswer(append(long[:len(long):len(long)], end...)),
				})
				g.clientLimit = time.Minute
				g.srv.handlers.held.packOver = heldBlockSize
				code, body := g.do(t, rt.path, rt.body)
				if n := g.srv.handlers.held.taken.Load(); n != 0 {
					t.Errorf("%d bytes are still counted after the stream", n)
				}
				if code != http.StatusOK {
					t.Fatalf("status %d, want 200; body %.500s", code, body)
				}
				return g, body
			}
			_, held := run("block", heldCleanDeltas)
			_, streamed := run("warn", heldCleanDeltas)
			if a, b := heldIDs.ReplaceAllString(held, "ID"), heldIDs.ReplaceAllString(streamed, "ID"); a != b || len(a) < 3*heldBlockSize {
				t.Errorf("the held stream has %d bytes and differs from the one that is not held, of %d", len(a), len(b))
			}
			g, body := run("block", heldLeakDeltas)
			if len(body) > 64<<10 {
				t.Fatalf("the client got %d bytes of a blocked answer", len(body))
			}
			assertNoAnswerReachedTheClient(t, body)
			assertEndsWithTheGuardrailErrorOnly(t, rt, body, "content_blocked", leakageCheck)
			assertBlockLogged(t, g.entry(t), leakageCheck)
		})
	}
}

// On every route a held stream is counted while it is held, and no longer when its
// client leaves.
func TestStreamHold_AClientThatLeavesIsNoLongerCounted(t *testing.T) {
	for _, rt := range heldRoutes {
		t.Run(rt.name, func(t *testing.T) {
			g := newPostBlockGateway(t, postBlockSetup{orgCheck: true, upstream: func(w http.ResponseWriter, r *http.Request) {
				writeStreamedAnswer(w, r.URL.Path, "gpt-4o", []string{string(base64Event(2 * heldBlockSize)), "end"}, func() { <-r.Context().Done() })
			}})
			ctx, leave := context.WithCancel(t.Context())
			defer leave()
			req := httptest.NewRequestWithContext(ctx, http.MethodPost, rt.path, strings.NewReader(rt.body))
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set("Authorization", "Bearer "+postBlockKey)
			req.Header.Set("anthropic-version", "2023-06-01")
			held := &g.srv.handlers.held
			counted := make(chan bool, 1)
			go func() {
				for held.taken.Load() == 0 && ctx.Err() == nil {
					time.Sleep(time.Millisecond)
				}
				counted <- held.taken.Load() > 0
				leave()
			}()
			defer time.AfterFunc(time.Minute, leave).Stop()
			g.srv.httpServer.Handler.ServeHTTP(httptest.NewRecorder(), req)
			leave()
			if !<-counted {
				t.Error("the held stream was never counted")
			}
			if n := held.taken.Load(); n != 0 {
				t.Errorf("%d bytes are still counted after the client left", n)
			}
		})
	}
}

// The server gives the handlers the share that the memory limit leaves.
func TestTheServerSetsTheShareOfHeldStreams(t *testing.T) {
	defer debug.SetMemoryLimit(debug.SetMemoryLimit(640 << 20))
	g := newPostBlockGateway(t, postBlockSetup{})
	if got := g.srv.handlers.held.packOver; got != 100<<20 {
		t.Errorf("blocks are packed over %d bytes, want 100 MiB", got)
	}
}
