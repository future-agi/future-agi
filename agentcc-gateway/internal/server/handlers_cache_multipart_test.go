package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestWriteGenAIShortCircuit_StreamUsesSSEAndPreservesMultipartText(t *testing.T) {
	h := &Handlers{}
	rc := models.AcquireRequestContext()
	defer rc.Release()

	rc.IsStream = true
	rc.Flags.CacheHit = true
	rc.Metadata["cache_status"] = "hit_exact"
	rc.Response = &models.ChatCompletionResponse{
		ID:    "chatcmpl-cached-1",
		Model: "mistral-large-4-0",
		Choices: []models.Choice{{
			Index: 0,
			Message: models.Message{
				Role: "assistant",
				Content: json.RawMessage(`[
					{"type":"thinking","thinking":[{"type":"text","text":"Checking."}]},
					{"type":"text","text":"Cached answer text."}
				]`),
			},
			FinishReason: "stop",
		}},
	}

	rec := httptest.NewRecorder()
	h.writeGenAIShortCircuit(rec, rc)

	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	if ct := rec.Header().Get("Content-Type"); ct != "text/event-stream" {
		t.Fatalf("Content-Type = %q, want text/event-stream", ct)
	}
	body := rec.Body.String()
	if !strings.HasPrefix(body, "data: ") || !strings.HasSuffix(body, "\n\n") {
		t.Fatalf("expected SSE data frame, got %q", body)
	}
	payload := strings.TrimSpace(strings.TrimPrefix(body, "data: "))
	var resp struct {
		Candidates []struct {
			Content struct {
				Parts []struct {
					Thought bool   `json:"thought"`
					Text    string `json:"text"`
				} `json:"parts"`
			} `json:"content"`
		} `json:"candidates"`
	}
	if err := json.Unmarshal([]byte(payload), &resp); err != nil {
		t.Fatalf("unmarshal SSE payload: %v (payload=%s)", err, payload)
	}
	if len(resp.Candidates) != 1 {
		t.Fatalf("candidates = %d, want 1", len(resp.Candidates))
	}
	var gotText string
	for _, p := range resp.Candidates[0].Content.Parts {
		if !p.Thought {
			gotText += p.Text
		}
	}
	if gotText != "Cached answer text." {
		t.Fatalf("visible text = %q, want %q (raw=%s)", gotText, "Cached answer text.", payload)
	}
}

func TestWriteGenAIShortCircuit_NonStreamPreservesMultipartCachedText(t *testing.T) {
	h := &Handlers{}
	rc := models.AcquireRequestContext()
	defer rc.Release()

	rc.IsStream = false
	rc.Flags.CacheHit = true
	rc.Response = &models.ChatCompletionResponse{
		ID:    "chatcmpl-cached-2",
		Model: "gpt-4o-mini",
		Choices: []models.Choice{{
			Index: 0,
			Message: models.Message{
				Role: "assistant",
				Content: json.RawMessage(`[
					{"type":"text","text":"Part A. "},
					{"type":"reference","reference_ids":[1]},
					{"type":"text","text":"Part B."}
				]`),
			},
			FinishReason: "stop",
		}},
	}

	rec := httptest.NewRecorder()
	h.writeGenAIShortCircuit(rec, rc)

	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	if ct := rec.Header().Get("Content-Type"); ct != "application/json" {
		t.Fatalf("Content-Type = %q, want application/json", ct)
	}
	if !strings.Contains(rec.Body.String(), "Part A. Part B.") {
		t.Fatalf("expected combined multipart text in Gemini JSON response, got %s", rec.Body.String())
	}
}

func TestAnthropicMessages_Gemini4ToGemini3FallbackAndCacheHitKeepsThinkingUnsupported(t *testing.T) {
	up := newGemini3TestUpstream(t, func(model string, _ int) bool {
		return strings.Contains(model, "gemini-4")
	})

	off := false
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name:     "cache-thinking-key",
		Key:      cacheScopeKeyA,
		KeyType:  "internal",
		Metadata: map[string]string{"org_id": cacheScopeOrgA},
	}}
	cfg.Providers = map[string]config.ProviderConfig{
		"vertex": {
			BaseURL:      up.srv.URL,
			APIKey:       "test-key",
			APIFormat:    "gemini",
			Models:       []string{"gemini-4-hydrogen", "gemini-3.8-flash"},
			AutoDiscover: &off,
		},
	}
	cfg.Routing.DefaultStrategy = "round-robin"
	cfg.Routing.Failover = config.FailoverConfig{
		Enabled:       true,
		MaxAttempts:   2,
		OnStatusCodes: []int{503},
	}
	cfg.Routing.ModelFallbacks = map[string][]string{
		"gemini-4-hydrogen": {"gemini-3.8-flash"},
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	tenants := tenant.NewStore()
	tenants.Set(cacheScopeOrgA, &tenant.OrgConfig{Cache: &tenant.CacheConfig{Enabled: true}})
	keys := auth.NewKeyStore(cfg.Auth)
	cp := cacheplugin.NewFromStore(cache.NewStore(100), time.Minute)
	srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keys, true), cp), keys, nil, nil, nil, testModelDBPtr(), tenants, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)

	hdr := map[string]string{"x-api-key": cacheScopeKeyA}
	body := `{"model":"gemini-4-hydrogen","max_tokens":64,"thinking":{"type":"enabled","budget_tokens":2048},"messages":[{"role":"user","content":"Say hello"}]}`

	// First request: primary gemini-4 fails 503 -> falls back to gemini-3.8-flash.
	rec1 := g3PostMessages(srv, body, hdr)
	if rec1.Code != http.StatusOK {
		t.Fatalf("miss status = %d, body = %s", rec1.Code, rec1.Body.String())
	}
	if got := rec1.Header().Get("x-agentcc-translation-drops"); !strings.Contains(got, "thinking_unsupported") {
		t.Fatalf("miss x-agentcc-translation-drops = %q, want thinking_unsupported", got)
	}

	// Second identical request: served from exact cache, must preserve thinking_unsupported.
	rec2 := g3PostMessages(srv, body, hdr)
	if rec2.Code != http.StatusOK {
		t.Fatalf("hit status = %d, body = %s", rec2.Code, rec2.Body.String())
	}
	if got := rec2.Header().Get("x-agentcc-cache"); !strings.HasPrefix(got, "hit") {
		t.Fatalf("second request x-agentcc-cache = %q, want hit*", got)
	}
	if got := rec2.Header().Get("x-agentcc-translation-drops"); !strings.Contains(got, "thinking_unsupported") {
		t.Fatalf("cache hit x-agentcc-translation-drops = %q, want thinking_unsupported preserved", got)
	}
}
