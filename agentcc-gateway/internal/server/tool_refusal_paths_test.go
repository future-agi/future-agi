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
	"github.com/futureagi/agentcc-gateway/internal/providers/cohere"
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
	runToolRefusalChain(t, tc, false)
}

func runToolRefusalChain(t *testing.T, tc refusalCase, primaryDown bool) {
	t.Helper()
	var primaryCalls, fallbackCalls, downCalls atomic.Int32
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
	model := tc.model
	cfg.Routing.ModelFallbacks = map[string][]string{model: {"fallback-model"}}
	if primaryDown {
		model = "unavailable-model"
		down := testhttp.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			downCalls.Add(1)
			http.Error(w, "unavailable", http.StatusBadGateway)
		}))
		t.Cleanup(down.Close)
		cfg.Providers["down"] = config.ProviderConfig{APIFormat: "openai", BaseURL: "http://down.internal", APIKey: "fake", Models: []string{model}, DialContext: down.DialContext}
		cfg.Routing.ModelFallbacks = map[string][]string{model: {tc.model, "fallback-model"}}
	}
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
	if routed := registry.Router().HasTargets(model); routed != tc.routed {
		t.Fatalf("HasTargets(%q) = %v, want %v", model, routed, tc.routed)
	}

	body := `{"model":"` + model + `","messages":[{"role":"user","content":"hi"}],"stream":` + map[bool]string{true: "true", false: "false"}[tc.stream] + `,` + tc.extra + `}`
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
	if primaryDown && downCalls.Load() != 1 {
		t.Errorf("unavailable primary called %d times, want 1", downCalls.Load())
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
			logged := captureErrorLogs(t, "provider call failed")
			const label = "private-integration-label"
			body := `{"model":"gpt-5.6-terra","stream":` + map[bool]string{true: "true", false: "false"}[stream] + `,
				"tools":[{"type":"function","function":{"name":"get_weather","parameters":{"type":"object"}}},{"type":"` + label + `"}],
				"messages":[{"role":"user","content":[{"type":"input_audio","input_audio":{"data":"UklGRg==","format":"wav"}}]}]}`
			w := postBridgeChat(t, srv, body, nil)
			if w.Code != http.StatusBadRequest {
				t.Fatalf("status %d, want 400: %s", w.Code, w.Body.String())
			}
			var resp models.ErrorResponse
			if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil || resp.Error.Code != "unsupported_over_responses" {
				t.Fatalf("body = %s, want error code unsupported_over_responses", w.Body.String())
			}
			if strings.Contains(w.Body.String(), label) {
				t.Error("refusal body contains the caller's tool label")
			}
			assertRefusalLogOmits(t, logged("provider call failed"), label)
			checkHits(t, upstream, 0, 0)
		})
	}
}

func assertRefusalLogOmits(t *testing.T, entries []string, label string) {
	t.Helper()
	if len(entries) == 0 {
		t.Fatal("expected a pipeline failure log")
	}
	for _, entry := range entries {
		if strings.Contains(entry, label) {
			t.Fatal("pipeline logged a caller-supplied tool label")
		}
	}
}

func TestGeminiToolRefusalLogOmitsCallerLabel(t *testing.T) {
	const label = "private-integration-label"
	logged := captureErrorLogs(t, "provider call failed")
	runToolRefusal(t, refusalCase{"unsupported declaration", false, false, "google", "primary-model", `"tools":[{"type":"` + label + `"}]`, "unsupported_tool"})
	assertRefusalLogOmits(t, logged("provider call failed"), label)
}

