package server

import (
	"context"
	"encoding/hex"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	commonpb "go.opentelemetry.io/proto/otlp/common/v1"
	tracepb "go.opentelemetry.io/proto/otlp/trace/v1"
	"google.golang.org/protobuf/proto"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	ipaclplugin "github.com/futureagi/agentcc-gateway/internal/plugins/ipacl"
	otelplugin "github.com/futureagi/agentcc-gateway/internal/plugins/otel"
	rbacplugin "github.com/futureagi/agentcc-gateway/internal/plugins/rbac"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/rbac"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type otlpCaptureCollector struct {
	srv   *httptest.Server
	mu    sync.Mutex
	spans []*tracepb.Span
}

func newOTLPCaptureCollector(t *testing.T) *otlpCaptureCollector {
	t.Helper()
	c := &otlpCaptureCollector{}
	c.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, err := io.ReadAll(r.Body)
		if err != nil {
			t.Errorf("read otlp body: %v", err)
			w.WriteHeader(http.StatusInternalServerError)
			return
		}
		var td tracepb.TracesData
		if err := proto.Unmarshal(body, &td); err != nil {
			t.Errorf("unmarshal otlp TracesData: %v", err)
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		c.mu.Lock()
		for _, rs := range td.ResourceSpans {
			for _, ss := range rs.ScopeSpans {
				c.spans = append(c.spans, ss.Spans...)
			}
		}
		c.mu.Unlock()
		w.WriteHeader(http.StatusOK)
	}))
	t.Cleanup(c.srv.Close)
	return c
}

func (c *otlpCaptureCollector) allSpans() []*tracepb.Span {
	c.mu.Lock()
	defer c.mu.Unlock()
	out := make([]*tracepb.Span, len(c.spans))
	copy(out, c.spans)
	return out
}

func spanAttr(attrs []*commonpb.KeyValue, key string) *commonpb.AnyValue {
	for _, kv := range attrs {
		if kv.Key == key {
			return kv.Value
		}
	}
	return nil
}

type otelCacheTraceHarness struct {
	gateway       *httptest.Server
	collector     *otlpCaptureCollector
	otelPlugin    *otelplugin.Plugin
	upstreamCalls *atomic.Int32
}

