package server

import (
	"bufio"
	"bytes"
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/realtime"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

func TestResponsesUsage_CachedAndReasoningTokensExactPricing(t *testing.T) {
	body := []byte(`{
		"id": "resp_cached_1",
		"object": "response",
		"model": "gpt-5-2026",
		"status": "completed",
		"output": [{"type":"message","content":[{"type":"output_text","text":"done"}]}],
		"usage": {
			"input_tokens": 1000,
			"input_tokens_details": {"cached_tokens": 800},
			"output_tokens": 500,
			"output_tokens_details": {"reasoning_tokens": 300}
		}
	}`)

	model, usage := responsesUsage(body)
	if model != "gpt-5-2026" {
		t.Fatalf("model = %q, want gpt-5-2026", model)
	}
	if usage == nil {
		t.Fatal("usage is nil")
	}
	if usage.PromptTokens != 1000 || usage.CompletionTokens != 500 || usage.TotalTokens != 1500 {
		t.Fatalf("counts = (%d, %d, %d), want (1000, 500, 1500)", usage.PromptTokens, usage.CompletionTokens, usage.TotalTokens)
	}
	if usage.PromptDetails.CachedTokens != 800 {
		t.Fatalf("CachedTokens = %d, want 800", usage.PromptDetails.CachedTokens)
	}
	if usage.CompletionDetails.ReasoningTokens != 300 {
		t.Fatalf("ReasoningTokens = %d, want 300", usage.CompletionDetails.ReasoningTokens)
	}

	// Verify exact cost calculation has zero billing drift on cached & reasoning tokens:
	// uncached input: 200 * $10/1M = $0.002000 (2000 micros)
	// cached input:   800 * $1/1M  = $0.000800 (800 micros)
	// output:         200 * $20/1M = $0.004000 (4000 micros)
	// reasoning:      300 * $40/1M = $0.012000 (12000 micros)
	// total = 18800 micros ($0.018800).
	card := models.PriceCard{
		Prompt:     10.0 / 1_000_000,
		CacheRead:  1.0 / 1_000_000,
		Completion: 20.0 / 1_000_000,
		Reasoning:  40.0 / 1_000_000,
		Source:     models.PriceSourceCatalog,
	}
	upstreamMicros, billedMicros, _, _, ok := cost.PriceAttempt(nil, usage, card, 0, 0)
	if !ok || upstreamMicros != 18800 || billedMicros != 18800 {
		t.Fatalf("PriceAttempt = (upstream=%d, billed=%d, ok=%v), want (18800, 18800, true)", upstreamMicros, billedMicros, ok)
	}

	// Verify the same details survive streamed response.completed and interleaved : keep-alive comments.
	var compactBody bytes.Buffer
	if err := json.Compact(&compactBody, body); err != nil {
		t.Fatalf("json.Compact: %v", err)
	}
	stream := ": keep-alive\n\n" +
		"event: response.created\n" +
		`data: {"type":"response.created","response":{"id":"resp_s1","status":"in_progress","model":"gpt-5-2026"}}` + "\n\n" +
		": keep-alive\n\n" +
		"event: response.output_text.delta\n" +
		`data: {"type":"response.output_text.delta","delta":"hello"}` + "\n\n" +
		"event: response.completed\n" +
		`data: {"type":"response.completed","response":` + compactBody.String() + `}` + "\n\n"

	var su responsesStreamUsage
	su.Write([]byte(stream))
	rc := &models.RequestContext{Metadata: map[string]string{}}
	if !su.applyTo(rc) {
		t.Fatal("streamed applyTo returned false")
	}
	if rc.Response.Usage.PromptDetails.CachedTokens != 800 || rc.Response.Usage.CompletionDetails.ReasoningTokens != 300 {
		t.Fatalf("streamed usage details = (cached=%d, reasoning=%d), want (800, 300)",
			rc.Response.Usage.PromptDetails.CachedTokens, rc.Response.Usage.CompletionDetails.ReasoningTokens)
	}

	// Verify SSEWriter.WriteKeepAlive emits well-formed comment frame.
	rec := httptest.NewRecorder()
	sw := streaming.NewSSEWriter(rec, streaming.Stream{})
	sw.WriteHeaders()
	if err := sw.WriteKeepAlive(); err != nil {
		t.Fatalf("WriteKeepAlive: %v", err)
	}
	if got := rec.Body.String(); got != ": keep-alive\n\n" {
		t.Fatalf("WriteKeepAlive body = %q, want %q", got, ": keep-alive\n\n")
	}
}

func TestResponses_StickyPromptCacheKeyAndAutomaticFailover(t *testing.T) {
	var p1Down atomic.Bool
	var p1Hits, p2Hits atomic.Int32

	makeUpstream := func(name string, hits *atomic.Int32, down *atomic.Bool) *httptest.Server {
		return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Method == http.MethodGet && r.URL.Path == "/v1/models" {
				w.Header().Set("Content-Type", "application/json")
				fmt.Fprint(w, `{"data":[]}`)
				return
			}
			hits.Add(1)
			if down != nil && down.Load() {
				w.Header().Set("Retry-After", "1")
				w.WriteHeader(http.StatusServiceUnavailable)
				fmt.Fprint(w, `{"error":{"message":"overloaded","type":"server_error","code":"overloaded"}}`)
				return
			}
			w.Header().Set("Content-Type", "application/json")
			fmt.Fprintf(w, `{"id":"resp_%s_%d","object":"response","model":"gpt-5","status":"completed","output":[{"type":"message","content":[{"type":"output_text","text":"from %s"}]}],"usage":{"input_tokens":100,"input_tokens_details":{"cached_tokens":80},"output_tokens":20,"output_tokens_details":{"reasoning_tokens":10},"total_tokens":120}}`, name, hits.Load(), name)
		}))
	}

	up1 := makeUpstream("p1", &p1Hits, &p1Down)
	defer up1.Close()
	up2 := makeUpstream("p2", &p2Hits, nil)
	defer up2.Close()

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = false
	cfg.Providers["p1"] = config.ProviderConfig{
		BaseURL: up1.URL, APIKey: "k1", APIFormat: "openai", Models: []string{"gpt-5"},
	}
	cfg.Providers["p2"] = config.ProviderConfig{
		BaseURL: up2.URL, APIKey: "k2", APIFormat: "openai", Models: []string{"gpt-5"},
	}
	cfg.Routing.DefaultStrategy = "round-robin"
	cfg.Routing.Failover = config.FailoverConfig{
		Enabled:       true,
		MaxAttempts:   2,
		OnStatusCodes: []int{429, 500, 502, 503, 504},
	}
	cfg.Routing.CircuitBreaker = config.CircuitBreakerConfig{
		Enabled:          true,
		FailureThreshold: 1,
		SuccessThreshold: 1,
		Cooldown:         time.Minute,
	}

	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	srv := New(cfg, "", reg, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)

	post := func(cacheKey string) *httptest.ResponseRecorder {
		payload := fmt.Sprintf(`{"model":"gpt-5","input":"hi","prompt_cache_key":%q}`, cacheKey)
		req := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(payload))
		req.Header.Set("Content-Type", "application/json")
		rec := httptest.NewRecorder()
		srv.router.ServeHTTP(rec, req)
		return rec
	}

	// First request establishes sticky pin; next 4 must stick to the exact same provider despite round-robin.
	rec0 := post("session-sticky-42")
	if rec0.Code != http.StatusOK {
		t.Fatalf("first request status = %d, body = %s", rec0.Code, rec0.Body.String())
	}
	pinned := rec0.Header().Get("x-agentcc-provider")
	if pinned != "p1" && pinned != "p2" {
		t.Fatalf("unexpected initial provider %q", pinned)
	}
	if aff := rec0.Header().Get("x-agentcc-prompt-cache-affinity"); aff != pinned {
		t.Fatalf("x-agentcc-prompt-cache-affinity = %q, want %q", aff, pinned)
	}
	for i := 0; i < 4; i++ {
		rec := post("session-sticky-42")
		if rec.Code != http.StatusOK {
			t.Fatalf("sticky call %d failed: %d %s", i, rec.Code, rec.Body.String())
		}
		if got := rec.Header().Get("x-agentcc-provider"); got != pinned {
			t.Fatalf("sticky call %d drifted from %q to %q", i, pinned, got)
		}
	}

	// Ensure p1 is pinned (if p2 won first, pin p1 with another key or bring down whichever is pinned).
	if pinned == "p1" {
		p1Down.Store(true)
		recFailover := post("session-sticky-42")
		if recFailover.Code != http.StatusOK {
			t.Fatalf("failover call status = %d, body = %s", recFailover.Code, recFailover.Body.String())
		}
		if got := recFailover.Header().Get("x-agentcc-provider"); got != "p2" {
			t.Fatalf("failover provider = %q, want p2", got)
		}
		if recFailover.Header().Get("x-agentcc-fallback-used") != "true" {
			t.Fatalf("expected x-agentcc-fallback-used=true on failover")
		}
		// Subsequent call stays pinned to p2 and skips p1's open circuit.
		p1Before := p1Hits.Load()
		recAfter := post("session-sticky-42")
		if recAfter.Code != http.StatusOK || recAfter.Header().Get("x-agentcc-provider") != "p2" {
			t.Fatalf("post-failover sticky call = (%d, %q), want (200, p2)", recAfter.Code, recAfter.Header().Get("x-agentcc-provider"))
		}
		if p1Hits.Load() != p1Before {
			t.Fatalf("p1 was called despite open circuit and updated sticky pin")
		}
	}
}

