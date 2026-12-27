package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// An organization that has not named its candidates gets from auto what it got before
// the newest models had a price. One that names such a model, or has a price of its own
// for it, can get it.
func TestAutoTakesANewModelOnlyWhenItIsNamed(t *testing.T) {
	const auth = "sk-agentcc-auto-newest"
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if strings.HasSuffix(r.URL.Path, "/messages") {
			_, _ = w.Write([]byte(`{"id":"m","type":"message","role":"assistant","model":"x","content":[{"type":"text","text":"hi"}],"stop_reason":"end_turn","usage":{"input_tokens":1000,"output_tokens":500}}`))
			return
		}
		_, _ = w.Write([]byte(`{"id":"x","object":"chat.completion","created":1,"model":"x","choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1000,"completion_tokens":500,"total_tokens":1500}}`))
	}))
	defer upstream.Close()
	const simple = "hi"
	hard := strings.Repeat("Prove step by step that the sum of two odd numbers is even, then design a distributed database schema and analyze its trade-offs in detail. ", 12)
	openai := []string{"gpt-6.3-astra", "gpt-5.2", "gpt-4o-mini"}
	claude := []string{"claude-opus-5-6", "claude-sonnet-5.6", "claude-haiku-4-5"}
	price := func(model string) *tenant.CostTrackingConfig {
		return &tenant.CostTrackingConfig{Enabled: true, CustomPricing: map[string]*tenant.CustomPricing{model: {InputPerMTok: 0.01, OutputPerMTok: 0.01}}}
	}

	for _, tc := range []struct {
		name, provider string
		models         []string
		auto           *tenant.AutoRoutingConfig
		own            *tenant.CostTrackingConfig
		tools          bool
		question       string
		want           string // the model that answers; "" when auto finds none
	}{
		{name: "nothing set, a hard question to OpenAI", provider: "openai", models: openai, question: hard, want: "gpt-4o-mini"},
		{name: "nothing set, a question to Anthropic", provider: "anthropic", models: claude, question: hard, want: "claude-haiku-4-5"},
		{name: "a preference is no choice of candidates", provider: "anthropic", models: claude, auto: &tenant.AutoRoutingConfig{Preference: "quality"}, question: hard, want: "claude-haiku-4-5"},
		{name: "by cost", provider: "anthropic", models: claude, auto: &tenant.AutoRoutingConfig{Preference: "cost"}, question: simple, want: "claude-haiku-4-5"},
		{name: "a new model is all there is", provider: "openai", models: []string{"gpt-6.3-astra"}, question: simple, want: "gpt-6.3-astra"},
		{name: "two new models are all there is", provider: "anthropic", models: claude[:2], auto: &tenant.AutoRoutingConfig{Preference: "cost"}, question: simple, want: "claude-sonnet-5.6"},
		{name: "the other model cannot take so long a prompt", provider: "openai", models: []string{"gpt-6.3-astra", "gpt-4o-mini"}, question: strings.Repeat("word ", 200_000), want: "gpt-6.3-astra"},
		{name: "the other model takes no tools", provider: "openai", models: []string{"gpt-6.3-astra", "gpt-5-chat"}, tools: true, question: simple, want: "gpt-6.3-astra"},
		{name: "the other model takes tools", provider: "openai", models: []string{"gpt-6.3-astra", "gpt-4o-mini"}, tools: true, question: simple, want: "gpt-4o-mini"},
		{name: "the price cap leaves none", provider: "openai", models: []string{"gpt-6.3-astra"}, auto: &tenant.AutoRoutingConfig{MaxInputPerMTok: 1}, question: simple},
		{name: "named", provider: "anthropic", models: claude, auto: &tenant.AutoRoutingConfig{Preference: "quality", Candidates: claude}, question: hard, want: "claude-opus-5-6"},
		{name: "named alone", provider: "openai", models: openai, auto: &tenant.AutoRoutingConfig{Candidates: []string{"gpt-6.3-astra"}}, question: simple, want: "gpt-6.3-astra"},
		{name: "an own price", provider: "openai", models: openai, auto: &tenant.AutoRoutingConfig{Preference: "cost"}, own: price("gpt-6.3-astra"), question: simple, want: "gpt-6.3-astra"},
		{name: "an own price for another model", provider: "openai", models: openai, own: price("gpt-5.2"), auto: &tenant.AutoRoutingConfig{Preference: "cost"}, question: simple, want: "gpt-5.2"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			db := testModelDBPtr()
			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "auto", Key: auth, Owner: "test-org", KeyType: "internal", Metadata: map[string]string{"org_id": "org-1"}}}
			cfg.Providers[tc.provider] = config.ProviderConfig{BaseURL: upstream.URL, APIKey: "k", APIFormat: tc.provider, Models: tc.models}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatal(err)
			}
			store := tenant.NewStore()
			store.Set("org-1", &tenant.OrgConfig{Routing: &tenant.RoutingConfig{Auto: tc.auto}, CostTracking: tc.own})
			cost := costplugin.New(true, db.Load, store, nil)
			srv := New(cfg, "", registry, pipeline.NewEngine(cost), nil, nil, nil, nil, db, store, nil)
			cost.SetPriceTables(srv.PriceTableName)
			srv.ready.Store(true)
			ask := func(model string) *httptest.ResponseRecorder {
				call := map[string]any{"model": model, "max_tokens": 1000, "messages": []map[string]string{{"role": "user", "content": tc.question}}}
				if tc.tools {
					call["tools"] = []any{map[string]any{"type": "function", "function": map[string]any{"name": "f", "parameters": map[string]any{"type": "object", "properties": map[string]any{}}}}}
				}
				body, _ := json.Marshal(call)
				req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(string(body)))
				req.Header.Set("Authorization", "Bearer "+auth)
				req.Header.Set("Content-Type", "application/json")
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, req)
				return w
			}
			w := ask("auto")
			if tc.want == "" {
				if w.Code != http.StatusBadRequest || !strings.Contains(w.Body.String(), "gpt-6.3-astra: input price ") {
					t.Errorf("status %d: %s", w.Code, w.Body.String())
				}
			} else if used := w.Header().Get("x-agentcc-auto-model"); w.Code != http.StatusOK || used != tc.want {
				t.Errorf("status %d, %q answered, want %s: %s", w.Code, used, tc.want, w.Body.String())
			}
			// By its name the model answers, and its call has a cost.
			if w := ask(tc.models[0]); w.Code != http.StatusOK || w.Header().Get("x-agentcc-cost") == "" {
				t.Errorf("%s by its name: status %d, cost %q", tc.models[0], w.Code, w.Header().Get("x-agentcc-cost"))
			}
		})
	}
}

