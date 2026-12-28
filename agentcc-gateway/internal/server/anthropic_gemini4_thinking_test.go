package server

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	geminiprov "github.com/futureagi/agentcc-gateway/internal/providers/gemini"
)

type captureGeminiUpstream struct {
	mu     sync.Mutex
	bodies [][]byte
}

func (u *captureGeminiUpstream) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	raw, _ := io.ReadAll(r.Body)
	u.mu.Lock()
	u.bodies = append(u.bodies, raw)
	u.mu.Unlock()
	w.Header().Set("Content-Type", "application/json")
	_, _ = w.Write([]byte(`{"candidates":[{"content":{"role":"model","parts":[{"text":"ok"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":10,"candidatesTokenCount":5,"totalTokenCount":15}}`))
}

func (u *captureGeminiUpstream) lastBody(t *testing.T) map[string]any {
	t.Helper()
	u.mu.Lock()
	defer u.mu.Unlock()
	if len(u.bodies) == 0 {
		t.Fatal("upstream received no request")
	}
	var out map[string]any
	if err := json.Unmarshal(u.bodies[len(u.bodies)-1], &out); err != nil {
		t.Fatalf("unmarshal upstream body: %v", err)
	}
	return out
}

func newGemini4ThinkingServer(t *testing.T) (*Server, *captureGeminiUpstream) {
	t.Helper()
	upstream := &captureGeminiUpstream{}
	ts := httptest.NewServer(upstream)
	t.Cleanup(ts.Close)

	cfg := config.DefaultConfig()
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	gp, err := geminiprov.New("google", config.ProviderConfig{
		Type:      "gemini",
		APIFormat: "google",
		BaseURL:   ts.URL,
		APIKey:    "test-key",
		Models:    []string{"gemini-4-hydrogen", "gemini-3.8-flash"},
	})
	if err != nil {
		t.Fatalf("creating gemini provider: %v", err)
	}
	registry.RegisterProvider("google", gp, []string{"gemini-4-hydrogen", "gemini-3.8-flash"})

	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)
	t.Cleanup(func() {
		if srv.asyncWorker != nil {
			srv.asyncWorker.Stop()
		}
	})
	return srv, upstream
}

func thinkingLevelFromGeminiBody(body map[string]any) (string, bool) {
	gc, ok := body["generationConfig"].(map[string]any)
	if !ok {
		return "", false
	}
	tc, ok := gc["thinkingConfig"].(map[string]any)
	if !ok {
		return "", false
	}
	lvl, ok := tc["thinkingLevel"].(string)
	return lvl, ok
}

