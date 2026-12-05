package server

import (
	"encoding/json"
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
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/testhttp"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

const parallelOffWithTool = `"tools":[{"type":"function","function":{"name":"f","parameters":{"type":"object"}}}],"parallel_tool_calls":false`

// refusalCase describes one request the gateway itself refuses. Failover, retry
// and the model fallback all list 400, so only the guard on gateway tool refusals
// keeps the request off another target or model.
type refusalCase struct {
	name     string
	stream   bool
	routed   bool   // two routing targets (provider failover) instead of one provider
	format   string // adapter of the primary target(s)
	model    string
	extra    string // extra JSON members of the request body
	wantCode string
}

func runToolRefusal(t *testing.T, tc refusalCase) {
	t.Helper()
	var primaryCalls, fallbackCalls atomic.Int32
	primaryHandler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		primaryCalls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_, _ = io.WriteString(w, `{}`)
	})
	fallback := testhttp.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		fallbackCalls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"id":"c1","object":"chat.completion","created":1,"model":"fallback-model","choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`)
	}))
	t.Cleanup(fallback.Close)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "tc", Key: "sk-agentcc-tc", Owner: "test-org", KeyType: "internal"}}
	ids := []string{"primary-a"}
	if tc.routed {
		ids = append(ids, "primary-b")
	}
	var targets []config.RoutingTargetConfig
	for _, id := range ids {
		up := testhttp.NewServer(primaryHandler)
		t.Cleanup(up.Close)
		pc := config.ProviderConfig{APIFormat: tc.format, BaseURL: "http://" + id + ".internal", APIKey: "fake", Models: []string{tc.model}, DialContext: up.DialContext}
		if tc.format == "bedrock" {
			pc.AWSRegion, pc.AWSAccessKeyID, pc.AWSSecretAccessKey = "us-east-1", "synthetic", "synthetic"
		}
		cfg.Providers[id] = pc
		targets = append(targets, config.RoutingTargetConfig{Provider: id, Weight: 1})
	}
	cfg.Providers["fallback"] = config.ProviderConfig{APIFormat: "openai", BaseURL: "http://fallback.internal", APIKey: "fake", Models: []string{"fallback-model"}, DialContext: fallback.DialContext}
	cfg.Routing.DefaultStrategy = "round-robin"
	if tc.routed {
		cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{tc.model: targets}
	}
	cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2, OnStatusCodes: []int{http.StatusBadRequest, http.StatusBadGateway}}
	cfg.Routing.Retry = config.RetryConfig{Enabled: true, MaxRetries: 2, InitialDelay: time.Millisecond, OnStatusCodes: []int{http.StatusBadRequest}}
	cfg.Routing.ModelFallbacks = map[string][]string{tc.model: {"fallback-model"}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	if !tc.routed {
		// With no routing targets the server builds no failover, which the
		// model-fallback eligibility check consults (as handlers_stream_retry_test.go does).
		srv.handlers.failover.Store(routing.NewFailover(cfg.Routing.Failover, registry.Router(), routing.NewRetryer(cfg.Routing.Retry), nil))
	}
	srv.handlers.modelFallbacks.Store(routing.NewModelFallbacks(cfg.Routing.ModelFallbacks))
	srv.ready.Store(true)
	if routed := registry.Router().HasTargets(tc.model); routed != tc.routed {
		t.Fatalf("HasTargets(%q) = %v, want %v", tc.model, routed, tc.routed)
	}

	body := `{"model":"` + tc.model + `","messages":[{"role":"user","content":"hi"}],"stream":` + map[bool]string{true: "true", false: "false"}[tc.stream] + `,` + tc.extra + `}`
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body))
	req.Header.Set("Authorization", "Bearer sk-agentcc-tc")
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusBadRequest {
		t.Fatalf("status %d, want 400: %s", w.Code, w.Body.String())
	}
	var resp models.ErrorResponse
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil || resp.Error.Code != tc.wantCode {
		t.Fatalf("body = %s, want error code %s", w.Body.String(), tc.wantCode)
	}
	if n := primaryCalls.Load(); n != 0 {
		t.Errorf("a gateway refusal reached a primary upstream %d times", n)
	}
	if n := fallbackCalls.Load(); n != 0 {
		t.Errorf("a gateway refusal was retried on the fallback model %d times", n)
	}
}