func TestWhichNamesAutoTakesOnlyWhenNamed(t *testing.T) {
	in, out := 1e-6, 2e-6
	h := &Handlers{modelDB: testModelDBPtr(), registry: &providers.Registry{}}
	for model, want := range map[string]bool{
		"claude-opus-5-6": true, "claude-opus-5.6": true, "anthropic/claude-opus-5.6": true, "Claude-Sonnet-5-6": true,
		"claude-opus-5-6-20261214": true, "claude-opus-5-6@default": true, "us.anthropic.claude-opus-5-6": true,
		"eu.anthropic.claude-sonnet-5-6": true, "gpt-6.3-astra": true, "gpt-6.3-astra-2026-12-11": true, "global.openai.gpt-6.3-astra": true,
		"google/gemini-helium": true, "mistral-5-flash": true, "perplexity/hydra-1-flash": true, "us.openai.gpt-6.2-astra": true,
		"claude-opus-5-5": false, "claude-opus-5": false, "us.anthropic.claude-opus-5-5": false, "gpt-6.2-astra": false, "gpt-6.3-sol": false,
		"claude-fable-5-2": false, "us.anthropic.claude-haiku-5-5": false, "ca.anthropic.claude-haiku-5-5": true,
		"deepseek-v4.1-flash-1017": false, "deepseek-v4-1-flash-1017": true, "gemini-4-carbon": false, "": false, "auto/": false,
		"us.openai.gpt-daybreak-blue-5.6-sol": true, "openai.gpt-daybreak-blue-5.6-sol": false, "MiniMax-M2.7": false,
	} {
		if got := h.autoOnlyWhenNamed(nil, "own", model); got != want {
			t.Errorf("%q: %v, want %v", model, got, want)
		}
	}
	h.modelDB.Store(modeldb.New(modeldb.BundledModels, map[string]modeldb.ModelOverride{"claude-opus-5-6": {Pricing: &modeldb.PricingOverride{InputPerToken: &in, OutputPerToken: &out}}}))
	if h.autoOnlyWhenNamed(nil, "anthropic", "claude-opus-5-6") || !h.autoOnlyWhenNamed(nil, "anthropic", "claude-sonnet-5-6") {
		t.Error("a price in the config makes that model a candidate, and no other")
	}
	h.modelDB.Store(modeldb.New(modeldb.BundledModels, map[string]modeldb.ModelOverride{"anthropic/claude-opus-5-6": {Pricing: &modeldb.PricingOverride{InputPerToken: &in, OutputPerToken: &out}}}))
	if h.autoOnlyWhenNamed(nil, "anthropic", "claude-opus-5-6") || !h.autoOnlyWhenNamed(nil, "bedrock", "us.anthropic.claude-opus-5-6") {
		t.Error("a price in the config under the provider's name makes the model a candidate there")
	}
	for _, provider := range []string{"minimax", "sambanova"} {
		for _, model := range []string{"MiniMax-M2.7", "MiniMax-M3.1-Flash"} {
			if got := h.autoOnlyWhenNamed(nil, provider, model); got != (provider == "minimax") {
				t.Errorf("%s at %s: %v", model, provider, got)
			}
		}
	}
}