func TestResponsesStream_ClientDisconnectCancelsUpstreamImmediately(t *testing.T) {
	upstreamCancelled := make(chan struct{}, 1)
	firstSent := make(chan struct{}, 1)

	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet && r.URL.Path == "/v1/models" {
			w.Header().Set("Content-Type", "application/json")
			fmt.Fprint(w, `{"data":[]}`)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		flusher := w.(http.Flusher)
		fmt.Fprint(w, ": keep-alive\n\n")
		fmt.Fprint(w, "event: response.created\ndata: {\"type\":\"response.created\",\"response\":{\"id\":\"resp_abort\",\"model\":\"gpt-5\",\"status\":\"in_progress\"}}\n\n")
		fmt.Fprint(w, "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"first\"}\n\n")
		flusher.Flush()
		select {
		case firstSent <- struct{}{}:
		default:
		}
		// Block until gateway cancels the upstream request context.
		select {
		case <-r.Context().Done():
			select {
			case upstreamCancelled <- struct{}{}:
			default:
			}
		case <-time.After(5 * time.Second):
		}
	}))
	defer up.Close()

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = false
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL: up.URL, APIKey: "k1", APIFormat: "openai", Models: []string{"gpt-5"},
	}
	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	srv := New(cfg, "", reg, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)

	ts := httptest.NewServer(srv.router)
	defer ts.Close()

	ctx, cancel := context.WithCancel(context.Background())
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, ts.URL+"/v1/responses", bytes.NewBufferString(`{"model":"gpt-5","input":"stream me","stream":true}`))
	if err != nil {
		t.Fatalf("NewRequest: %v", err)
	}
	req.Header.Set("Content-Type", "application/json")

	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("Do: %v", err)
	}
	if resp.StatusCode != http.StatusOK {
		body, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		t.Fatalf("status = %d, body = %s", resp.StatusCode, string(body))
	}

	// Read until we receive the first delta frame (plus keep-alive).
	reader := bufio.NewReader(resp.Body)
	gotKeepAlive := false
	gotDelta := false
	for !gotDelta {
		line, err := reader.ReadString('\n')
		if err != nil {
			t.Fatalf("ReadString before delta: %v", err)
		}
		if strings.HasPrefix(line, ": keep-alive") {
			gotKeepAlive = true
		}
		if strings.Contains(line, `"delta":"first"`) {
			gotDelta = true
		}
	}
	if !gotKeepAlive {
		t.Fatal("expected : keep-alive SSE comment to be forwarded intact")
	}

	// Client disconnects mid-stream.
	cancel()
	resp.Body.Close()

	select {
	case <-upstreamCancelled:
	case <-time.After(2 * time.Second):
		t.Fatal("upstream SSE request was NOT cancelled after client mid-stream disconnect")
	}
}

