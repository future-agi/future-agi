package server

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	openaiprov "github.com/futureagi/agentcc-gateway/internal/providers/openai"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Exercise the handler that attaches usage to the request context, not just
// the converters. Both members of each pair receive the same upstream bytes.
func TestDialectRoutesChargeCachedInput(t *testing.T) {
	const gemini = `{"candidates":[{"content":{"role":"model","parts":[{"text":"hi"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":1000,"cachedContentTokenCount":800,"candidatesTokenCount":5,"totalTokenCount":1005}}`
	const responses = `{"id":"resp_1","object":"response","model":"gpt-5.6-terra","status":"completed","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"hi"}]}],"usage":{"input_tokens":1000,"input_tokens_details":{"cached_tokens":800},"output_tokens":0,"total_tokens":1000}}`
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case strings.HasSuffix(r.URL.Path, ":streamGenerateContent"):
			w.Header().Set("Content-Type", "text/event-stream")
			io.WriteString(w, "data: "+gemini+"\n\n")
		case strings.HasSuffix(r.URL.Path, ":generateContent"):
			io.WriteString(w, gemini)
		case strings.HasSuffix(r.URL.Path, "/responses"):
			io.WriteString(w, responses)
		default:
			io.WriteString(w, `{"data":[]}`)
		}
	}))
	defer upstream.Close()
	cfg := config.DefaultConfig()
	cfg.Providers["gemini"] = config.ProviderConfig{BaseURL: upstream.URL, APIFormat: "gemini", APIKey: "test-key", Models: []string{"gemini-3.7-flash"}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	provider, err := openaiprov.New("openai", bridgeProviderConfig(upstream, false))
	if err != nil {
		t.Fatal(err)
	}
	registry.RegisterProvider("openai", provider, []string{"gpt-5.6-terra"})
	// Gemini 3.7 Flash's price is scheduled by date, so its fixture price is
	// a config override, which wins over the schedule at every instant.
	flashIn, flashOut, flashCached := 1e-6, 2e-6, 0.5e-6
	db := modeldb.New(map[string]*modeldb.ModelInfo{
		"gemini-3.7-flash": {},
		"gpt-5.6-terra":    {Pricing: modeldb.PricingInfo{InputPerToken: 1e-6, CachedInputPerToken: 0.25e-6}},
	}, map[string]modeldb.ModelOverride{
		"gemini-3.7-flash": {Pricing: &modeldb.PricingOverride{InputPerToken: &flashIn, OutputPerToken: &flashOut, CachedInputPerToken: &flashCached}},
	})
	capture := &chargeCapture{}
	engine := pipeline.NewEngine(cost.New(true, func() *modeldb.ModelDB { return db }, nil, nil), capture)
	srv := New(cfg, "", registry, engine, nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)
	for _, tc := range []struct{ path, body, want string }{
		{strings.Replace(genaiNativeRoute.path, "streamGenerateContent", "generateContent", 1), genaiNativeRoute.body, "0.000610"},
		{genaiNativeRoute.path, genaiNativeRoute.body, "0.000610"},
		{"/v1/responses", `{"model":"gpt-5.6-terra","input":"hi"}`, "0.000400"},
		{"/v1/chat/completions", chatToolBody("gpt-5.6-terra", false, ""), "0.000400"},
	} {
		capture.charge.Store("")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, streamRequest(t, "", streamRoute{path: tc.path, body: tc.body}, nil))
		if w.Code != http.StatusOK || capture.charge.Load() != tc.want {
			t.Errorf("%s: status=%d cost=%v, want 200 and %s", tc.path, w.Code, capture.charge.Load(), tc.want)
		}
	}
}

func TestOrgCachePriceAfterAccessGroupAlias(t *testing.T) {
	const requested, routed = "gpt-4o-mini", "private-deployment"
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/chat/completions") {
			io.WriteString(w, `{"data":[]}`)
			return
		}
		var request struct{ Model string }
		if err := json.NewDecoder(r.Body).Decode(&request); err != nil || request.Model != routed {
			t.Errorf("provider did not receive routed model, got %q", request.Model)
		}
		io.WriteString(w, `{"model":"unknown-revision","choices":[{"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1000,"completion_tokens":500,"prompt_tokens_details":{"cached_tokens":800}}}`)
	}))
	defer upstream.Close()
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "test", Key: "test-virtual-key", Owner: "test", KeyType: "internal", Metadata: map[string]string{"org_id": "org", "access_groups": "team"}}}
	cfg.Routing.AccessGroups = config.AccessGroupsConfig{"team": {Models: []string{routed}, Aliases: map[string]string{requested: routed}}}
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: upstream.URL, APIFormat: "openai", Models: []string{routed}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	store := tenant.NewStore()
	store.Set("org", &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{Enabled: true, CustomPricing: map[string]*tenant.CustomPricing{routed: {InputPerMTok: 1, OutputPerMTok: 2}}}})
	db := modeldb.New(map[string]*modeldb.ModelInfo{requested: {Pricing: modeldb.PricingInfo{InputPerToken: 1e-6, CachedInputPerToken: 0.5e-6}}}, nil)
	price := cost.New(true, func() *modeldb.ModelDB { return db }, store, nil)
	srv := New(cfg, "", registry, pipeline.NewEngine(price), nil, nil, nil, nil, testModelDBPtr(), store, nil)
	srv.ready.Store(true)
	w := postBridgeChat(t, srv, `{"model":"gpt-4o-mini","messages":[{"role":"user","content":"hi"}]}`, map[string]string{"Authorization": "Bearer test-virtual-key"})
	if got := w.Header().Get("x-agentcc-cost"); w.Code != http.StatusOK || got != "0.001600" {
		t.Fatalf("status=%d cost=%q, want 200 and org price 0.001600", w.Code, got)
	}
}
