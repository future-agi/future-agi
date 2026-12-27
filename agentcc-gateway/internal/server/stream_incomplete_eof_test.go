package server

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

func newIncompleteEOFTestServer(t *testing.T, provs map[string]config.ProviderConfig) (*Server, *b3AnthCapturePlugin) {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Providers = provs
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("registry: %v", err)
	}
	rec := &b3AnthCapturePlugin{}
	engine := pipeline.NewEngine(rec)
	srv := New(cfg, "", registry, engine, nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv, rec
}

func TestStreamTerminalEventHelpers(t *testing.T) {
	if err := incompleteStreamError(); err.Status != http.StatusBadGateway || err.Code != "upstream_error" {
		t.Fatalf("incompleteStreamError() = %+v, want 502 upstream_error", err)
	}

	if !anthropicTerminalEvent("message_stop", nil) {
		t.Error("anthropicTerminalEvent should match named message_stop")
	}
	if !anthropicTerminalEvent("", []byte(`{"type":"message_stop"}`)) {
		t.Error("anthropicTerminalEvent should match unnamed message_stop JSON")
	}
	if anthropicTerminalEvent("content_block_delta", []byte(`{"type":"content_block_delta"}`)) {
		t.Error("anthropicTerminalEvent should not match content_block_delta")
	}

	if !genaiTerminalEvent([]byte(`{"candidates":[{"finishReason":"STOP"}]}`)) {
		t.Error("genaiTerminalEvent should match finishReason STOP")
	}
	if !genaiTerminalEvent([]byte(`{"promptFeedback":{"blockReason":"SAFETY"}}`)) {
		t.Error("genaiTerminalEvent should match promptFeedback blockReason")
	}
	if genaiTerminalEvent([]byte(`{"candidates":[{"finishReason":"FINISH_REASON_UNSPECIFIED"}]}`)) {
		t.Error("genaiTerminalEvent should not match FINISH_REASON_UNSPECIFIED")
	}
	if genaiTerminalEvent([]byte(`{"candidates":[{"content":{"parts":[{"text":"hi"}]}}]}`)) {
		t.Error("genaiTerminalEvent should not match partial content chunk")
	}
}

func TestAnthropicNativeStreamCleanEOFWithoutTerminalFails(t *testing.T) {
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(
			"event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"claude-sonnet-5-5\",\"content\":[],\"usage\":{\"input_tokens\":5,\"output_tokens\":1}}}\n\n" +
				"event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"partial\"}}\n\n",
		))
	}))
	defer up.Close()

	off := false
	srv, rec := newIncompleteEOFTestServer(t, map[string]config.ProviderConfig{
		"anthropic": {BaseURL: up.URL, APIKey: "sk-ant-test", APIFormat: "anthropic", Models: []string{"claude-sonnet-5-5"}, AutoDiscover: &off},
	})

	req := httptest.NewRequest(http.MethodPost, "/v1/messages", strings.NewReader(`{"model":"claude-sonnet-5-5","max_tokens":16,"stream":true,"messages":[{"role":"user","content":"hi"}]}`))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("anthropic-version", "2023-06-01")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200 SSE; body=%s", w.Code, w.Body.String())
	}
	body := w.Body.String()
	if !strings.Contains(body, "event: error") || !strings.Contains(body, "ended before completing") {
		t.Fatalf("expected error event on incomplete clean EOF, got:\n%s", body)
	}
	if rec.status.Load() != http.StatusBadGateway {
		t.Errorf("recorded status = %d, want 502", rec.status.Load())
	}
}

