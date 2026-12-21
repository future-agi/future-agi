package server

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	loggingplugin "github.com/futureagi/agentcc-gateway/internal/plugins/logging"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

type cancelLogEntry struct {
	StatusCode int  `json:"status_code"`
	IsError    bool `json:"is_error"`
}

// firstWriteRecorder signals once the handler has written stream bytes to
// the client, so a test can cancel after the first token.
type firstWriteRecorder struct {
	*httptest.ResponseRecorder
	mu      sync.Mutex
	once    sync.Once
	written chan struct{}
}

func (r *firstWriteRecorder) Write(b []byte) (int, error) {
	r.mu.Lock()
	n, err := r.ResponseRecorder.Write(b)
	r.mu.Unlock()
	if bytes.Contains(b, []byte("data:")) {
		r.once.Do(func() { close(r.written) })
	}
	return n, err
}

func (r *firstWriteRecorder) Flush() {
	r.mu.Lock()
	r.ResponseRecorder.Flush()
	r.mu.Unlock()
}

// runStreamCancel starts a streaming chat completion against an upstream
// that optionally sends one chunk and then hangs, cancels the client once
// that point is reached, and returns what the request log recorded.
func runStreamCancel(t *testing.T, sendFirstChunk bool) []cancelLogEntry {
	t.Helper()
	upstreamStarted := make(chan struct{})
	var startOnce sync.Once
	testDone := make(chan struct{})
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/chat/completions" {
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"data":[]}`))
			return
		}
		if sendFirstChunk {
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"gpt-5.4-mini","choices":[{"index":0,"delta":{"role":"assistant","content":"hi"}}]}` + "\n\n"))
			w.(http.Flusher).Flush()
		}
		startOnce.Do(func() { close(upstreamStarted) })
		select {
		case <-r.Context().Done():
		case <-testDone:
		}
	}))
	defer upstream.Close()
	defer close(testDone)

	var logMu sync.Mutex
	var logged []cancelLogEntry
	webhook := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Logs []cancelLogEntry `json:"logs"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		logMu.Lock()
		logged = append(logged, body.Logs...)
		logMu.Unlock()
		w.WriteHeader(http.StatusOK)
	}))
	defer webhook.Close()

	cfg := config.DefaultConfig()
	cfg.Providers["openai"] = config.ProviderConfig{
		APIFormat: "openai",
		APIKey:    "sk-test",
		BaseURL:   upstream.URL + "/v1",
		Models:    []string{"gpt-5.4-mini"},
	}
	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	flusher := loggingplugin.NewLogFlusher(webhook.URL, "", time.Hour, 100)
	lp := loggingplugin.New(config.RequestLoggingConfig{Enabled: true}, nil)
	lp.SetFlusher(flusher)
	srv := New(cfg, "", reg, pipeline.NewEngine(lp), nil, nil, nil, nil, nil, nil, nil)

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	reqBody := `{"model":"gpt-5.4-mini","messages":[{"role":"user","content":"hello"}],"stream":true}`
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(reqBody)).WithContext(ctx)
	req.Header.Set("Content-Type", "application/json")
	rec := &firstWriteRecorder{ResponseRecorder: httptest.NewRecorder(), written: make(chan struct{})}

	done := make(chan struct{})
	go func() {
		defer close(done)
		srv.httpServer.Handler.ServeHTTP(rec, req)
	}()

	ready := (<-chan struct{})(upstreamStarted)
	if sendFirstChunk {
		ready = rec.written
	}
	select {
	case <-ready:
	case <-done:
		t.Fatalf("handler returned before the cancel point: %q", rec.Body.String())
	case <-time.After(5 * time.Second):
		t.Fatal("stream never reached the cancel point")
	}
	cancel()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("handler did not return after client cancel")
	}

	flusher.Close(context.Background())
	logMu.Lock()
	defer logMu.Unlock()
	return append([]cancelLogEntry(nil), logged...)
}

func TestStreamClientCancelMidStreamLogs499(t *testing.T) {
	logged := runStreamCancel(t, true)
	if len(logged) != 1 {
		t.Fatalf("expected 1 logged record, got %d: %+v", len(logged), logged)
	}
	if logged[0].StatusCode != 499 || logged[0].IsError {
		t.Fatalf("mid-stream client cancel logged %+v, want StatusCode=499 IsError=false", logged[0])
	}
}

func TestStreamClientCancelBeforeFirstTokenLogs499(t *testing.T) {
	logged := runStreamCancel(t, false)
	if len(logged) != 1 {
		t.Fatalf("expected 1 logged record, got %d: %+v", len(logged), logged)
	}
	if logged[0].StatusCode != 499 || logged[0].IsError {
		t.Fatalf("pre-token client cancel logged %+v, want StatusCode=499 IsError=false", logged[0])
	}
}

func TestMarkClientCancelledIgnoresDeadline(t *testing.T) {
	rc := models.AcquireRequestContext()
	defer rc.Release()

	dl, cancelDL := context.WithDeadline(context.Background(), time.Now().Add(-time.Second))
	defer cancelDL()
	markClientCancelled(dl, rc)
	if got := rc.Metadata["call_end"]; got != "" {
		t.Fatalf("deadline marked call_end=%q, want unset", got)
	}

	live := context.Background()
	markClientCancelled(live, rc)
	if got := rc.Metadata["call_end"]; got != "" {
		t.Fatalf("live context marked call_end=%q, want unset", got)
	}

	cc, cancel := context.WithCancel(context.Background())
	cancel()
	markClientCancelled(cc, rc)
	if got := rc.Metadata["call_end"]; got != "client_cancelled" {
		t.Fatalf("client cancel marked call_end=%q, want client_cancelled", got)
	}
}
