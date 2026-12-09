package server

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
	toolpolicyplugin "github.com/futureagi/agentcc-gateway/internal/plugins/toolpolicy"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func newToolPolicyCacheGateway(t *testing.T, defaultAction string) (*Server, *atomic.Int64, *atomic.Value) {
	t.Helper()
	var calls atomic.Int64
	var sent atomic.Value
	sent.Store("")

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/chat/completions" {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		var body bytes.Buffer
		_, _ = body.ReadFrom(r.Body)
		sent.Store(body.String())
		n := calls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"id": fmt.Sprintf("chatcmpl-tp-%d", n), "object": "chat.completion", "created": 1700000000, "model": "gpt-4o",
			"choices": []any{map[string]any{"index": 0, "finish_reason": "stop",
				"message": map[string]string{"role": "assistant", "content": fmt.Sprintf("answer-%d", n)}}},
			"usage": map[string]int{"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
		})
	}))
	t.Cleanup(upstream.Close)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Name: "key-a", Key: "sk-agentcc-tp-key-a", Owner: "o", KeyType: "internal", Metadata: map[string]string{"org_id": "org-tp-cache"}},
		{Name: "key-b", Key: "sk-agentcc-tp-key-b", Owner: "o", KeyType: "internal", DeniedTools: []string{"get_weather"}, Metadata: map[string]string{"org_id": "org-tp-cache"}},
	}
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: upstream.URL, APIKey: "dummy", APIFormat: "openai", Models: []string{"gpt-4o"}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}

	tenants := tenant.NewStore()
	tenants.Set("org-tp-cache", &tenant.OrgConfig{Cache: &tenant.CacheConfig{Enabled: true}})
	ks := auth.NewKeyStore(cfg.Auth)
	tp := toolpolicyplugin.New(config.ToolPolicyConfig{Enabled: true, DefaultAction: defaultAction}, tenants)
	cp := cacheplugin.NewFromStore(cache.NewStore(1000), 5*time.Minute)
	bp := budgetplugin.New(nil, nil, false, tenants)
	engine := pipeline.NewEngine(authplugin.New(ks, true), tp, cp, bp)

	srv := New(cfg, "", registry, engine, ks, nil, nil, nil, testModelDBPtr(), tenants, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv, &calls, &sent
}

func sendToolChat(t *testing.T, srv *Server, key string, toolNames []string, extraHeaders map[string]string) *httptest.ResponseRecorder {
	t.Helper()
	tools := make([]map[string]any, 0, len(toolNames))
	for _, name := range toolNames {
		tools = append(tools, map[string]any{
			"type": "function",
			"function": map[string]any{
				"name":        name,
				"description": "tool " + name,
				"parameters":  map[string]any{"type": "object", "properties": map[string]any{}},
			},
		})
	}
	payload, _ := json.Marshal(map[string]any{
		"model":    "gpt-4o",
		"messages": []map[string]string{{"role": "user", "content": "check weather"}},
		"tools":    tools,
	})
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(payload))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+key)
	for k, v := range extraHeaders {
		req.Header.Set(k, v)
	}
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	return w
}

func TestToolPolicyRunsBeforeCacheRejectAndCustomKey(t *testing.T) {
	srv, calls, _ := newToolPolicyCacheGateway(t, "reject")

	// Key A warms the org response cache with tools=[get_weather].
	wA := sendToolChat(t, srv, "sk-agentcc-tp-key-a", []string{"get_weather"}, nil)
	if wA.Code != http.StatusOK {
		t.Fatalf("key A status = %d, want 200; body=%s", wA.Code, wA.Body.String())
	}
	if calls.Load() != 1 {
		t.Fatalf("provider calls = %d, want 1", calls.Load())
	}

	// Key B denies get_weather: must get 403 before cache HIT, without calling upstream.
	wB := sendToolChat(t, srv, "sk-agentcc-tp-key-b", []string{"get_weather"}, nil)
	if wB.Code != http.StatusForbidden {
		t.Fatalf("key B status = %d (cache=%q), want 403; body=%s", wB.Code, wB.Header().Get("X-Agentcc-Cache-Status"), wB.Body.String())
	}
	if !strings.Contains(wB.Body.String(), "not allowed for this API key") {
		t.Fatalf("key B body = %q, want per-key tool denial", wB.Body.String())
	}
	if calls.Load() != 1 {
		t.Fatalf("provider calls after key B refusal = %d, want 1", calls.Load())
	}

	// Caller-chosen x-agentcc-cache-key also cannot bypass per-key tool denial.
	customHdr := map[string]string{"x-agentcc-cache-key": "shared-weather-slot"}
	wA2 := sendToolChat(t, srv, "sk-agentcc-tp-key-a", []string{"get_weather"}, customHdr)
	if wA2.Code != http.StatusOK {
		t.Fatalf("key A custom-key status = %d, want 200; body=%s", wA2.Code, wA2.Body.String())
	}
	wB2 := sendToolChat(t, srv, "sk-agentcc-tp-key-b", []string{"get_weather"}, customHdr)
	if wB2.Code != http.StatusForbidden {
		t.Fatalf("key B custom-key status = %d, want 403; body=%s", wB2.Code, wB2.Body.String())
	}
}

func TestToolPolicyRunsBeforeCacheStripMode(t *testing.T) {
	srv, calls, sent := newToolPolicyCacheGateway(t, "strip")

	wA := sendToolChat(t, srv, "sk-agentcc-tp-key-a", []string{"get_weather", "get_time"}, nil)
	if wA.Code != http.StatusOK {
		t.Fatalf("key A status = %d, want 200; body=%s", wA.Code, wA.Body.String())
	}
	if calls.Load() != 1 {
		t.Fatalf("provider calls = %d, want 1", calls.Load())
	}

	// Key B strips get_weather before cache key is computed, so it misses key A's
	// entry and forwards only get_time upstream.
	wB := sendToolChat(t, srv, "sk-agentcc-tp-key-b", []string{"get_weather", "get_time"}, nil)
	if wB.Code != http.StatusOK {
		t.Fatalf("key B strip status = %d, want 200; body=%s", wB.Code, wB.Body.String())
	}
	if wB.Header().Get("X-Agentcc-Cache-Status") == "HIT" {
		t.Fatalf("key B unexpectedly got cache HIT after tool strip")
	}
	if calls.Load() != 2 {
		t.Fatalf("provider calls = %d, want 2", calls.Load())
	}
	lastBody, _ := sent.Load().(string)
	if strings.Contains(lastBody, "get_weather") {
		t.Fatalf("upstream body still contained stripped tool get_weather: %s", lastBody)
	}
	if !strings.Contains(lastBody, "get_time") {
		t.Fatalf("upstream body missing allowed tool get_time: %s", lastBody)
	}
}

func TestPipelinePriorityOrderGuardrailsToolPolicyCacheBudget(t *testing.T) {
	gr := guardrails.NewPlugin(nil, nil, nil, nil, nil)
	tp := toolpolicyplugin.New(config.ToolPolicyConfig{Enabled: true}, nil)
	cp := cacheplugin.NewFromStore(cache.NewStore(10), time.Minute)
	bp := budgetplugin.New(nil, nil, false, nil)

	if !(gr.Priority() < tp.Priority() && tp.Priority() < cp.Priority() && cp.Priority() < bp.Priority()) {
		t.Fatalf("unexpected priority order: guardrails=%d toolpolicy=%d cache=%d budget=%d",
			gr.Priority(), tp.Priority(), cp.Priority(), bp.Priority())
	}
}