func newOTelCacheTraceHarness(t *testing.T, ipACL config.IPACLConfig) *otelCacheTraceHarness {
	t.Helper()

	var upstreamCalls atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// The registry's background connectivity check GETs /v1/models; only
		// chat completions count as upstream model calls.
		if r.Method != http.MethodPost || !strings.HasSuffix(r.URL.Path, "/chat/completions") {
			http.NotFound(w, r)
			return
		}
		upstreamCalls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"id":"chatcmpl-otel-cache","object":"chat.completion","model":"gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":"cached hello"},"finish_reason":"stop"}],"usage":{"prompt_tokens":100,"completion_tokens":50,"total_tokens":150}}`)
	}))
	t.Cleanup(upstream.Close)

	collector := newOTLPCaptureCollector(t)

	cfg := config.DefaultConfig()
	cfg.Providers = map[string]config.ProviderConfig{
		"openai": {
			BaseURL:   upstream.URL,
			APIFormat: "openai",
			APIKey:    "synthetic-openai-key",
			Models:    []string{"gpt-4o"},
		},
	}
	cfg.IPACL = ipACL
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name:    "otel-cache-allowed",
			Key:     "synthetic-otel-cache-allowed",
			KeyType: "internal",
			Metadata: map[string]string{
				"org_id": "org-otel-cache",
				"role":   "member",
			},
		},
		{
			Name:    "otel-cache-forbidden",
			Key:     "synthetic-otel-cache-forbidden",
			KeyType: "internal",
			Metadata: map[string]string{
				"org_id": "org-otel-cache",
				"role":   "denied",
			},
		},
	}
	cfg.RBAC = config.RBACConfig{
		Enabled:     true,
		DefaultRole: "denied",
		Roles: map[string]config.RBACRoleConfig{
			"member": {Permissions: []string{"models:*", "providers:*"}},
			"denied": {Permissions: []string{"models:other-model", "providers:openai"}},
		},
	}
	cfg.OTel = config.OTelConfig{
		Enabled:          true,
		ServiceName:      "agentcc-gateway-test",
		Exporter:         "otlp",
		Endpoint:         collector.srv.URL,
		SampleRate:       1.0,
		FlushInterval:    time.Hour,
		TracePropagation: true,
	}

	tenantStore := tenant.NewStore()
	tenantStore.Set("org-otel-cache", &tenant.OrgConfig{
		Cache: &tenant.CacheConfig{Enabled: true},
	})

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("providers.NewRegistry: %v", err)
	}
	keys := auth.NewKeyStore(cfg.Auth)
	rbacStore := rbac.NewStore(cfg.RBAC)
	modelDBPtr := testModelDBPtr()

	otelPlugin := otelplugin.New(cfg.OTel)
	t.Cleanup(otelPlugin.Close)

	plugins := []pipeline.Plugin{
		authplugin.New(keys, true),
		rbacplugin.New(rbacStore, true),
		cacheplugin.NewFromStore(cache.NewStore(128), time.Minute),
		costplugin.New(true, func() *modeldb.ModelDB { return modelDBPtr.Load() }, nil, nil),
		otelPlugin,
	}
	if ipACL.Enabled {
		plugins = append(plugins, ipaclplugin.New(ipACL, nil))
	}
	engine := pipeline.NewEngine(plugins...)

	srv := New(cfg, "", registry, engine, keys, nil, nil, nil, modelDBPtr, tenantStore, nil)
	srv.ready.Store(true)
	t.Cleanup(func() { _ = srv.Shutdown(context.Background()) })

	gateway := httptest.NewServer(srv.httpServer.Handler)
	t.Cleanup(gateway.Close)

	return &otelCacheTraceHarness{
		gateway:       gateway,
		collector:     collector,
		otelPlugin:    otelPlugin,
		upstreamCalls: &upstreamCalls,
	}
}

func postChatWithTraceparent(t *testing.T, gatewayURL, apiKey, traceparent, body string) (int, http.Header, string) {
	t.Helper()
	req, err := http.NewRequest(http.MethodPost, gatewayURL+"/v1/chat/completions", strings.NewReader(body))
	if err != nil {
		t.Fatalf("new request: %v", err)
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+apiKey)
	if traceparent != "" {
		req.Header.Set("traceparent", traceparent)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("POST /v1/chat/completions: %v", err)
	}
	raw, readErr := io.ReadAll(resp.Body)
	_ = resp.Body.Close()
	if readErr != nil {
		t.Fatalf("read response: %v", readErr)
	}
	return resp.StatusCode, resp.Header, string(raw)
}

func TestOTelTracesAuthorizedCacheHitsBeforeCacheLookup(t *testing.T) {
	h := newOTelCacheTraceHarness(t, config.IPACLConfig{})

	allowedKey := "synthetic-otel-cache-allowed"
	forbiddenKey := "synthetic-otel-cache-forbidden"
	invalidKey := "synthetic-otel-cache-invalid"
	body := `{"model":"gpt-4o","messages":[{"role":"user","content":"say hello"}]}`

	missTrace := "11111111111111111111111111111111"
	missParent := "aaaaaaaaaaaaaaaa"
	hitTrace := "22222222222222222222222222222222"
	hitParent := "bbbbbbbbbbbbbbbb"
	unauthTrace := "33333333333333333333333333333333"
	unauthParent := "cccccccccccccccc"
	forbidTrace := "44444444444444444444444444444444"
	forbidParent := "dddddddddddddddd"

	// 1. Authorized cache miss: calls upstream once and populates the exact cache.
	missStatus, missHdr, missBody := postChatWithTraceparent(t, h.gateway.URL, allowedKey, "00-"+missTrace+"-"+missParent+"-01", body)
	if missStatus != http.StatusOK {
		t.Fatalf("miss status = %d, want 200 (body=%s)", missStatus, missBody)
	}
	if got := missHdr.Get("x-agentcc-cache"); got != "miss" {
		t.Fatalf("miss x-agentcc-cache = %q, want miss", got)
	}
	if got := h.upstreamCalls.Load(); got != 1 {
		t.Fatalf("upstream calls after miss = %d, want 1", got)
	}
	missGatewayTraceID := missHdr.Get("x-agentcc-trace-id")
	if missGatewayTraceID == "" {
		t.Fatal("miss x-agentcc-trace-id header missing")
	}

	// 2. Identical authorized request hits the exact cache with a distinct traceparent.
	hitStatus, hitHdr, hitBody := postChatWithTraceparent(t, h.gateway.URL, allowedKey, "00-"+hitTrace+"-"+hitParent+"-01", body)
	if hitStatus != http.StatusOK {
		t.Fatalf("hit status = %d, want 200 (body=%s)", hitStatus, hitBody)
	}
	if got := hitHdr.Get("x-agentcc-cache"); got != "hit_exact" {
		t.Fatalf("hit x-agentcc-cache = %q, want hit_exact", got)
	}
	if got := h.upstreamCalls.Load(); got != 1 {
		t.Fatalf("upstream calls after cache hit = %d, want 1", got)
	}
	hitGatewayTraceID := hitHdr.Get("x-agentcc-trace-id")
	if hitGatewayTraceID == "" || hitGatewayTraceID == missGatewayTraceID {
		t.Fatalf("hit x-agentcc-trace-id = %q, want distinct non-empty ID (miss=%q)", hitGatewayTraceID, missGatewayTraceID)
	}

	// 3. Unauthenticated request (401) must create no trace span.
	unauthStatus, _, _ := postChatWithTraceparent(t, h.gateway.URL, invalidKey, "00-"+unauthTrace+"-"+unauthParent+"-01", body)
	if unauthStatus != http.StatusUnauthorized {
		t.Fatalf("invalid key status = %d, want 401", unauthStatus)
	}

	// 4. RBAC-forbidden request (403) must create no trace span.
	forbidStatus, _, _ := postChatWithTraceparent(t, h.gateway.URL, forbiddenKey, "00-"+forbidTrace+"-"+forbidParent+"-01", body)
	if forbidStatus != http.StatusForbidden {
		t.Fatalf("forbidden key status = %d, want 403", forbidStatus)
	}

	// Synchronously flush buffered OTLP spans to the collector before inspecting.
	h.otelPlugin.Close()

	spans := h.collector.allSpans()
	if len(spans) != 2 {
		t.Fatalf("exported OTLP spans = %d, want 2 (1 miss + 1 cache hit, 0 for 401/403)", len(spans))
	}

	byTrace := make(map[string]*tracepb.Span, len(spans))
	for _, s := range spans {
		byTrace[hex.EncodeToString(s.TraceId)] = s
	}
	if _, leaked := byTrace[unauthTrace]; leaked {
		t.Fatal("unauthenticated 401 request unexpectedly exported a trace span")
	}
	if _, leaked := byTrace[forbidTrace]; leaked {
		t.Fatal("RBAC-forbidden 403 request unexpectedly exported a trace span")
	}

	missSpan := byTrace[missTrace]
	if missSpan == nil {
		t.Fatalf("missing OTLP span for cache miss trace %s", missTrace)
	}
	if got := hex.EncodeToString(missSpan.ParentSpanId); got != missParent {
		t.Errorf("miss span parent = %q, want %q", got, missParent)
	}
	if v := spanAttr(missSpan.Attributes, "agentcc.trace_id"); v == nil || v.GetStringValue() != missGatewayTraceID {
		t.Errorf("miss agentcc.trace_id = %v, want %q", v, missGatewayTraceID)
	}
	if v := spanAttr(missSpan.Attributes, "agentcc.cache_status"); v == nil || v.GetStringValue() != "miss" {
		t.Errorf("miss agentcc.cache_status = %v, want miss", v)
	}
	missCostVal := spanAttr(missSpan.Attributes, "gen_ai.cost.total")
	if missCostVal == nil {
		t.Fatal("miss span missing gen_ai.cost.total")
	}
	if dv, ok := missCostVal.Value.(*commonpb.AnyValue_DoubleValue); !ok || dv.DoubleValue <= 0 {
		t.Errorf("miss gen_ai.cost.total = %#v, want positive DoubleValue", missCostVal)
	}

	hitSpan := byTrace[hitTrace]
	if hitSpan == nil {
		t.Fatalf("missing OTLP span for exact cache hit trace %s", hitTrace)
	}
	if got := hex.EncodeToString(hitSpan.ParentSpanId); got != hitParent {
		t.Errorf("cache-hit span parent = %q, want %q", got, hitParent)
	}
	if v := spanAttr(hitSpan.Attributes, "agentcc.trace_id"); v == nil || v.GetStringValue() != hitGatewayTraceID {
		t.Errorf("cache-hit agentcc.trace_id = %v, want %q", v, hitGatewayTraceID)
	}
	if v := spanAttr(hitSpan.Attributes, "agentcc.cache_status"); v == nil || v.GetStringValue() != "hit_exact" {
		t.Errorf("cache-hit agentcc.cache_status = %v, want hit_exact", v)
	}
	if v := spanAttr(hitSpan.Attributes, "gen_ai.request.model"); v == nil || v.GetStringValue() != "gpt-4o" {
		t.Errorf("cache-hit gen_ai.request.model = %v, want gpt-4o", v)
	}
	hitCostVal := spanAttr(hitSpan.Attributes, "gen_ai.cost.total")
	if hitCostVal == nil {
		t.Fatal("cache-hit span missing explicit gen_ai.cost.total attribute")
	}
	if dv, ok := hitCostVal.Value.(*commonpb.AnyValue_DoubleValue); !ok || dv.DoubleValue != 0.0 {
		t.Errorf("cache-hit gen_ai.cost.total = %#v, want DoubleValue(0.0)", hitCostVal)
	}

	m := h.otelPlugin.Metrics().Snapshot()
	if m.CacheHits != 1 || m.CacheMisses != 1 {
		t.Errorf("otel metrics CacheHits=%d CacheMisses=%d, want 1 and 1", m.CacheHits, m.CacheMisses)
	}
}

func TestOTelDoesNotTraceIPACLBlockedRequests(t *testing.T) {
	h := newOTelCacheTraceHarness(t, config.IPACLConfig{
		Enabled: true,
		Allow:   []string{"198.51.100.0/24"},
	})

	blockedTrace := "55555555555555555555555555555555"
	blockedParent := "eeeeeeeeeeeeeeee"
	body := `{"model":"gpt-4o","messages":[{"role":"user","content":"blocked ip"}]}`

	status, _, _ := postChatWithTraceparent(t, h.gateway.URL, "synthetic-otel-cache-allowed", "00-"+blockedTrace+"-"+blockedParent+"-01", body)
	if status != http.StatusForbidden {
		t.Fatalf("IP-blocked status = %d, want 403", status)
	}
	if got := h.upstreamCalls.Load(); got != 0 {
		t.Fatalf("upstream calls = %d, want 0", got)
	}

	h.otelPlugin.Close()

	if spans := h.collector.allSpans(); len(spans) != 0 {
		t.Fatalf("exported OTLP spans for IP-blocked request = %d, want 0", len(spans))
	}
}