// A server in OpenAI's format can close its stream in good order without a finish
// reason and [DONE]. Each kind of client then gets the whole answer, and the call is
// recorded as served.
func TestStreamClosedInGoodOrderCompletes(t *testing.T) {
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(
			"data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"whole answer\"}}]}\n\n" +
				"data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"choices\":[],\"usage\":{\"prompt_tokens\":5,\"completion_tokens\":2,\"total_tokens\":7}}\n\n",
		))
	}))
	defer up.Close()

	off := false
	for _, format := range []string{"openai", "azure"} {
		for _, route := range []struct{ path, body, end string }{
			{"/v1/chat/completions", `{"model":"gpt-4o","stream":true,"stream_options":{"include_usage":true},"messages":[{"role":"user","content":"hi"}]}`, "data: [DONE]"},
			{"/v1/messages", `{"model":"gpt-4o","max_tokens":16,"stream":true,"messages":[{"role":"user","content":"hi"}]}`, "event: message_stop"},
		} {
			t.Run(format+route.path, func(t *testing.T) {
				srv, rec := newIncompleteEOFTestServer(t, map[string]config.ProviderConfig{
					format: {BaseURL: up.URL, APIKey: "sk-test", APIFormat: format, Models: []string{"gpt-4o"}, AutoDiscover: &off},
				})
				req := httptest.NewRequest(http.MethodPost, route.path, strings.NewReader(route.body))
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set("anthropic-version", "2023-06-01")
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, req)

				body := w.Body.String()
				if w.Code != http.StatusOK || !strings.Contains(body, "whole answer") || !strings.Contains(body, route.end) || strings.Contains(body, `"error"`) {
					t.Fatalf("status = %d, want 200 with the whole answer and %q; body=%s", w.Code, route.end, body)
				}
				if route.path == "/v1/chat/completions" && !strings.Contains(body, `"total_tokens":7`) {
					t.Errorf("the usage is missing: %s", body)
				}
				if got := rec.status.Load(); got != http.StatusOK {
					t.Errorf("recorded status = %d, want 200", got)
				}
			})
		}
	}
}

// A client in Google's format gets what a server in that format sent, unchanged, when
// the stream closes in good order: without a finish reason, with another end mark, or
// as one JSON array. A stream that sent nothing, and one whose connection breaks, end
// with an error chunk.
func TestGenAINativeStreamClosedInGoodOrderCompletes(t *testing.T) {
	const chunk = `{"candidates":[{"content":{"role":"model","parts":[{"text":"whole answer"}]}}]}`
	const usage = `{"usageMetadata":{"promptTokenCount":5,"candidatesTokenCount":2,"totalTokenCount":7}}`
	for _, tc := range []struct {
		name, sent    string
		broken, fails bool
	}{
		{name: "no finish reason", sent: "data: " + chunk + "\n\n"},
		{name: "usage is last", sent: "data: " + chunk + "\n\ndata: " + usage + "\n\n"},
		{name: "done is last", sent: "data: " + chunk + "\n\ndata: [DONE]\n\n"},
		{name: "finish reason in snake case", sent: `data: {"candidates":[{"content":{"role":"model","parts":[{"text":"whole answer"}]},"finish_reason":"STOP"}]}` + "\n\n"},
		{name: "one JSON array", sent: "[" + chunk + ",\r\n" + usage + "]"},
		{name: "nothing", fails: true},
		{name: "keep-alive only", sent: ": ping\n\n", fails: true},
		{name: "broken connection", sent: "data: " + chunk + "\n\n", broken: true, fails: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(tc.sent))
				if tc.broken {
					w.(http.Flusher).Flush()
					panic(http.ErrAbortHandler)
				}
			}))
			defer up.Close()

			off := false
			srv, rec := newIncompleteEOFTestServer(t, map[string]config.ProviderConfig{
				"gemini": {BaseURL: up.URL, APIKey: "gm-test-key", APIFormat: "gemini", Models: []string{"gemini-2.5-flash"}, AutoDiscover: &off},
			})

			req := httptest.NewRequest(http.MethodPost, "/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse", strings.NewReader(`{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`))
			req.Header.Set("Content-Type", "application/json")
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)

			body, wantStatus := w.Body.String(), int32(http.StatusOK)
			if tc.fails {
				wantStatus = http.StatusBadGateway
			}
			if w.Code != http.StatusOK || !strings.HasPrefix(body, tc.sent) || strings.Contains(body, `"error"`) != tc.fails || !tc.fails && body != tc.sent {
				t.Fatalf("status = %d, want 200 with what the server sent, and an error chunk: %t; body=%s", w.Code, tc.fails, body)
			}
			if got := rec.status.Load(); got != wantStatus {
				t.Errorf("recorded status = %d, want %d", got, wantStatus)
			}
		})
	}
}

