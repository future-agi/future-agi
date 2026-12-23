package server

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	loggingplugin "github.com/futureagi/agentcc-gateway/internal/plugins/logging"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// blockedClient is a client that stopped reading: the write that carries at
// fails, once cut has ended the request, as when the shutdown closes the
// connection under a blocked write.
type blockedClient struct {
	*httptest.ResponseRecorder
	at     string
	cut    func()
	failed bool
}

func (c *blockedClient) Write(b []byte) (int, error) {
	if c.failed || bytes.Contains(b, []byte(c.at)) {
		c.failed = true
		c.cut()
		return 0, io.ErrClosedPipe
	}
	return c.ResponseRecorder.Write(b)
}

// blockedStreamRoutes are the streams of chat, completions, Responses, Messages
// and generateContent. Assistants runs and speech streams are not among them:
// they do not record the shutdown's cut. end is what the write that carries the
// stream's end holds.
var blockedStreamRoutes = []struct{ name, path, body, end string }{
	{"chat", "/v1/chat/completions", `{"model":"gpt-4o","stream":true,"messages":[{"role":"user","content":"hi"}]}`, "[DONE]"},
	{"completions", "/v1/completions", `{"model":"gpt-4o","stream":true,"prompt":"hi"}`, "[DONE]"},
	{"responses", "/v1/responses", `{"model":"gpt-4o","stream":true,"input":"hi"}`, "response.completed"},
	{"messages, translated", "/v1/messages", `{"model":"gpt-4o","stream":true,"max_tokens":100,"messages":[{"role":"user","content":"hi"}]}`, "message_stop"},
	{"messages, native", "/v1/messages", `{"model":"claude-sonnet-4-5","stream":true,"max_tokens":100,"messages":[{"role":"user","content":"hi"}]}`, "message_stop"},
	{"generateContent, translated", "/v1beta/models/gpt-4o:streamGenerateContent?alt=sse", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`, "finishReason"},
	{"generateContent, native", "/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`, "finishReason"},
}

// blockedStreamEvents is a stream's text, then its end, in the format of the
// upstream path.
func blockedStreamEvents(path string) (text, end string) {
	switch {
	case strings.HasSuffix(path, "/messages"):
		return `event: message_start` + "\n" + `data: {"type":"message_start","message":{"id":"m","type":"message","role":"assistant","model":"claude-sonnet-4-5","content":[],"usage":{"input_tokens":10,"output_tokens":1}}}` + "\n\n" +
				`event: content_block_delta` + "\n" + `data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"partial answer"}}` + "\n\n",
			`event: message_delta` + "\n" + `data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":4}}` + "\n\n" +
				`event: message_stop` + "\n" + `data: {"type":"message_stop"}` + "\n\n"
	case strings.HasSuffix(path, "/responses"):
		return `event: response.output_text.delta` + "\n" + `data: {"type":"response.output_text.delta","item_id":"m1","output_index":0,"content_index":0,"delta":"partial answer"}` + "\n\n",
			`event: response.completed` + "\n" + `data: {"type":"response.completed","response":{"id":"r1","object":"response","status":"completed","model":"gpt-4o","output":[],"usage":{"input_tokens":10,"output_tokens":4,"total_tokens":14}}}` + "\n\n"
	case strings.Contains(path, "streamGenerateContent"):
		return `data: {"candidates":[{"content":{"role":"model","parts":[{"text":"partial answer"}]}}]}` + "\n\n",
			`data: {"candidates":[{"content":{"role":"model","parts":[{"text":"."}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":10,"candidatesTokenCount":4,"totalTokenCount":14}}` + "\n\n"
	default:
		return `data: {"id":"c","object":"chat.completion.chunk","model":"gpt-4o","choices":[{"index":0,"delta":{"content":"partial answer"}}]}` + "\n\n",
			`data: {"id":"c","object":"chat.completion.chunk","model":"gpt-4o","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}` + "\n\n" +
				`data: {"id":"c","object":"chat.completion.chunk","model":"gpt-4o","choices":[],"usage":{"prompt_tokens":10,"completion_tokens":4,"total_tokens":14}}` + "\n\n" +
				"data: [DONE]\n\n"
	}
}

