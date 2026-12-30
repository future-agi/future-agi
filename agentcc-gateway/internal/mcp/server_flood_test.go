package mcp

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strconv"
	"sync/atomic"
	"testing"
	"time"
)

// A server whose first event never ends must not grow the gateway's memory for
// as long as the connection test runs: the test ends at probeMaxReply. With
// gzip, which the gateway accepts, a few hundred KB on the wire are enough.
func TestProbeEndsAnEventOverTheReplyLimit(t *testing.T) {
	const most = 8 * probeMaxReply // where the server itself stops
	line := append(append([]byte("data: "), bytes.Repeat([]byte("x"), 64<<10)...), '\n')
	for _, tc := range []struct {
		name string
		gzip bool
		lead string // what the server sends before the endless event
	}{
		{name: "first event"},
		{name: "first event, gzip", gzip: true},
		{name: "event after the endpoint", lead: "event: endpoint\ndata: /messages\n\n"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var sent atomic.Int64
			ended := make(chan struct{})
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodGet {
					w.WriteHeader(http.StatusAccepted)
					return
				}
				defer close(ended)
				w.Header().Set("Content-Type", "text/event-stream")
				var out io.Writer = w
				if tc.gzip {
					w.Header().Set("Content-Encoding", "gzip")
					out = gzip.NewWriter(w)
				}
				_, _ = io.WriteString(out, tc.lead)
				for sent.Load() < most {
					n, err := out.Write(line)
					sent.Add(int64(n))
					if err != nil {
						return
					}
				}
				<-r.Context().Done()
			}))
			defer srv.Close()

			s := probeServer(t, "127.0.0.0/8")
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			res := s.Probe(ctx, ProbeRequest{OrgID: "o", URL: srv.URL, Transport: "sse"})
			if ctx.Err() != nil {
				t.Fatalf("the connection test was still reading after %d MB; want it to stop past %d MB", sent.Load()>>20, probeMaxReply>>20)
			}
			if res.OK || res.Error == nil || *res.Error != ProbeErrNotMCP {
				t.Errorf("result = %+v, want the error %s", res, ProbeErrNotMCP)
			}
			select {
			case <-ended:
			case <-time.After(5 * time.Second):
				t.Error("the connection to the server is still open after the test ended")
			}
		})
	}
}

// heldTransport holds every message sent until release is closed or its
// context ends.
type heldTransport struct {
	release chan struct{}
	arrived chan *Message
	ended   chan struct{}
}

func (h *heldTransport) Send(ctx context.Context, msg *Message) (*Message, error) {
	h.arrived <- msg
	defer func() { h.ended <- struct{}{} }()
	select {
	case <-h.release:
		return nil, nil
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}
func (h *heldTransport) Close() error  { return nil }
func (h *heldTransport) Healthy() bool { return true }

func wantSignals[T any](t *testing.T, what string, ch <-chan T, n int) {
	t.Helper()
	for i := range n {
		select {
		case <-ch:
		case <-time.After(5 * time.Second):
			t.Fatalf("%s: got %d, want %d", what, i, n)
		}
	}
}

// A server that floods the gateway with requests and never takes the answers
// holds at most maxServerAnswers goroutines. Its requests are answered again
// once it takes them, and Close ends those still waiting.
func TestServerRequestsHoldABoundedNumberOfAnswers(t *testing.T) {
	const flood = 500
	c := NewClient(ClientConfig{ServerID: "flood"})
	defer c.Close()
	h := &heldTransport{release: make(chan struct{}), arrived: make(chan *Message, 2*flood), ended: make(chan struct{}, 2*flood)}
	c.tmu.Lock()
	c.transport = h
	c.tmu.Unlock()
	ping := func(n int) {
		for i := range n {
			method := MethodPing
			if i%2 == 1 {
				method = "sampling/createMessage" // refused, in an answer all the same
			}
			c.handleMessage(&Message{JSONRPC: "2.0", ID: json.RawMessage(strconv.Itoa(i + 1)), Method: method})
		}
	}

	ping(flood)
	wantSignals(t, "answers being sent", h.arrived, maxServerAnswers)
	select {
	case <-h.arrived:
		t.Fatalf("more than %d answers wait on one server at once", maxServerAnswers)
	case <-time.After(200 * time.Millisecond):
	}

	close(h.release)
	wantSignals(t, "answers taken", h.ended, maxServerAnswers)
	for deadline := time.Now().Add(5 * time.Second); c.answers.Load() != 0; {
		if time.Now().After(deadline) {
			t.Fatalf("%d answers still count as waiting after the server took them all", c.answers.Load())
		}
		time.Sleep(time.Millisecond)
	}
	h.release = make(chan struct{})
	ping(1)
	wantSignals(t, "answers after the flood", h.arrived, 1)

	c.Close()
	wantSignals(t, "answers ended by Close", h.ended, 1)
}
