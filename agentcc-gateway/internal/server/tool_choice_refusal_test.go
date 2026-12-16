package server

import (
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
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/testhttp"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

func TestIsGatewayToolRequestError(t *testing.T) {
	for _, tc := range []struct {
		name string
		err  error
		want bool
	}{
		{"invalid_tool_choice", models.ErrToolRefusal("invalid_tool_choice", "x"), true},
		{"invalid_tool_policy", models.ErrToolRefusal("invalid_tool_policy", "x"), true},
		{"unsupported_tool", models.ErrToolRefusal("unsupported_tool", "x"), true},
		{"unsupported_tool_policy", models.ErrToolRefusal("unsupported_tool_policy", "x"), true},
		{"wrapped", fmt.Errorf("wrap: %w", models.ErrToolRefusal("invalid_tool_choice", "x")), true},
		{"same code from upstream", models.ErrBadRequest("invalid_tool_choice", "x"), false},
		{"other 400 code", models.ErrBadRequest("invalid_request", "x"), false},
		{"upstream 502", models.ErrUpstreamProvider(http.StatusBadGateway, "down"), false},
		{"plain error", errors.New("boom"), false},
	} {
		if got := isGatewayToolRequestError(tc.err); got != tc.want {
			t.Errorf("%s: got %v, want %v", tc.name, got, tc.want)
		}
	}
}

// A request the gateway refuses for its tool_choice must reach the client as that
// 400 and must not be retried on a fallback model, which could drop the setting and
// answer 200. An ordinary upstream failure still falls back.
//
// primary-model has two routing targets, so the request takes the routed path
// (handleNonStream -> handleNonStreamWithFailover). There, with the model-fallback
// call hard-coded to ordinaryEligible=true, the refusal rows would call the fallback
// model and answer 200; the test pins isGatewayToolRequestError at that call site.
// The ordinary-error row proves the routed path was taken: it is the only path that
// tries both targets (two primary calls) before the model fallback.
func TestNonStreamToolChoiceRefusalIsNotSentToFallbackModel(t *testing.T) {
	for _, tc := range []struct {
		name         string
		format       string // the primary targets' adapter
		toolChoice   string
		primaryCode  int
		wantStatus   int
		wantPrimary  int32 // upstream calls to the two primary targets together
		wantFallback int32
	}{
		{"anthropic: unknown tool_choice shape", "anthropic", `{"type":"bogus"}`, http.StatusOK, http.StatusBadRequest, 0, 0},
		{"bedrock: unknown tool_choice shape", "bedrock", `{"type":"bogus"}`, http.StatusOK, http.StatusBadRequest, 0, 0},
		{"anthropic: ordinary upstream error still falls back", "anthropic", `"auto"`, http.StatusBadGateway, http.StatusOK, 2, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var primaryCalls, fallbackCalls atomic.Int32
			primaryHandler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				primaryCalls.Add(1)
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(tc.primaryCode)
				_, _ = io.WriteString(w, `{"type":"error","error":{"type":"api_error","message":"down"}}`)
			})
			primary := testhttp.NewServer(primaryHandler)
			t.Cleanup(primary.Close)
			primaryB := testhttp.NewServer(primaryHandler)
			t.Cleanup(primaryB.Close)
			fallback := testhttp.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				fallbackCalls.Add(1)
				w.Header().Set("Content-Type", "application/json")
				_, _ = io.WriteString(w, `{"id":"c1","object":"chat.completion","created":1,"model":"fallback-model","choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`)
			}))
			t.Cleanup(fallback.Close)

			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "tc", Key: "sk-agentcc-tc", Owner: "test-org", KeyType: "internal"}}
			for id, up := range map[string]*testhttp.Server{"primary-a": primary, "primary-b": primaryB} {
				pc := config.ProviderConfig{APIFormat: tc.format, BaseURL: "http://" + id + ".internal", APIKey: "fake", Models: []string{"primary-model"}, DialContext: up.DialContext}
				if tc.format == "bedrock" {
					pc.AWSRegion, pc.AWSAccessKeyID, pc.AWSSecretAccessKey = "us-east-1", "synthetic", "synthetic"
				}
				cfg.Providers[id] = pc
			}
			cfg.Providers["fallback"] = config.ProviderConfig{APIFormat: "openai", BaseURL: "http://fallback.internal", APIKey: "fake", Models: []string{"fallback-model"}, DialContext: fallback.DialContext}
			cfg.Routing.DefaultStrategy = "round-robin"
			cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
				"primary-model": {{Provider: "primary-a", Weight: 1}, {Provider: "primary-b", Weight: 1}},
			}
			cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2, OnStatusCodes: []int{http.StatusInternalServerError, http.StatusBadGateway, http.StatusServiceUnavailable}}
			cfg.Routing.ModelFallbacks = map[string][]string{"primary-model": {"fallback-model"}}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatal(err)
			}
			srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
			srv.handlers.modelFallbacks.Store(routing.NewModelFallbacks(cfg.Routing.ModelFallbacks))
			srv.ready.Store(true)
			// The dispatch conditions of handleNonStream for the routed path.
			if fo := srv.handlers.effectiveFailover(nil); fo == nil || !fo.IsEnabled() {
				t.Fatal("failover is not enabled, so the request would not be routed")
			}
			if !registry.Router().HasTargets("primary-model") {
				t.Fatal("primary-model has fewer than two routing targets, so the request would not be routed")
			}

			body := `{"model":"primary-model","messages":[{"role":"user","content":"hi"}],"tool_choice":` + tc.toolChoice + `}`
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body))
			req.Header.Set("Authorization", "Bearer sk-agentcc-tc")
			req.Header.Set("Content-Type", "application/json")
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)

			if w.Code != tc.wantStatus {
				t.Fatalf("status %d, want %d: %s", w.Code, tc.wantStatus, w.Body.String())
			}
			if tc.wantStatus == http.StatusBadRequest {
				var resp models.ErrorResponse
				if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil || resp.Error.Code != "invalid_tool_choice" {
					t.Fatalf("body = %s, want error code invalid_tool_choice", w.Body.String())
				}
			}
			if n := primaryCalls.Load(); n != tc.wantPrimary {
				t.Errorf("primary upstreams called %d times, want %d", n, tc.wantPrimary)
			}
			if n := fallbackCalls.Load(); n != tc.wantFallback {
				t.Errorf("fallback model called %d times, want %d", n, tc.wantFallback)
			}
		})
	}
}