func TestCachedCohereResponseDoesNotBypassSingleCallRefusal(t *testing.T) {
	var calls atomic.Int32
	up := testhttp.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		calls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"id":"ok","finish_reason":"TOOL_CALL","message":{"role":"assistant","tool_calls":[{"id":"call1","type":"function","function":{"name":"get_weather","arguments":"{}"}}]}}`)
	}))
	t.Cleanup(up.Close)
	const model = "command-a-03-2025"
	p, err := cohere.New("cohere", config.ProviderConfig{BaseURL: "http://cohere.internal", APIKey: "fake", DialContext: up.DialContext})
	if err != nil {
		t.Fatal(err)
	}
	srv, _ := newCachedResponsesBridgeServer(t)
	srv.registry.RegisterProvider("cohere", p, []string{model})
	headers := map[string]string{"Authorization": "Bearer " + cachedBridgeKey}
	const required = `"tool_choice":"required",`
	for _, wantCache := range []string{"miss", "hit_exact"} {
		w := postBridgeChat(t, srv, chatToolBody(model, false, required), headers)
		if got := w.Header().Get("x-agentcc-cache"); w.Code != http.StatusOK || got != wantCache || calls.Load() != 1 {
			t.Fatalf("unrestricted request: status=%d cache=%q (want %q) upstream calls=%d", w.Code, got, wantCache, calls.Load())
		}
	}
	limited := chatToolBody(model, false, required+`"parallel_tool_calls":false,`)
	w := postBridgeChat(t, srv, limited, headers)
	var resp models.ErrorResponse
	if w.Code != http.StatusBadRequest || json.Unmarshal(w.Body.Bytes(), &resp) != nil || resp.Error.Code != "unsupported_tool_policy" || calls.Load() != 1 {
		t.Fatalf("restricted request: status=%d upstream calls=%d body=%s", w.Code, calls.Load(), w.Body.String())
	}
}

func TestTranslatedToolRefusalsReturnHTTP400BeforeDispatch(t *testing.T) {
	var calls atomic.Int32
	up := testhttp.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		w.WriteHeader(http.StatusBadGateway)
	}))
	t.Cleanup(up.Close)
	srv, _ := newResponsesBridgeServerWith(t, bridgeServerOptions{configure: func(cfg *config.Config) {
		cfg.Providers["cohere"] = config.ProviderConfig{APIFormat: "cohere", BaseURL: "http://cohere.internal", APIKey: "fake", Models: []string{"command-r"}, DialContext: up.DialContext}
		cfg.Providers["google"] = config.ProviderConfig{APIFormat: "google", BaseURL: "http://google.internal", APIKey: "fake", Models: []string{"gemini-3.7-flash"}, DialContext: up.DialContext}
	}})
	for _, tc := range []struct{ name, path, body, reason string }{
		{"genai-stream-cohere", "/v1beta/models/command-r:streamGenerateContent", `{"contents":[{"role":"user","parts":[{"text":"Hi"}]}],"tools":[{"functionDeclarations":[{"name":"lookup","parameters":{"type":"object"}}]}],"toolConfig":{"functionCallingConfig":{"mode":"ANY"}}}`, "tool_choice"},
		{"messages-unknown-choice", "/v1/messages", `{"model":"command-r","max_tokens":32,"messages":[{"role":"user","content":"Hi"}],"tool_choice":{"type":"private-choice-label"}}`, "unsupported tool_choice"},
		{"messages-gemini-null-parallel-flag", "/v1/messages", `{"model":"gemini-3.7-flash","max_tokens":32,"messages":[{"role":"user","content":"Hi"}],"tools":[{"name":"lookup","input_schema":{"type":"object"}}],"tool_choice":{"type":"any","disable_parallel_tool_use":null}}`, "tool_choice flag must be a boolean"},
		{"messages-gemini-string-parallel-flag", "/v1/messages", `{"model":"gemini-3.7-flash","max_tokens":32,"stream":true,"messages":[{"role":"user","content":"Hi"}],"tools":[{"name":"lookup","input_schema":{"type":"object"}}],"tool_choice":{"type":"any","disable_parallel_tool_use":"private-choice-label"}}`, "tool_choice flag must be a boolean"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := httptest.NewRequest(http.MethodPost, tc.path, strings.NewReader(tc.body))
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set("anthropic-version", "2023-06-01")
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)
			if w.Code != http.StatusBadRequest || !json.Valid(w.Body.Bytes()) || !strings.Contains(w.Body.String(), tc.reason) || strings.Contains(w.Body.String(), "private-choice-label") {
				t.Fatalf("unexpected refusal: %d %s", w.Code, w.Body.String())
			}
			if n := calls.Load(); n != 0 {
				t.Fatalf("refused request reached upstream %d times", n)
			}
		})
	}
}

// (iii) Routed provider failover, with a policy refusal rather than a tool_choice one:
// parallel_tool_calls=false cannot be carried on a Bedrock inference profile.
func TestRoutedProviderFailoverToolRefusalIsNotRetried(t *testing.T) {
	runToolRefusal(t, refusalCase{"routed", false, true, "bedrock", "us.test-profile", parallelOffWithTool, "unsupported_tool_policy"})
}