func TestResponsesNativeStreamCleanEOFWithoutTerminalFails(t *testing.T) {
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(
			"event: response.created\ndata: {\"type\":\"response.created\",\"response\":{\"id\":\"resp_1\",\"status\":\"in_progress\"}}\n\n" +
				"event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"partial\"}\n\n",
		))
	}))
	defer up.Close()

	off := false
	srv, rec := newIncompleteEOFTestServer(t, map[string]config.ProviderConfig{
		"openai": {BaseURL: up.URL, APIKey: "sk-openai-test", APIFormat: "openai", Models: []string{"gpt-4o"}, AutoDiscover: &off},
	})

	req := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(`{"model":"gpt-4o","stream":true,"input":"hi"}`))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200 SSE; body=%s", w.Code, w.Body.String())
	}
	body := w.Body.String()
	if !strings.Contains(body, "event: error") || !strings.Contains(body, "ended before completing") {
		t.Fatalf("expected error event on incomplete Responses clean EOF, got:\n%s", body)
	}
	if rec.status.Load() != http.StatusBadGateway {
		t.Errorf("recorded status = %d, want 502", rec.status.Load())
	}
}

func TestResponsesNativeStreamCleanEOFWithTerminalSucceeds(t *testing.T) {
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(
			"event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"done\"}\n\n" +
				"event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"id\":\"resp_2\",\"status\":\"completed\",\"usage\":{\"input_tokens\":5,\"output_tokens\":2}}}\n\n",
		))
	}))
	defer up.Close()

	off := false
	srv, rec := newIncompleteEOFTestServer(t, map[string]config.ProviderConfig{
		"openai": {BaseURL: up.URL, APIKey: "sk-openai-test", APIFormat: "openai", Models: []string{"gpt-4o"}, AutoDiscover: &off},
	})

	req := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(`{"model":"gpt-4o","stream":true,"input":"hi"}`))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200 SSE; body=%s", w.Code, w.Body.String())
	}
	body := w.Body.String()
	if strings.Contains(body, "event: error") || strings.Contains(body, "ended before completing") {
		t.Fatalf("unexpected error event on completed Responses stream, got:\n%s", body)
	}
	if rec.status.Load() == http.StatusBadGateway {
		t.Errorf("recorded status = %d, must not be 502 on completed stream", rec.status.Load())
	}
}

func TestResponsesNativeStreamErrorEventEOFNotDuplicated(t *testing.T) {
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(
			"event: response.created\ndata: {\"type\":\"response.created\",\"response\":{\"id\":\"resp_3\",\"status\":\"in_progress\"}}\n\n" +
				"event: error\ndata: {\"type\":\"error\",\"code\":\"server_error\",\"message\":\"upstream failed\",\"param\":null}\n\n",
		))
	}))
	defer up.Close()

	off := false
	srv, rec := newIncompleteEOFTestServer(t, map[string]config.ProviderConfig{
		"openai": {BaseURL: up.URL, APIKey: "sk-openai-test", APIFormat: "openai", Models: []string{"gpt-4o"}, AutoDiscover: &off},
	})

	req := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(`{"model":"gpt-4o","stream":true,"input":"hi"}`))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200 SSE; body=%s", w.Code, w.Body.String())
	}
	body := w.Body.String()
	if strings.Count(body, "event: error") != 1 {
		t.Fatalf("expected exactly 1 upstream error event, got:\n%s", body)
	}
	if strings.Contains(body, "ended before completing") {
		t.Fatalf("unexpected duplicate incomplete-stream error event, got:\n%s", body)
	}
	if rec.status.Load() != http.StatusBadGateway {
		t.Errorf("recorded status = %d, want 502", rec.status.Load())
	}
}