// Mixed adapters: target A refuses the request itself, target B is an
// OpenAI-format upstream that would answer 200 (it ignores the unknown
// tool_choice). With 400 configured for failover, only the guard keeps the
// request off B. The router has no priority or ordered-failover strategy, so the
// order is fixed by data instead: the strategy is least-latency, which keeps no
// counter, and A is recorded as faster than B, so A is selected first and B is the
// next eligible target.
func TestRoutedToolRefusalDoesNotFailOverToAnAdapterThatWouldAccept(t *testing.T) {
	var aCalls, bCalls atomic.Int32
	a := testhttp.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { aCalls.Add(1) }))
	t.Cleanup(a.Close)
	b := testhttp.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		bCalls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"id":"c1","object":"chat.completion","created":1,"model":"primary-model","choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`)
	}))
	t.Cleanup(b.Close)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "tc", Key: "sk-agentcc-tc", Owner: "test-org", KeyType: "internal"}}
	cfg.Providers["target-a"] = config.ProviderConfig{APIFormat: "anthropic", BaseURL: "http://target-a.internal", APIKey: "fake", Models: []string{"primary-model"}, DialContext: a.DialContext}
	cfg.Providers["target-b"] = config.ProviderConfig{APIFormat: "openai", BaseURL: "http://target-b.internal", APIKey: "fake", Models: []string{"primary-model"}, DialContext: b.DialContext}
	cfg.Routing.DefaultStrategy = "least-latency"
	cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
		"primary-model": {{Provider: "target-b", Weight: 1}, {Provider: "target-a", Weight: 1}},
	}
	cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2, OnStatusCodes: []int{http.StatusBadRequest, http.StatusBadGateway}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	// B is listed first on purpose: selection must follow the recorded latency, not the list order.
	registry.Router().RecordLatency("target-a", time.Millisecond)
	registry.Router().RecordLatency("target-b", time.Second)
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)

	body := `{"model":"primary-model","messages":[{"role":"user","content":"hi"}],"tool_choice":{"type":"bogus"}}`
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body))
	req.Header.Set("Authorization", "Bearer sk-agentcc-tc")
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusBadRequest {
		t.Fatalf("status %d, want 400: %s", w.Code, w.Body.String())
	}
	var resp models.ErrorResponse
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil || resp.Error.Code != "invalid_tool_choice" {
		t.Fatalf("body = %s, want error code invalid_tool_choice", w.Body.String())
	}
	if aCalls.Load() != 0 || bCalls.Load() != 0 {
		t.Errorf("upstream calls: target-a=%d target-b=%d, want 0/0", aCalls.Load(), bCalls.Load())
	}
}

// (i) The stream path: model fallback eligibility (handlers.go tryModelFallbacks)
// and, when routed, the startup failover.
func TestStreamToolRefusalIsNotRetried(t *testing.T) {
	for _, tc := range []refusalCase{
		{"plain stream", true, false, "anthropic", "primary-model", `"tool_choice":{"type":"bogus"}`, "invalid_tool_choice"},
		{"routed stream", true, true, "anthropic", "primary-model", `"tool_choice":{"type":"bogus"}`, "invalid_tool_choice"},
	} {
		t.Run(tc.name, func(t *testing.T) { runToolRefusal(t, tc) })
	}
}

// (ii) The non-routed non-stream path (handleNonStream's model-fallback eligibility).
func TestNonRoutedNonStreamToolRefusalIsNotRetried(t *testing.T) {
	runToolRefusal(t, refusalCase{"plain", false, false, "anthropic", "primary-model", `"tool_choice":{"type":"bogus"}`, "invalid_tool_choice"})
}

// (iv) The OpenAI Responses route: a tool the route cannot carry is refused by
// the gateway before any upstream call. The second failover target and the model
// fallback both point at gpt-5.5, which goes over chat completions, so a refusal
// that were failed over, retried or sent to the fallback would show as a chat hit.
func TestResponsesToolRefusalIsNotFailedOverOrRetried(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(map[bool]string{false: "chat", true: "stream"}[stream], func(t *testing.T) {
			srv, upstream := newResponsesBridgeServerWith(t, bridgeServerOptions{alsoAs: []string{"openai-b"}, configure: func(cfg *config.Config) {
				declareOpenAI(cfg, "openai", "openai-b")
				cfg.Routing.DefaultStrategy = "least-latency"
				cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"gpt-5.6-terra": {
					{Provider: "openai", Priority: 1},
					{Provider: "openai-b", Priority: 2, ModelOverride: "gpt-5.5"},
				}}
				cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 3, OnStatusCodes: []int{http.StatusBadRequest, http.StatusBadGateway}}
				cfg.Routing.Retry = config.RetryConfig{Enabled: true, MaxRetries: 2, InitialDelay: time.Millisecond, OnStatusCodes: []int{http.StatusBadRequest}}
				cfg.Routing.ModelFallbacks = map[string][]string{"gpt-5.6-terra": {"gpt-5.5"}}
			}})
			body := `{"model":"gpt-5.6-terra","stream":` + map[bool]string{true: "true", false: "false"}[stream] + `,
				"tools":[{"type":"function","function":{"name":"get_weather","parameters":{"type":"object"}}},{"type":"custom","custom":{"name":"run_sql"}}],
				"messages":[{"role":"user","content":"Hi"}]}`
			w := postBridgeChat(t, srv, body, nil)
			if w.Code != http.StatusBadRequest {
				t.Fatalf("status %d, want 400: %s", w.Code, w.Body.String())
			}
			var resp models.ErrorResponse
			if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil || resp.Error.Code != "unsupported_over_responses" {
				t.Fatalf("body = %s, want error code unsupported_over_responses", w.Body.String())
			}
			checkHits(t, upstream, 0, 0)
		})
	}
}

// (iii) Routed provider failover, with a policy refusal rather than a tool_choice one:
// parallel_tool_calls=false cannot be carried on a Bedrock inference profile.
func TestRoutedProviderFailoverToolRefusalIsNotRetried(t *testing.T) {
	runToolRefusal(t, refusalCase{"routed", false, true, "bedrock", "us.test-profile", parallelOffWithTool, "unsupported_tool_policy"})
}