func TestAnthropicMessages_Gemini4Thinking(t *testing.T) {
	t.Run("forwards output_config.effort to gemini-4 target", func(t *testing.T) {
		srv, upstream := newGemini4ThinkingServer(t)
		reqBody := `{"model":"gemini-4-hydrogen","max_tokens":64,"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`
		rec := httptest.NewRecorder()
		req := httptest.NewRequest(http.MethodPost, "/v1/messages", bytes.NewBufferString(reqBody))
		req.Header.Set("Content-Type", "application/json")
		srv.router.ServeHTTP(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
		}
		got, ok := thinkingLevelFromGeminiBody(upstream.lastBody(t))
		if !ok || got != "low" {
			t.Fatalf("thinkingLevel=(%q, %v), want (\"low\", true)", got, ok)
		}
		if strings.Contains(rec.Header().Get("x-agentcc-translation-drops"), "thinking_unsupported") {
			t.Fatalf("unexpected thinking_unsupported drop: %q", rec.Header().Get("x-agentcc-translation-drops"))
		}
	})

	t.Run("forwards thinking budget to gemini-4 target", func(t *testing.T) {
		srv, upstream := newGemini4ThinkingServer(t)
		reqBody := `{"model":"gemini-4-hydrogen","max_tokens":64,"thinking":{"type":"enabled","budget_tokens":4096},"messages":[{"role":"user","content":"hi"}]}`
		rec := httptest.NewRecorder()
		req := httptest.NewRequest(http.MethodPost, "/v1/messages", bytes.NewBufferString(reqBody))
		req.Header.Set("Content-Type", "application/json")
		srv.router.ServeHTTP(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
		}
		got, ok := thinkingLevelFromGeminiBody(upstream.lastBody(t))
		if !ok || got != "medium" {
			t.Fatalf("thinkingLevel=(%q, %v), want (\"medium\", true)", got, ok)
		}
		if strings.Contains(rec.Header().Get("x-agentcc-translation-drops"), "thinking_unsupported") {
			t.Fatalf("unexpected thinking_unsupported drop: %q", rec.Header().Get("x-agentcc-translation-drops"))
		}
	})

	t.Run("forwards disabled thinking as the least level of a gemini-4 target", func(t *testing.T) {
		srv, upstream := newGemini4ThinkingServer(t)
		reqBody := `{"model":"gemini-4-hydrogen","max_tokens":64,"thinking":{"type":"disabled"},"messages":[{"role":"user","content":"hi"}]}`
		rec := httptest.NewRecorder()
		req := httptest.NewRequest(http.MethodPost, "/v1/messages", bytes.NewBufferString(reqBody))
		req.Header.Set("Content-Type", "application/json")
		srv.router.ServeHTTP(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
		}
		got, ok := thinkingLevelFromGeminiBody(upstream.lastBody(t))
		if !ok || got != "low" { // Google answers 400 to minimal
			t.Fatalf("thinkingLevel=(%q, %v), want (\"low\", true)", got, ok)
		}
		if strings.Contains(rec.Header().Get("x-agentcc-translation-drops"), "thinking_unsupported") {
			t.Fatalf("unexpected thinking_unsupported drop: %q", rec.Header().Get("x-agentcc-translation-drops"))
		}
	})

	t.Run("does not inject thinkingLevel when caller sent neither", func(t *testing.T) {
		srv, upstream := newGemini4ThinkingServer(t)
		reqBody := `{"model":"gemini-4-hydrogen","max_tokens":64,"messages":[{"role":"user","content":"hi"}]}`
		rec := httptest.NewRecorder()
		req := httptest.NewRequest(http.MethodPost, "/v1/messages", bytes.NewBufferString(reqBody))
		req.Header.Set("Content-Type", "application/json")
		srv.router.ServeHTTP(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
		}
		if got, ok := thinkingLevelFromGeminiBody(upstream.lastBody(t)); ok {
			t.Fatalf("unexpected thinkingLevel injected: %q", got)
		}
	})

	t.Run("gemini-3 target forwards effort low without summaries and drops high", func(t *testing.T) {
		srv, upstream := newGemini4ThinkingServer(t)
		reqBody := `{"model":"gemini-3.8-flash","max_tokens":64,"thinking":{"type":"enabled","budget_tokens":4096},"output_config":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`
		rec := httptest.NewRecorder()
		req := httptest.NewRequest(http.MethodPost, "/v1/messages", bytes.NewBufferString(reqBody))
		req.Header.Set("Content-Type", "application/json")
		srv.router.ServeHTTP(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
		}
		last := upstream.lastBody(t)
		got, ok := thinkingLevelFromGeminiBody(last)
		if !ok || got != "low" {
			t.Fatalf("gemini-3.8-flash effort=low should receive thinkingLevel low, got (%q, %v)", got, ok)
		}
		gc := last["generationConfig"].(map[string]any)
		tc := gc["thinkingConfig"].(map[string]any)
		if inc, present := tc["includeThoughts"]; present && inc == true {
			t.Fatalf("gemini-3.8-flash should not request thought summaries, got %v", tc)
		}
		if !strings.Contains(rec.Header().Get("x-agentcc-translation-drops"), "thinking_unsupported") {
			t.Fatalf("expected thinking_unsupported drop for gemini-3 target when thinking sent, got %q", rec.Header().Get("x-agentcc-translation-drops"))
		}

		highBody := `{"model":"gemini-3.8-flash","max_tokens":64,"thinking":{"type":"enabled","budget_tokens":4096},"output_config":{"effort":"high"},"messages":[{"role":"user","content":"hi"}]}`
		recHigh := httptest.NewRecorder()
		reqHigh := httptest.NewRequest(http.MethodPost, "/v1/messages", bytes.NewBufferString(highBody))
		reqHigh.Header.Set("Content-Type", "application/json")
		srv.router.ServeHTTP(recHigh, reqHigh)
		if recHigh.Code != http.StatusOK {
			t.Fatalf("status=%d body=%s", recHigh.Code, recHigh.Body.String())
		}
		if got, ok := thinkingLevelFromGeminiBody(upstream.lastBody(t)); ok {
			t.Fatalf("gemini-3.8-flash effort=high should not receive thinkingLevel, got %q", got)
		}
		if !strings.Contains(recHigh.Header().Get("x-agentcc-translation-drops"), "thinking_unsupported") {
			t.Fatalf("expected thinking_unsupported drop for gemini-3 effort=high, got %q", recHigh.Header().Get("x-agentcc-translation-drops"))
		}
	})
}
