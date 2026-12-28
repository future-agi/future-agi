package common

import (
	"bufio"
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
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