func TestServerShutdown_DrainsActiveRealtimeSessions(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = false
	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	srv := New(cfg, "", reg, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)

	sess := realtime.NewSession("rt-shutdown-1", "req-1", "org-1", "gpt-realtime", "openai", nil, nil)
	srv.realtimeTracker.Register(sess)

	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	if err := srv.Shutdown(ctx); err != nil {
		t.Fatalf("Shutdown: %v", err)
	}
	if !sess.IsClosed() {
		t.Fatal("active realtime session was not closed during Server.Shutdown")
	}
	if sess.CloseReason != "server_shutdown" {
		t.Fatalf("CloseReason = %q, want server_shutdown", sess.CloseReason)
	}
}

// Failover does not send a background request to a target that would run it
// synchronously. The answer is the error of the provider that was tried, a 503
// when the one that takes background requests could not be tried, and a 400
// when the model has none.
func TestResponses_BackgroundFailoverSkipsATargetWithoutBackground(t *testing.T) {
	for name, tc := range map[string]struct {
		first                 string // the provider of the target that is picked first
		primaryFormat         string
		primaryStatus         int
		primaryOpen, noOthers bool
		status                int
		want                  string
		primaryCalled         bool
	}{
		"primary fails":          {first: "primary", primaryStatus: 503, want: `"code":"provider_503"`, primaryCalled: true},
		"unsupported is first":   {first: "openrouter", primaryStatus: 200, status: 200, want: `"background":true`, primaryCalled: true},
		"primary circuit open":   {first: "primary", primaryStatus: 200, primaryOpen: true, status: 503, want: "support background=true on /v1/responses are unavailable"},
		"other has no Responses": {first: "openrouter", primaryFormat: "anthropic", primaryStatus: 200, status: 400, want: "background_not_supported"},
		"no target supports it":  {first: "openrouter", primaryStatus: 200, noOthers: true, status: 400, want: "background_not_supported"},
	} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s, stream %t", name, stream), func(t *testing.T) {
				var primaryHits, backupHits atomic.Int32
				upstream := func(hits *atomic.Int32, status int, background bool) string {
					srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
						if r.Method == http.MethodPost {
							hits.Add(1)
						}
						response := fmt.Sprintf(`{"id":"resp_1","object":"response","status":"queued","background":%t,"output":[]}`, background)
						w.Header().Set("Content-Type", "application/json")
						switch {
						case status != http.StatusOK:
							w.WriteHeader(status)
							fmt.Fprint(w, `{"error":{"message":"overloaded","type":"server_error"}}`)
						case stream && r.Method == http.MethodPost:
							w.Header().Set("Content-Type", "text/event-stream")
							fmt.Fprintf(w, "event: response.queued\ndata: {\"type\":\"response.queued\",\"response\":%s}\n\n", response)
						default:
							fmt.Fprint(w, response)
						}
					}))
					t.Cleanup(srv.Close)
					return srv.URL
				}
				cfg := config.DefaultConfig()
				cfg.Auth.Enabled = false
				cfg.Providers["primary"] = config.ProviderConfig{
					BaseURL: upstream(&primaryHits, tc.primaryStatus, true),
					APIKey:  "k1", APIFormat: cmp.Or(tc.primaryFormat, "openai"), Models: []string{"gpt-5"},
				}
				cfg.Providers["openrouter"] = config.ProviderConfig{
					BaseURL: upstream(&backupHits, http.StatusOK, false),
					APIKey:  "k2", APIFormat: "openai", Models: []string{"gpt-5"},
				}
				second := map[string]string{"primary": "openrouter", "openrouter": "primary"}[tc.first]
				if tc.noOthers {
					second = tc.first
				}
				cfg.Routing.DefaultStrategy = "weighted"
				cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"gpt-5": {
					{Provider: tc.first, Weight: 1000000}, {Provider: second, Weight: 1},
				}}
				cfg.Routing.Failover.Enabled = true
				cfg.Routing.Failover.MaxAttempts = 2
				cfg.Routing.CircuitBreaker.Enabled = true
				registry, err := providers.NewRegistry(cfg)
				if err != nil {
					t.Fatal(err)
				}
				t.Cleanup(func() { registry.Close() })
				srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
				releaseTestServer(t, srv)
				srv.ready.Store(true)
				if tc.primaryOpen {
					cb := srv.handlers.healthMonitor.CircuitBreakerRegistry().Get(routing.BreakerKey("primary", "gpt-5", ""))
					for range 20 {
						cb.RecordFailure(0, errors.New("the provider failed"))
					}
				}

				req := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(fmt.Sprintf(`{"model":"gpt-5","input":"hi","background":true,"stream":%t}`, stream)))
				req.Header.Set("Content-Type", "application/json")
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, req)
				if (primaryHits.Load() > 0) != tc.primaryCalled || backupHits.Load() != 0 {
					t.Errorf("primary called %d times, openrouter %d; want openrouter never", primaryHits.Load(), backupHits.Load())
				}
				if (tc.status != 0 && w.Code != tc.status) || !strings.Contains(w.Body.String(), tc.want) {
					t.Errorf("answer = %d %s, want %d with %s", w.Code, w.Body.String(), tc.status, tc.want)
				}
			})
		}
	}
}
