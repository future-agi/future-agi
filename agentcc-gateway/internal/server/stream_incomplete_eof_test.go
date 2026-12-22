package server

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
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

	if !assistantsTerminalEvent("done", []byte("[DONE]")) {
		t.Error("assistantsTerminalEvent should match done event")
	}
	if !assistantsTerminalEvent("", []byte(" [DONE] ")) {
		t.Error("assistantsTerminalEvent should match unnamed [DONE]")
	}
	if assistantsTerminalEvent("thread.run.in_progress", []byte(`{"status":"in_progress"}`)) {
		t.Error("assistantsTerminalEvent should not match in_progress event")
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

func TestResponsesStreamCleanEOFWithoutTerminalFails(t *testing.T) {
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(
			"event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"partial\"}\n\n",
		))
	}))
	defer up.Close()

	off := false
	srv, rec := newIncompleteEOFTestServer(t, map[string]config.ProviderConfig{
		"openai": {BaseURL: up.URL, APIKey: "sk-openai-test", APIFormat: "openai", Models: []string{"gpt-4o"}, AutoDiscover: &off},
	})

	req := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(`{"model":"gpt-4o","input":"hi","stream":true}`))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200 SSE; body=%s", w.Code, w.Body.String())
	}
	body := w.Body.String()
	if !strings.Contains(body, "event: error") || !strings.Contains(body, "ended before completing") {
		t.Fatalf("expected error event on incomplete responses clean EOF, got:\n%s", body)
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

func TestAssistantsStreamCleanEOFWithoutTerminalFails(t *testing.T) {
	srv, rec := b3AsstStreamGateway(t, func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(b3AsstRunCreated))
	})

	w := b3AsstRunStream(t, srv, nil)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200 SSE; body=%s", w.Code, w.Body.String())
	}
	body := w.Body.String()
	if !strings.Contains(body, "event: error") || !strings.Contains(body, "ended before completing") {
		t.Fatalf("expected error event on incomplete Assistants clean EOF, got:\n%s", body)
	}
	out := rec.only(t)
	if len(out.errors) == 0 {
		t.Fatal("expected incomplete stream error recorded on RequestContext")
	}
	var apiErr *models.APIError
	found := false
	for _, err := range out.errors {
		if e, ok := err.(*models.APIError); ok {
			apiErr = e
			found = true
			break
		}
	}
	if !found || apiErr.Status != http.StatusBadGateway {
		t.Errorf("recorded errors = %v, want 502 APIError", out.errors)
	}
}
