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

func TestGenAINativeStreamCleanEOFWithoutTerminalFails(t *testing.T) {
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(
			"data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"partial\"}]}}]}\n\n",
		))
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

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200 SSE; body=%s", w.Code, w.Body.String())
	}
	body := w.Body.String()
	if !strings.Contains(body, `"error"`) || !strings.Contains(body, "ended before completing") {
		t.Fatalf("expected error chunk on incomplete GenAI clean EOF, got:\n%s", body)
	}
	if rec.status.Load() != http.StatusBadGateway {
		t.Errorf("recorded status = %d, want 502", rec.status.Load())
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
