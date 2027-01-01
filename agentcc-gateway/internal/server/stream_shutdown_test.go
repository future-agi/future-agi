package server

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	loggingplugin "github.com/futureagi/agentcc-gateway/internal/plugins/logging"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

type shutdownLogEntry struct {
	TotalTokens int               `json:"total_tokens"`
	StatusCode  int               `json:"status_code"`
	IsError     bool              `json:"is_error"`
	Cost        float64           `json:"cost"`
	Metadata    map[string]string `json:"metadata"`
}

func TestStreamLongerThanShutdownTimeoutLogsCostAndEmitsErrorEvent(t *testing.T) {
	upstreamCanceled := make(chan struct{})
	var cancelOnce sync.Once
	testDone := make(chan struct{})
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/chat/completions" {
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"data":[]}`))
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`data: {"id":"c-shutdown","object":"chat.completion.chunk","created":1,"model":"gpt-4o-mini","choices":[{"index":0,"delta":{"role":"assistant","content":"partial answer from long stream"}}]}` + "\n\n"))
		w.(http.Flusher).Flush()
		select {
		case <-r.Context().Done():
			cancelOnce.Do(func() { close(upstreamCanceled) })
		case <-testDone:
		}
	}))
	defer upstream.Close()
	defer close(testDone)

	var logMu sync.Mutex
	var logged []shutdownLogEntry
	webhook := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Logs []shutdownLogEntry `json:"logs"`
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
		Models:    []string{"gpt-4o-mini"},
	}
	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	flusher := loggingplugin.NewLogFlusher(webhook.URL, "", time.Hour, 100)
	lp := loggingplugin.New(config.RequestLoggingConfig{Enabled: true}, nil)
	lp.SetFlusher(flusher)
	cp := costplugin.New(true, testModelDBPtr().Load, nil, nil)
	srv := New(cfg, "", reg, pipeline.NewEngine(cp, lp), nil, nil, nil, nil, nil, nil, nil)

	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	serveDone := make(chan error, 1)
	go func() {
		serveDone <- srv.httpServer.Serve(ln)
	}()

	reqBody := `{"model":"gpt-4o-mini","messages":[{"role":"user","content":"write a long response"}],"stream":true}`
	resp, err := http.Post("http://"+ln.Addr().String()+"/v1/chat/completions", "application/json", bytes.NewBufferString(reqBody))
	if err != nil {
		t.Fatalf("POST stream: %v", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		body, _ := io.ReadAll(resp.Body)
		t.Fatalf("status = %d, want 200 (body=%q)", resp.StatusCode, string(body))
	}

	// Read until the first SSE chunk arrives so the stream is confirmed active.
	reader := bufio.NewReader(resp.Body)
	var received strings.Builder
	for {
		line, err := reader.ReadString('\n')
		if err != nil {
			t.Fatalf("reading first chunk: %v (received=%q)", err, received.String())
		}
		received.WriteString(line)
		if strings.Contains(line, "partial answer from long stream") {
			break
		}
	}

	// Trigger shutdown with a deadline shorter than the active stream.
	shutdownCtx, shutdownCancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer shutdownCancel()
	_ = srv.Shutdown(shutdownCtx)

	// Flush logs after Shutdown returns, matching executeGracefulShutdown.
	drainCtx, drainCancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer drainCancel()
	flusher.Close(drainCtx)

	// Read the remainder of the client stream.
	rest, _ := io.ReadAll(reader)
	received.Write(rest)
	fullBody := received.String()

	if !strings.Contains(fullBody, "server_shutdown") {
		t.Fatalf("client stream did not receive server_shutdown error event; got %q", fullBody)
	}
	if strings.Contains(fullBody, "[DONE]") {
		t.Fatalf("interrupted stream must not emit [DONE]; got %q", fullBody)
	}

	select {
	case <-upstreamCanceled:
	case <-time.After(2 * time.Second):
		t.Fatal("upstream stream context was not canceled on shutdown deadline")
	}

	logMu.Lock()
	entries := append([]shutdownLogEntry(nil), logged...)
	logMu.Unlock()
	if len(entries) != 1 {
		t.Fatalf("flushed %d request logs, want 1", len(entries))
	}
	entry := entries[0]
	if entry.StatusCode != http.StatusServiceUnavailable {
		t.Errorf("logged status_code = %d, want %d", entry.StatusCode, http.StatusServiceUnavailable)
	}
	if !entry.IsError {
		t.Errorf("logged is_error = false, want true")
	}
	if entry.TotalTokens <= 0 {
		t.Errorf("logged total_tokens = %d, want > 0 (partial usage)", entry.TotalTokens)
	}
	if entry.Cost <= 0 {
		t.Errorf("logged cost = %v, want > 0 (partial cost)", entry.Cost)
	}
	if got := entry.Metadata["call_end"]; got != callEndServerShutdown {
		t.Errorf("logged call_end = %q, want %q", got, callEndServerShutdown)
	}
}

func TestServerShutdownHelpers(t *testing.T) {
	rc := models.AcquireRequestContext()
	defer rc.Release()

	sdCtx, sdCancel := context.WithCancelCause(context.Background())
	sdCancel(errServerShutdown)

	if !isServerShutdown(sdCtx) {
		t.Fatal("isServerShutdown(sdCtx) = false, want true")
	}
	if callerStoppedStream(sdCtx, false) {
		t.Fatal("callerStoppedStream(sdCtx, false) = true, want false")
	}
	if got := streamCutError(sdCtx, rc); got == nil || got.Code != "server_shutdown" || got.Status != http.StatusServiceUnavailable {
		t.Fatalf("streamCutError(sdCtx) = %+v, want 503 server_shutdown", got)
	}
	if got := streamDeadlineError(sdCtx, nil, rc); got == nil || got.Code != "server_shutdown" {
		t.Fatalf("streamDeadlineError(sdCtx) = %+v, want server_shutdown", got)
	}
	if got := anthropicStreamEndError(sdCtx, context.Canceled); got == nil || got.Code != "server_shutdown" {
		t.Fatalf("anthropicStreamEndError(sdCtx) = %+v, want server_shutdown", got)
	}
	if got := responsesStreamEndError(sdCtx, sdCtx, rc, context.Canceled); got == nil || got.Code != "server_shutdown" {
		t.Fatalf("responsesStreamEndError(sdCtx) = %+v, want server_shutdown", got)
	}
	if got := genaiStreamEndError(sdCtx, sdCtx, rc, context.Canceled); got == nil || got.Code != "server_shutdown" {
		t.Fatalf("genaiStreamEndError(sdCtx) = %+v, want server_shutdown", got)
	}
	if got := callEndAfter(nil, sdCtx); got != callEndServerShutdown {
		t.Fatalf("callEndAfter(sdCtx) = %q, want %q", got, callEndServerShutdown)
	}
	markClientCancelled(sdCtx, rc)
	if got := rc.Metadata["call_end"]; got != "" {
		t.Fatalf("markClientCancelled marked call_end=%q on server shutdown, want empty", got)
	}
}

func TestAnthropicCanonicalShutdownBillsPartialNotHold(t *testing.T) {
	sdCtx, sdCancel := context.WithCancelCause(context.Background())
	sdCancel(errServerShutdown)

	clientCtx, clientCancel := context.WithCancel(context.Background())
	clientCancel()

	deadlineCtx, deadlineCancel := context.WithDeadline(context.Background(), time.Now().Add(-time.Second))
	defer deadlineCancel()

	if streamCutShouldBillHold(sdCtx, false, false) {
		t.Fatal("streamCutShouldBillHold(server shutdown) = true, want false")
	}
	if streamCutShouldBillHold(clientCtx, false, false) {
		t.Fatal("streamCutShouldBillHold(client cancel) = true, want false")
	}
	if !streamCutShouldBillHold(deadlineCtx, false, false) {
		t.Fatal("streamCutShouldBillHold(deadline) = false, want true")
	}
	if !streamCutShouldBillHold(context.Background(), false, false) {
		t.Fatal("streamCutShouldBillHold(upstream cut) = false, want true")
	}

	runCase := func(ctx context.Context) (dispatchedWithoutUsage bool, estimated bool) {
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.SetMetadata("billing_mode", billingManaged)
		rc.Request = &models.ChatCompletionRequest{
			Model:    "claude-sonnet-4-20250514",
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
		}
		usageCh := make(chan streamUsage, 1)
		usageCh <- streamUsage{
			model:    "claude-sonnet-4-20250514",
			streamed: streamedOutput{chars: 40},
		}
		applyCanonicalStreamUsageOf(rc, usageCh, "", streamCutShouldBillHold(ctx, false, false))
		return rc.Metadata[usageUnreadableMetadataKey] != "", rc.Response != nil && rc.Response.Usage != nil && rc.Response.Usage.Estimated
	}

	sdHold, sdEst := runCase(sdCtx)
	if sdHold {
		t.Fatal("server shutdown on /v1/messages marked DispatchedWithoutUsage (full hold), want partial estimate")
	}
	if !sdEst {
		t.Fatal("server shutdown on /v1/messages did not record estimated partial usage")
	}

	clientHold, clientEst := runCase(clientCtx)
	if clientHold || !clientEst {
		t.Fatalf("client cancel on /v1/messages: hold=%v est=%v, want false/true", clientHold, clientEst)
	}

	deadlineHold, _ := runCase(deadlineCtx)
	if !deadlineHold {
		t.Fatal("deadline cut on /v1/messages did not mark DispatchedWithoutUsage")
	}
}
