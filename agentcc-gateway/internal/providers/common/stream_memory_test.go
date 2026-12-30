package common

import (
	"bufio"
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
)

// Close ends a read that waits for memory, for a client with a time limit and for one
// without. The context of the call goes on.
func TestCloseEndsAWaitForMemory(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, "data: "+strings.Repeat("x", 2*answer.SmallText))
		w.(http.Flusher).Flush()
		<-r.Context().Done()
	}))
	defer upstream.Close()
	defer upstream.CloseClientConnections()
	for _, limit := range []time.Duration{0, time.Minute} {
		memory := answer.NewMemory(1)
		others, end := answer.WithMemory(t.Context(), memory, "others", answer.Weight{Work: 5, Sent: 2})
		body, more := io.Pipe()
		go func() {
			_, _ = answer.Read(others, &http.Response{Body: body, ContentLength: 41 << 20}, 41<<20)
		}()
		_, _ = more.Write([]byte("x")) // the text of the others has all the memory now

		ctx, done := answer.WithMemory(t.Context(), memory, "own", answer.Weight{Work: 5, Sent: 2})
		req, _ := http.NewRequestWithContext(ctx, http.MethodGet, upstream.URL, nil)
		resp, err := DoStream(&http.Client{Timeout: limit}, req)
		if err != nil {
			t.Fatal(err)
		}
		read := make(chan error, 1)
		go func() { _, err := io.Copy(io.Discard, resp.Body); read <- err }()
		time.Sleep(50 * time.Millisecond)
		start := time.Now()
		_ = resp.Body.Close()
		select {
		case err = <-read:
		case <-time.After(5 * time.Second):
			t.Fatalf("limit %v: the read still waits", limit)
		}
		if took := time.Since(start); err == nil || took > time.Second {
			t.Errorf("limit %v: the read ended after %v with %v", limit, took, err)
		}
		done()
		_ = more.Close()
		end()
	}
}

// A call that ends while a large event waits for memory has no memory for the work on it.
// So nobody gets the event to decode, also when it came together with a small one.
func TestAnEventThatGotNoMemoryIsNotPassedOn(t *testing.T) {
	large := "data: " + strings.Repeat("x", 2<<20)
	for name, before := range map[string]string{"alone": "", "after a small event": "data: small\n\n"} {
		t.Run(name, func(t *testing.T) {
			memory := answer.NewMemory(1)
			others, end := answer.WithMemory(t.Context(), memory, "others", answer.Weight{Work: 1000, Sent: 1000})
			defer end()
			if _, err := answer.Read(others, &http.Response{Body: io.NopCloser(strings.NewReader(large)), ContentLength: int64(len(large))}, 4<<20); err != nil {
				t.Fatal(err)
			}
			own, done := answer.WithMemory(t.Context(), memory, "own", answer.Weight{Work: 5, Sent: 2})
			defer done()
			ctx, leave := context.WithCancel(own)
			defer leave()
			body := &streamBody{ReadCloser: io.NopCloser(io.MultiReader(strings.NewReader(before+large+"\n\n"), neverEnds{ctx})), ctx: ctx, cancel: leave, events: eventsOf(ctx, "text/event-stream")}
			defer body.Close()
			time.AfterFunc(200*time.Millisecond, leave)
			lines := bufio.NewScanner(body)
			lines.Buffer(make([]byte, 4<<20), 4<<20) // the whole event can come in one read
			for lines.Scan() {
				if lines.Text() == large {
					t.Error("the event was passed on")
				}
			}
			if err := lines.Err(); !answer.HasWaited(err) || !errors.Is(err, context.Canceled) {
				t.Errorf("the stream ended with %v", err)
			}
		})
	}
}

// neverEnds is a provider that sends nothing more until ctx ends.
type neverEnds struct{ ctx context.Context }

func (n neverEnds) Read([]byte) (int, error) { <-n.ctx.Done(); return 0, n.ctx.Err() }

// A stream waits for the memory of a large event before its reader has a buffer for it.
func TestAStreamWaitsBeforeItsBufferGrows(t *testing.T) {
	memory := answer.NewMemory(1)
	others, end := answer.WithMemory(t.Context(), memory, "others", answer.Weight{Work: 5, Sent: 2})
	body, more := io.Pipe()
	go func() {
		_, _ = answer.Read(others, &http.Response{Body: body, ContentLength: 41 << 20}, 41<<20)
	}()
	_, _ = more.Write([]byte("x")) // the text of the others has all the memory now

	ctx, done := answer.WithMemory(t.Context(), memory, "own", answer.Weight{Work: 5, Sent: 2})
	defer done()
	large := "data: " + strings.Repeat("x", 1<<20)
	from := &counted{Reader: strings.NewReader(strings.Repeat("data: small\n\n", 9) + large + "\n\ndata: end\n\n")}
	stream := &streamBody{ReadCloser: io.NopCloser(from), ctx: ctx, cancel: func() {}, events: eventsOf(ctx, "text/event-stream")}
	defer stream.Close()
	asks := &asked{Reader: stream}
	lines := bufio.NewScanner(asks)
	lines.Buffer(make([]byte, 0, StreamBuffer), 4<<20)
	got := make(chan string, 64)
	go func() {
		defer close(got)
		for lines.Scan() {
			if lines.Text() != "" {
				got <- lines.Text()
			}
		}
	}()
	for range 9 {
		<-got
	}
	for end := time.Now().Add(10 * time.Second); asks.last.Load() != 1 && time.Now().Before(end); {
		time.Sleep(time.Millisecond)
	}
	time.Sleep(100 * time.Millisecond) // it stays there
	if n := asks.last.Load(); n != 1 {
		t.Errorf("the reader has room for %d bytes more while it waits, want 1", n)
	}
	if n := from.read.Load(); n > answer.SmallText+9*13 {
		t.Errorf("%d bytes were read before the wait", n)
	}
	_ = more.Close()
	end()
	if text := <-got; text != large {
		t.Errorf("the large event has %d bytes, want %d", len(text), len(large))
	}
	if text := <-got; text != "data: end" {
		t.Errorf("then %q, want the end", text)
	}
	if text, more := <-got; more {
		t.Errorf("then %q", text)
	}
	if err := lines.Err(); err != nil {
		t.Error(err)
	}
	if n := from.most.Load(); n <= answer.SmallText {
		t.Errorf("no read was larger than %d bytes after the wait", n)
	}
}

// asked tells how much the last read asked for.
type asked struct {
	io.Reader
	last atomic.Int64
}

func (a *asked) Read(p []byte) (int, error) {
	a.last.Store(int64(len(p)))
	return a.Reader.Read(p)
}

// counted tells how much was read, and the most that one read asked for.
type counted struct {
	io.Reader
	read, most atomic.Int64
}

func (c *counted) Read(p []byte) (int, error) {
	c.most.Store(max(c.most.Load(), int64(len(p))))
	n, err := c.Reader.Read(p)
	c.read.Add(int64(n))
	return n, err
}
