package common

import (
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
