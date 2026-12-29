package server

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestAutoFallbackOnProvider400_401_402_404AndChargeEvidence(t *testing.T) {
	const (
		orgID  = "org-auto-fb"
		rawKey = "sk-agentcc-autofb-0123456789abcdef0123456789"
	)

	cases := []struct {
		name           string
		primaryFormat  string
		primaryStatus  int
		primaryBody    string
		wantFallback   bool
		wantHTTPStatus int
	}{
		{
			name:           "openai 401 invalid_api_key falls back and reports charge",
			primaryFormat:  "openai",
			primaryStatus:  http.StatusUnauthorized,
			primaryBody:    `{"error":{"message":"Incorrect API key provided","type":"invalid_request_error","code":"invalid_api_key"}}`,
			wantFallback:   true,
			wantHTTPStatus: http.StatusOK,
		},
		{
			name:           "mistral 400 invalid model falls back and reports charge",
			primaryFormat:  "openai",
			primaryStatus:  http.StatusBadRequest,
			primaryBody:    `{"error":{"message":"Invalid model: mistral-tiny-bad","type":"invalid_model","code":"1500"}}`,
			wantFallback:   true,
			wantHTTPStatus: http.StatusOK,
		},
		{
			name:           "mistral 402 no budget falls back and reports charge",
			primaryFormat:  "openai",
			primaryStatus:  http.StatusPaymentRequired,
			primaryBody:    `{"error":{"message":"No API budget configured","type":"billing_error","code":"billing_no_api_budget_configured"}}`,
			wantFallback:   true,
			wantHTTPStatus: http.StatusOK,
		},
		{
			name:           "cohere 404 falls back and reports charge",
			primaryFormat:  "cohere",
			primaryStatus:  http.StatusNotFound,
			primaryBody:    `{"message":"model 'cohere-cheap' not found"}`,
			wantFallback:   true,
			wantHTTPStatus: http.StatusOK,
		},
		{
			name:           "gemini 400 invalid api key falls back and reports charge",
			primaryFormat:  "gemini",
			primaryStatus:  http.StatusBadRequest,
			primaryBody:    `{"error":{"code":400,"message":"API key not valid. Please pass a valid API key.","status":"INVALID_ARGUMENT"}}`,
			wantFallback:   true,
			wantHTTPStatus: http.StatusOK,
		},
		{
			name:           "genuine client payload 400 does not fall back and keeps auto headers",
			primaryFormat:  "openai",
			primaryStatus:  http.StatusBadRequest,
			primaryBody:    `{"error":{"message":"temperature must be between 0 and 2","type":"invalid_request_error","param":"temperature","code":"invalid_value"}}`,
			wantFallback:   false,
			wantHTTPStatus: http.StatusBadRequest,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var primaryCalls, fallbackCalls atomic.Int32
			primarySrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodPost {
					w.Header().Set("Content-Type", "application/json")
					_, _ = w.Write([]byte(`{"object":"list","data":[]}`))
					return
				}
				primaryCalls.Add(1)
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(tc.primaryStatus)
				_, _ = w.Write([]byte(tc.primaryBody))
			}))
			t.Cleanup(primarySrv.Close)

			fallbackSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodPost {
					w.Header().Set("Content-Type", "application/json")
					_, _ = w.Write([]byte(`{"object":"list","data":[]}`))
					return
				}
				fallbackCalls.Add(1)
				w.Header().Set("Content-Type", "application/json")
				_, _ = w.Write([]byte(`{"id":"chatcmpl-fb","object":"chat.completion","created":1,"model":"openai/gpt-4o-mini","choices":[{"index":0,"message":{"role":"assistant","content":"hello"},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15,"cost":0.000010}}`))
			}))
			t.Cleanup(fallbackSrv.Close)

			off := false
			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			cfg.Auth.Keys = []config.AuthKeyConfig{
				{Name: "customer", Key: rawKey, Owner: orgID, KeyType: "byok", Metadata: map[string]string{"org_id": orgID}},
			}
			cfg.Routing.Failover = config.FailoverConfig{
				Enabled:       true,
				MaxAttempts:   3,
				OnStatusCodes: []int{429, 500, 502, 503, 504},
			}
			primaryURL := primarySrv.URL + "/v1"
			if tc.primaryFormat == "cohere" || tc.primaryFormat == "gemini" {
				primaryURL = primarySrv.URL
			}
			cfg.Providers["primary-prov"] = config.ProviderConfig{
				BaseURL: primaryURL, APIKey: "node-bad", APIFormat: tc.primaryFormat, Models: []string{"primary-cheap"}, AutoDiscover: &off,
			}
			cfg.Providers["openrouter"] = config.ProviderConfig{
				BaseURL: fallbackSrv.URL + "/v1", APIKey: "node-good", APIFormat: "openai", Models: []string{"openai/gpt-4o-mini"}, AutoDiscover: &off,
			}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatalf("NewRegistry: %v", err)
			}
			ks := auth.NewKeyStore(cfg.Auth)
			tenants := tenant.NewStore()
			tenants.Set(orgID, &tenant.OrgConfig{
				Providers: map[string]*tenant.ProviderConfig{
					"primary-prov": {
						APIKey:    "sk-bad-primary",
						APIFormat: tc.primaryFormat,
						Models:    []string{"primary-cheap"},
						Enabled:   true,
					},
					"openrouter": {
						APIKey:    "sk-good-fallback",
						APIFormat: "openai",
						Models:    []string{"openai/gpt-4o-mini"},
						Enabled:   true,
					},
				},
				CostTracking: &tenant.CostTrackingConfig{
					Enabled: true,
					CustomPricing: map[string]*tenant.CustomPricing{
						"primary-cheap": {InputPerMTok: 0.05, OutputPerMTok: 0.10},
					},
				},
			})

			mdb := testModelDBPtr()
			cp := costplugin.New(true, mdb.Load, tenants, nil)
			cp.SetReportedCostVendors(func(rc *models.RequestContext) string { return rc.Provider })
			engine := pipeline.NewEngine(authplugin.New(ks, true), cp)
			srv := New(cfg, "", registry, engine, ks, nil, nil, nil, mdb, tenants, nil)
			releaseTestServer(t, srv)

			body, _ := json.Marshal(map[string]any{
				"model":    "auto",
				"messages": []map[string]string{{"role": "user", "content": "Say hello."}},
			})
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(body))
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set("Authorization", "Bearer "+rawKey)
			req.Header.Set("x-agentcc-auto-preference", "cost")

			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)

			if w.Code != tc.wantHTTPStatus {
				t.Fatalf("status = %d, want %d; body=%s", w.Code, tc.wantHTTPStatus, w.Body.String())
			}
			if primaryCalls.Load() != 1 {
				t.Errorf("primaryCalls = %d, want 1", primaryCalls.Load())
			}
			if got := w.Header().Get("x-agentcc-auto-model"); got != "primary-cheap" {
				t.Errorf("x-agentcc-auto-model = %q, want primary-cheap", got)
			}
			if w.Header().Get("x-agentcc-auto-tier") == "" || w.Header().Get("x-agentcc-auto-reason") == "" {
				t.Errorf("missing auto diagnostic headers: tier=%q reason=%q",
					w.Header().Get("x-agentcc-auto-tier"), w.Header().Get("x-agentcc-auto-reason"))
			}

			if !tc.wantFallback {
				if fallbackCalls.Load() != 0 {
					t.Errorf("fallbackCalls = %d, want 0 for client payload 400", fallbackCalls.Load())
				}
				return
			}

			if fallbackCalls.Load() != 1 {
				t.Errorf("fallbackCalls = %d, want 1", fallbackCalls.Load())
			}
			if got := w.Header().Get("x-agentcc-fallback-used"); got != "true" {
				t.Errorf("x-agentcc-fallback-used = %q, want true", got)
			}
			if got := w.Header().Get("x-agentcc-model-used"); got != "openai/gpt-4o-mini" {
				t.Errorf("x-agentcc-model-used = %q, want openai/gpt-4o-mini", got)
			}
			if got := w.Header().Get("x-agentcc-cost"); got != "0.000010" {
				t.Errorf("x-agentcc-cost = %q, want 0.000010", got)
			}
			if got := w.Header().Get("x-agentcc-cost-source"); got != "provider_reported" {
				t.Errorf("x-agentcc-cost-source = %q, want provider_reported", got)
			}
			if got := w.Header().Get("x-agentcc-charge-known"); got != "true" {
				t.Errorf("x-agentcc-charge-known = %q, want true", got)
			}
			if got := w.Header().Get("x-agentcc-charge"); got != "0.000010" {
				t.Errorf("x-agentcc-charge = %q, want 0.000010", got)
			}
			if got := w.Header().Get("x-agentcc-charge-billable"); got != "true" {
				t.Errorf("x-agentcc-charge-billable = %q, want true", got)
			}
		})
	}
}