// With inspection required the client must still see why the gateway refused the
// request, not a generic request_failed. That holds for every marked refusal,
// including the Responses route's unsupported_over_responses; an unmarked error
// with that code (an upstream's, say) stays request_failed.
func TestSafeInspectionErrorKeepsToolChoiceRefusalCodes(t *testing.T) {
	secret := "caller-supplied-text"
	for _, code := range []string{"invalid_tool_choice", "unsupported_tool_policy", "invalid_tool_policy", "unsupported_tool", "unsupported_over_responses"} {
		safe := safeInspectionError(models.ErrToolRefusal(code, secret))
		if safe.Code != code || safe.Status != http.StatusBadRequest || safe.Type != models.ErrTypeInvalidRequest {
			t.Errorf("%s: got %d %q %q", code, safe.Status, safe.Type, safe.Code)
		}
		if strings.Contains(safe.Message, secret) {
			t.Errorf("%s: message reflects request content: %q", code, safe.Message)
		}
	}
	if safe := safeInspectionError(models.ErrBadRequest("unsupported_over_responses", secret)); safe.Code != "request_failed" || strings.Contains(safe.Message, secret) {
		t.Errorf("unmarked unsupported_over_responses: got %q %q, want request_failed", safe.Code, safe.Message)
	}
}

func TestInspectionRetainsRealResponsesToolRefusal(t *testing.T) {
	srv, upstream := newResponsesBridgeServer(t)
	p, ok := srv.handlers.registry.GetProvider("openai")
	if !ok {
		t.Fatal("missing bridge provider")
	}
	req := &models.ChatCompletionRequest{
		Model:      "gpt-5.6-terra",
		Tools:      []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "lookup"}}},
		ToolChoice: json.RawMessage(`{"type":"private-choice-label"}`),
	}
	_, err := p.ChatCompletion(context.Background(), req)
	if !routing.IsGatewayToolRefusal(err) {
		t.Fatalf("got %v, want a Responses tool refusal", err)
	}
	state := models.NewInspectionState(textInspection("chat.completions"))
	state.BindPrincipal("org", "key")
	state.Require(models.InspectionInput)
	dst := httptest.NewRecorder()
	guard, w := newInspectionWriter(dst, state)
	models.WriteErrorFromError(w, err)
	guard.finish()
	var body models.ErrorResponse
	if err := json.Unmarshal(dst.Body.Bytes(), &body); err != nil || dst.Code != http.StatusBadRequest || body.Error.Code != "unsupported_over_responses" || body.Error.Message != "Invalid request" {
		t.Fatalf("unexpected inspected refusal: %d %s", dst.Code, dst.Body.String())
	}
	checkHits(t, upstream, 0, 0)
}

// After a real primary 502, neither chat nor stream startup may continue to
// the last model after the first fallback locally refuses the tool settings.
func TestModelFallbackStopsAtAFallbackToolRefusal(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(map[bool]string{false: "chat", true: "stream"}[stream], func(t *testing.T) {
			runToolRefusalChain(t, refusalCase{"first fallback", stream, false, "cohere", "command-r", `"tool_choice":"required","tools":[{"type":"function","function":{"name":"f"}}]`, "unsupported_tool_policy"}, true)
		})
	}
}

// A tool refusal made no upstream call, so it is not a provider health sample;
// an upstream 400 with the same code still is.
func TestToolRefusalIsNotAProviderHealthSample(t *testing.T) {
	h, p := reconciliationHandler(t)
	h.recordProviderOutcome(context.Background(), p, time.Millisecond, models.ErrToolRefusal("invalid_tool_choice", "x"))
	if health := h.healthMonitor.GetHealth("p"); health.RequestCount != 0 || health.ErrorCount != 0 {
		t.Fatalf("after a tool refusal: requests=%d errors=%d, want none", health.RequestCount, health.ErrorCount)
	}
	h.recordProviderOutcome(context.Background(), p, time.Millisecond, models.ErrBadRequest("invalid_tool_choice", "upstream says no"))
	if health := h.healthMonitor.GetHealth("p"); health.RequestCount != 1 || health.ErrorCount != 1 {
		t.Fatalf("after an upstream 400: requests=%d errors=%d, want 1 and 1", health.RequestCount, health.ErrorCount)
	}
}