// logOfBlockedStream is the request log of a stream whose client blocks at the
// write that carries at, when cause ends the request.
func logOfBlockedStream(t *testing.T, path, body, at string, whole bool, cause error) map[string]any {
	t.Helper()
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			return
		}
		_, _ = io.Copy(io.Discard, r.Body)
		text, end := blockedStreamEvents(r.URL.Path)
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, text)
		w.(http.Flusher).Flush()
		if whole {
			_, _ = io.WriteString(w, end)
			return
		}
		select {
		case <-r.Context().Done():
		case <-time.After(10 * time.Second):
		}
	}))
	t.Cleanup(up.Close)
	var mu sync.Mutex
	var logged []map[string]any
	hook := httptest.NewServer(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
		var got struct {
			Logs []map[string]any `json:"logs"`
		}
		_ = json.NewDecoder(r.Body).Decode(&got)
		mu.Lock()
		defer mu.Unlock()
		logged = append(logged, got.Logs...)
	}))
	t.Cleanup(hook.Close)

	cfg := config.DefaultConfig()
	for _, p := range []struct{ format, model string }{{"openai", "gpt-4o"}, {"anthropic", "claude-sonnet-4-5"}, {"gemini", "gemini-2.5-flash"}} {
		cfg.Providers[p.format] = config.ProviderConfig{APIFormat: p.format, APIKey: "test-key", BaseURL: up.URL, Models: []string{p.model}}
	}
	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	flusher := loggingplugin.NewLogFlusher(hook.URL, "", time.Hour, 100)
	lp := loggingplugin.New(config.RequestLoggingConfig{Enabled: true}, nil)
	lp.SetFlusher(flusher)
	srv := New(cfg, "", reg, pipeline.NewEngine(costplugin.New(true, testModelDBPtr().Load, nil, nil), lp), nil, nil, nil, nil, nil, nil, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)

	ctx, cancel := context.WithCancelCause(context.Background())
	defer cancel(nil)
	req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body)).WithContext(ctx)
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("anthropic-version", "2023-06-01")
	w := &blockedClient{ResponseRecorder: httptest.NewRecorder(), at: at, cut: func() { cancel(cause) }}
	srv.httpServer.Handler.ServeHTTP(w, req)
	if !w.failed {
		t.Fatalf("no write carried %q: %d %s", at, w.Code, w.Body)
	}
	drain, cancelDrain := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancelDrain()
	flusher.Close(drain)
	mu.Lock()
	defer mu.Unlock()
	if len(logged) != 1 {
		t.Fatalf("request logs = %v, want one", logged)
	}
	return logged[0]
}

// A stream cut by the shutdown while its client was blocked is logged as the
// shutdown's 503 on each of these routes, and costs what it costs when the client
// leaves. A stream whose end the gateway had read stays a finished one.
func TestStreamCutByShutdownWhileItsClientIsBlocked(t *testing.T) {
	for _, tc := range blockedStreamRoutes {
		t.Run(tc.name, func(t *testing.T) {
			cut := logOfBlockedStream(t, tc.path, tc.body, "partial", false, errServerShutdown)
			if cut["status_code"] != float64(503) || cut["error_code"] != "server_shutdown" || cut["is_error"] != true {
				t.Errorf("logged %v %v, want 503 server_shutdown", cut["status_code"], cut["error_code"])
			}
			left := logOfBlockedStream(t, tc.path, tc.body, "partial", false, context.Canceled)
			if left["status_code"] == float64(503) || left["error_code"] == "server_shutdown" {
				t.Errorf("a client that left is logged %v %v", left["status_code"], left["error_code"])
			}
			if cut["cost"] != left["cost"] || cut["total_tokens"] != left["total_tokens"] {
				t.Errorf("the shutdown's cut cost %v for %v tokens; a client's %v for %v", cut["cost"], cut["total_tokens"], left["cost"], left["total_tokens"])
			}
			ended := logOfBlockedStream(t, tc.path, tc.body, tc.end, true, errServerShutdown)
			if ended["status_code"] != float64(200) {
				t.Errorf("a finished stream is logged %v %v, want 200", ended["status_code"], ended["error_code"])
			}
			t.Logf("cut %v/%v left %v (%v)/%v ended %v/%v", cut["cost"], cut["total_tokens"], left["status_code"], left["cost"], left["total_tokens"], ended["cost"], ended["total_tokens"])
		})
	}
}

// A run's budget counts an own-key stream of unknown cost at its worst case,
// also when the shutdown cut it: a recorded failure would count it as 0.
func TestRunBudgetCountsAStreamCutByShutdownWhileItsClientIsBlocked(t *testing.T) {
	remaining := func(cause error) string {
		up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			var req struct{ Stream bool }
			_ = json.NewDecoder(r.Body).Decode(&req)
			if !req.Stream {
				w.Header().Set("Content-Type", "application/json")
				_, _ = io.WriteString(w, `{"id":"c","object":"chat.completion","model":"gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}`)
				return
			}
			text, _ := blockedStreamEvents(r.URL.Path)
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, text)
			w.(http.Flusher).Flush()
			select {
			case <-r.Context().Done():
			case <-time.After(10 * time.Second):
			}
		}))
		defer up.Close()
		ht := r7BudgetGateway(t, up.URL, nil)
		run := []string{"x-agentcc-run-id", "cut-run", "x-agentcc-budget-usd", "5"}
		if cause != nil {
			ctx, cancel := context.WithCancelCause(context.Background())
			defer cancel(nil)
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(strings.Replace(r7BudgetBody, "{", `{"stream":true,`, 1))).WithContext(ctx)
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set("Authorization", "Bearer "+r7BudgetKey)
			req.Header.Set(run[0], run[1])
			req.Header.Set(run[2], run[3])
			w := &blockedClient{ResponseRecorder: httptest.NewRecorder(), at: "partial", cut: func() { cancel(cause) }}
			ht.srv.httpServer.Handler.ServeHTTP(w, req)
			if !w.failed {
				t.Fatalf("the stream sent no text: %d %s", w.Code, w.Body)
			}
		}
		return r7BudgetChat(t, ht, r7BudgetKey, r7BudgetBody, run...).Header().Get("x-agentcc-budget-remaining-usd")
	}
	whole, left, cut := remaining(nil), remaining(context.Canceled), remaining(errServerShutdown)
	if cut != left || cut == whole || cut == "" {
		t.Errorf("the run has %q left after the shutdown's cut, %q after a client's, %q without the stream", cut, left, whole)
	}
}