// A model that the fetched list prices was a candidate before on such a gateway, and
// stays one. A price that only the bundled list states makes none.
func TestAutoKeepsANewModelThatTheFetchedListPrices(t *testing.T) {
	var held atomic.Pointer[modeldb.ModelDB]
	h := &Handlers{modelDB: &held, registry: &providers.Registry{}}
	c := modeldb.NewCatalogue(&held, nil)
	row := func(provider string, usd float64) *modeldb.ModelInfo {
		return &modeldb.ModelInfo{Provider: provider, Mode: modeldb.ModeChat, Pricing: modeldb.PricingInfo{InputPerToken: usd, OutputPerToken: usd}}
	}
	newest := map[string]string{"anthropic": "claude-opus-5-6", "bedrock": "us.anthropic.claude-opus-5-6", "openai": "gpt-6.3-astra", "google": "gemini-helium"}
	for provider, model := range newest {
		if !h.autoOnlyWhenNamed(nil, provider, model) {
			t.Errorf("no list fetched: %s at %s is a candidate", model, provider)
		}
	}
	c.Overlay(map[string]*modeldb.ModelInfo{
		"claude-opus-5-6": row("anthropic", 4e-6), "us.anthropic.claude-opus-5-6": row("bedrock_converse", 4.4e-6),
		"gemini/gemini-helium": row("gemini", 1.5e-6), "gpt-6.3-astra": row("openai", 0),
	}, "https://prices.test")
	for provider, model := range newest {
		if got, want := h.autoOnlyWhenNamed(nil, provider, model), provider == "openai"; got != want { // that row states no price
			t.Errorf("a list that prices it: %s at %s is left out: %v, want %v", model, provider, got, want)
		}
	}
	if !h.autoOnlyWhenNamed(nil, "anthropic", "claude-sonnet-5-6") {
		t.Error("the fetched list does not price Sonnet 5.6, and it is a candidate")
	}
	c.Overlay(map[string]*modeldb.ModelInfo{"claude-opus-5-5": row("anthropic", 4e-6)}, "https://prices.test")
	if !h.autoOnlyWhenNamed(nil, "anthropic", "claude-opus-5-6") {
		t.Error("the next list does not price it any more, and it is a candidate")
	}
}
