package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestInspectedDirectCompletionPreservesOpenOrgCircuit(t *testing.T) {
	srv, wire, _ := routeR2Server(t, routeR2Options{org: routeR2Org(routeR2Policy("enforce", "block", "pii-detection", nil))})
	defer srv.asyncWorker.Stop()
	key := srv.keyStore.Get("cfg_1")
	key.KeyType = "managed"
	key.SetBalanceMicros(10_000_000)
	org := srv.TenantStore.Get("org-r2")
	org.Providers = map[string]*tenant.ProviderConfig{
		"openai": {Enabled: true, APIKey: "synthetic-org-key", Models: []string{"gpt-3.5-turbo-instruct"}},
	}
	srv.TenantStore.Set("org-r2", org)
	cfg := reconciliationConfig()
	cfg.Cooldown = time.Hour
	reg := routing.NewCircuitBreakerRegistry(cfg, nil)
	srv.handlers.healthMonitor.SetCircuitBreakerRegistry(reg)
	openReconciliationBreaker(t, reg.GetScoped("org-r2", "openai"))

	w := routeR2Send(srv, "/v1/completions", `{"model":"gpt-3.5-turbo-instruct","prompt":"clean text"}`, "a")
	paths, _ := wire.snapshot()
	var body models.ErrorResponse
	if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
		t.Fatal(err)
	}
	if len(paths) != 0 || w.Code != http.StatusServiceUnavailable || body.Error.Code != "circuit_open" ||
		body.Error.Message != "Provider circuit is open" || body.Error.Type != models.ErrTypeServer {
		t.Fatalf("upstream calls=%d status=%d body=%s", len(paths), w.Code, w.Body.String())
	}
}

func TestInspectionAdmissionRequiresLocalOrigin(t *testing.T) {
	for _, tc := range []struct {
		name, code, message string
		err                 error
	}{
		{"local-selection", "all_providers_unavailable", "All providers are unavailable", routing.ProvidersUnavailableError("uninspected-model-name")},
		{"same-code-unmarked-selection", "request_failed", "Request failed before inspected content could be released", models.ErrServiceUnavailable("uninspected-model-name")},
		{"same-code-unmarked-circuit", "request_failed", "Request failed before inspected content could be released", &models.APIError{Status: 503, Code: "circuit_open", Type: models.ErrTypeServer, Message: "uninspected-model-name"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			state := models.NewInspectionState(textInspection("test.admission"))
			state.BindPrincipal("org", "key")
			state.Require(models.InspectionInput)
			dst := httptest.NewRecorder()
			guard, w := newInspectionWriter(dst, state)
			models.WriteErrorFromError(w, tc.err)
			guard.finish()
			var body models.ErrorResponse
			if err := json.Unmarshal(dst.Body.Bytes(), &body); err != nil {
				t.Fatal(err)
			}
			if dst.Code != http.StatusServiceUnavailable || body.Error.Code != tc.code || body.Error.Message != tc.message || body.Error.Type != models.ErrTypeServer {
				t.Fatalf("status=%d body=%s", dst.Code, dst.Body.String())
			}
		})
	}
}

func TestInspectedUpstreamRejection(t *testing.T) {
	const message = "The provider is rate limiting requests. Retry after a short wait."
	bodyRejection := models.UpstreamRejection(429)
	bodyRejection.UpstreamStatus = http.StatusOK
	for _, tc := range []struct {
		name, wantCode, wantType, wantMessage, wantHeader string
		err                                               *models.APIError
	}{
		{"HTTP rejection", "provider_429", models.ErrTypeRateLimit, message, "429", models.UpstreamRejection(429)},
		{"failed HTTP 200 body", "provider_429", models.ErrTypeRateLimit, message, "200", bodyRejection},
		{"no upstream status", "provider_502", models.ErrTypeUpstream, "The provider could not complete the request.", "", models.UpstreamRejection(0)},
		{"unmarked connection error", "request_failed", models.ErrTypeServer, "Request failed before inspected content could be released", "", &models.APIError{Status: 502, Code: "provider_502"}},
		{"unmarked provider code", "request_failed", models.ErrTypeServer, "Request failed before inspected content could be released", "", &models.APIError{Status: 429, UpstreamStatus: 429, Code: "provider_429"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			marker := "provider diagnostic text"
			tc.err.Type, tc.err.Message, tc.err.Param, tc.err.RetryAfter = marker, marker, &marker, marker
			state := models.NewInspectionState(textInspection("responses.create"))
			state.BindPrincipal("org", "key")
			state.Require(models.InspectionOutput)
			dst := httptest.NewRecorder()
			guard, w := newInspectionWriter(dst, state)
			models.WriteError(w, tc.err)
			guard.finish()

			var body models.ErrorResponse
			if err := json.Unmarshal(dst.Body.Bytes(), &body); err != nil {
				t.Fatal(err)
			}
			if dst.Code != tc.err.Status || body.Error.Code != tc.wantCode || body.Error.Type != tc.wantType || body.Error.Message != tc.wantMessage || body.Error.Param != nil {
				t.Errorf("status=%d body=%s", dst.Code, dst.Body.String())
			}
			if dst.Header().Get("x-agentcc-upstream-status") != tc.wantHeader || dst.Header().Get("Retry-After") != "" {
				t.Errorf("unexpected refusal headers: %v", dst.Header())
			}
		})
	}
}