func TestAutoAllCandidatesFailPreservesAutoDiagnosticHeaders(t *testing.T) {
	const (
		orgID  = "org-auto-allfail"
		rawKey = "sk-agentcc-autoallfail-0123456789abcdef012345"
	)

	var p1Calls, p2Calls atomic.Int32
	p1Srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"object":"list","data":[]}`))
			return
		}
		p1Calls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusUnauthorized)
		_, _ = w.Write([]byte(`{"error":{"message":"Incorrect API key provided","type":"invalid_request_error","code":"invalid_api_key"}}`))
	}))
	t.Cleanup(p1Srv.Close)

	p2Srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"object":"list","data":[]}`))
			return
		}
		p2Calls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusPaymentRequired)
		_, _ = w.Write([]byte(`{"error":{"message":"No API budget configured","type":"billing_error","code":"billing_no_api_budget_configured"}}`))
	}))
	t.Cleanup(p2Srv.Close)

	off := false
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Name: "customer", Key: rawKey, Owner: orgID, KeyType: "byok", Metadata: map[string]string{"org_id": orgID}},
	}
	cfg.Providers["p1"] = config.ProviderConfig{BaseURL: p1Srv.URL + "/v1", APIKey: "node-1", APIFormat: "openai", Models: []string{"cheap-1"}, AutoDiscover: &off}
	cfg.Providers["p2"] = config.ProviderConfig{BaseURL: p2Srv.URL + "/v1", APIKey: "node-2", APIFormat: "openai", Models: []string{"cheap-2"}, AutoDiscover: &off}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	ks := auth.NewKeyStore(cfg.Auth)
	tenants := tenant.NewStore()
	tenants.Set(orgID, &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"p1": {APIKey: "sk-bad-1", APIFormat: "openai", Models: []string{"cheap-1"}, Enabled: true},
			"p2": {APIKey: "sk-bad-2", APIFormat: "openai", Models: []string{"cheap-2"}, Enabled: true},
		},
		CostTracking: &tenant.CostTrackingConfig{
			Enabled: true,
			CustomPricing: map[string]*tenant.CustomPricing{
				"cheap-1": {InputPerMTok: 0.05, OutputPerMTok: 0.10},
				"cheap-2": {InputPerMTok: 0.50, OutputPerMTok: 1.00},
			},
		},
	})

	mdb := testModelDBPtr()
	engine := pipeline.NewEngine(authplugin.New(ks, true), costplugin.New(true, mdb.Load, tenants, nil))
	srv := New(cfg, "", registry, engine, ks, nil, nil, nil, mdb, tenants, nil)
	releaseTestServer(t, srv)

	body, _ := json.Marshal(map[string]any{
		"model":    "auto",
		"messages": []map[string]string{{"role": "user", "content": "Say hello."}},
	})
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+rawKey)
	req.Header.Set("x-agentcc-auto-preference", "cost")

	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusBadGateway {
		t.Fatalf("status = %d, want 502 (primary provider_auth_failed after exhausting fallbacks); body=%s", w.Code, w.Body.String())
	}
	if p1Calls.Load() != 1 || p2Calls.Load() != 1 {
		t.Fatalf("calls p1=%d p2=%d, want 1 and 1", p1Calls.Load(), p2Calls.Load())
	}
	if got := w.Header().Get("x-agentcc-auto-model"); got != "cheap-1" {
		t.Errorf("x-agentcc-auto-model = %q, want cheap-1", got)
	}
	if w.Header().Get("x-agentcc-auto-tier") == "" || w.Header().Get("x-agentcc-auto-reason") == "" {
		t.Errorf("missing auto diagnostic headers when all candidates fail: tier=%q reason=%q",
			w.Header().Get("x-agentcc-auto-tier"), w.Header().Get("x-agentcc-auto-reason"))
	}
}