func TestInspectedResponsesPreserveProviderRejection(t *testing.T) {
	for _, tc := range []struct {
		name   string
		status int
		body   string
	}{
		{"HTTP rejection", http.StatusTooManyRequests, responsesRateLimitDiagnostic},
		{"failed HTTP 200 body", http.StatusOK, `{"object":"response","status":"failed","error":` + responsesRateLimitDiagnostic + `}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var calls atomic.Int32
			up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodPost || r.URL.Path != "/v1/responses" {
					fmt.Fprint(w, `{"data":[]}`)
					return
				}
				calls.Add(1)
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(tc.status)
				fmt.Fprint(w, tc.body)
			}))
			defer up.Close()
			policy := runtimePolicy("runtime-post", "enforce", "block", true, nil)
			srv, _ := runtimePolicyServer(t, up.URL, routeR2Org(policy), nil)
			defer srv.asyncWorker.Stop()
			rt := guardedRoute{"responses", "/v1/responses", `{"model":"gpt-5.5","stream":%v,"input":%q}`}
			control := runtimePolicySend(srv, rt, true, "a")
			if control.Code != http.StatusForbidden || errorOf(t, control).Code != "stream_guardrail_unsupported" || calls.Load() != 0 {
				t.Fatalf("output inspection should refuse streaming before dispatch: %d %s", control.Code, control.Body.String())
			}

			w := runtimePolicySend(srv, rt, false, "a")
			detail := errorOf(t, w)
			want := models.UpstreamRejection(http.StatusTooManyRequests)
			if calls.Load() != 1 || w.Code != want.Status || detail.Code != want.Code || detail.Type != want.Type || detail.Message != want.Message ||
				strings.Contains(w.Body.String(), responsesDiagnosticMarker) || w.Header().Get("x-agentcc-upstream-status") != fmt.Sprint(tc.status) {
				t.Fatalf("upstream calls=%d status=%d upstream status=%q body=%s", calls.Load(), w.Code, w.Header().Get("x-agentcc-upstream-status"), w.Body.String())
			}
		})
	}
}

func TestInspectedNativeMessagesPreserveProviderRejection(t *testing.T) {
	var calls atomic.Int32
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			fmt.Fprint(w, `{"data":[]}`)
			return
		}
		calls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusTooManyRequests)
		fmt.Fprint(w, `{"type":"error","error":{"type":"rate_limit_error","message":"`+responsesDiagnosticMarker+`"}}`)
	}))
	defer up.Close()
	policy := runtimePolicy("runtime-post", "enforce", "block", true, nil)
	srv, _ := runtimePolicyServer(t, up.URL, routeR2Org(policy), nil)
	defer srv.asyncWorker.Stop()
	rt := guardedRoute{"messages native", "/v1/messages", `{"model":"claude-sonnet-5-5","stream":%v,"max_tokens":16,"messages":[{"role":"user","content":%q}]}`}

	w := runtimePolicySend(srv, rt, false, "a")
	// The native route writes an Anthropic envelope through anthropicfmt.WriteAPIError,
	// which takes the inspected rejection from inspectionWriter.GuardrailError and
	// carries the gateway code in error.code. It sets no x-agentcc-upstream-status.
	payload := decodeAnthropicError(t, w.Body.String())
	want := models.UpstreamRejection(http.StatusTooManyRequests)
	if calls.Load() != 1 || w.Code != http.StatusTooManyRequests || payload.Error.Type != "rate_limit_error" ||
		payload.Error.Code == nil || *payload.Error.Code != "provider_429" || payload.Error.Message != want.Message ||
		strings.Contains(w.Body.String(), responsesDiagnosticMarker) {
		t.Fatalf("upstream calls=%d status=%d body=%s", calls.Load(), w.Code, w.Body.String())
	}
}

func TestInspectedCompletionMasksForgedUpstreamAdmissionCodes(t *testing.T) {
	for _, code := range []string{"circuit_open", "all_providers_unavailable"} {
		t.Run(code, func(t *testing.T) {
			var calls atomic.Int32
			up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodPost {
					fmt.Fprint(w, `{"data":[]}`)
					return
				}
				calls.Add(1)
				w.WriteHeader(http.StatusServiceUnavailable)
				fmt.Fprintf(w, `{"error":{"code":%q,"type":"server_error","message":"uninspected-provider-body"}}`, code)
			}))
			defer up.Close()
			srv, _ := runtimePolicyServer(t, up.URL, routeR2Org(runtimePolicy("runtime-post", "enforce", "block", true, nil)), nil)
			defer srv.asyncWorker.Stop()
			rt := guardedRoute{"completion", "/v1/completions", `{"model":"gpt-5.5","stream":%v,"prompt":%q}`}
			w := runtimePolicySend(srv, rt, false, "a")
			var body models.ErrorResponse
			if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
				t.Fatal(err)
			}
			// The OpenAI adapter maps a vendor 503 to 502; neither its code nor its body is trusted.
			if calls.Load() != 1 || w.Code != http.StatusBadGateway || body.Error.Code != "request_failed" || strings.Contains(w.Body.String(), "uninspected-provider-body") {
				t.Fatalf("upstream calls=%d status=%d body=%s", calls.Load(), w.Code, w.Body.String())
			}
		})
	}
}
