package server

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	catalogdata "github.com/futureagi/agentcc-gateway/catalog"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestGroqCompletionsNonStreamAndMetadataStripping(t *testing.T) {
	var completionHits, chatHits atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/v1/ocr", "/v1/images/generations":
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusNotFound)
			_, _ = io.WriteString(w, `{"error":{"message":"Unknown request URL: `+r.URL.Path+`","type":"invalid_request_error","code":"unknown_url"}}`)
		case "/v1/completions":
			completionHits.Add(1)
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusNotFound)
			_, _ = io.WriteString(w, `{"error":{"message":"Unknown request URL: POST /openai/v1/completions","type":"invalid_request_error","code":"unknown_url"}}`)
		case "/v1/chat/completions":
			chatHits.Add(1)
			raw, _ := io.ReadAll(r.Body)
			var payload map[string]any
			if err := json.Unmarshal(raw, &payload); err != nil {
				w.WriteHeader(http.StatusBadRequest)
				return
			}
			if _, hasMeta := payload["metadata"]; hasMeta {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusBadRequest)
				_, _ = io.WriteString(w, `{"error":{"message":"metadata is not supported with this model","type":"invalid_request_error"}}`)
				return
			}
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{"id":"chatcmpl-groq","object":"chat.completion","created":1700000000,"model":"llama-3.1-8b-instant","choices":[{"index":0,"message":{"role":"assistant","content":"hello from groq"},"finish_reason":"stop"}],"usage":{"prompt_tokens":4,"completion_tokens":3,"total_tokens":7}}`)
		default:
			http.NotFound(w, r)
		}
	}))
	t.Cleanup(upstream.Close)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Providers["groq"] = config.ProviderConfig{
		BaseURL:   upstream.URL,
		APIKey:    "gsk-test-placeholder",
		APIFormat: "openai",
		Type:      "groq",
		Models:    []string{"llama-3.1-8b-instant"},
	}
	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	ks := auth.NewKeyStore(cfg.Auth)
	k, rawKey := ks.Create("groq-caller", "owner", nil, nil, map[string]string{"org_id": "org-groq"})
	k.KeyType = "internal"
	ts := tenant.NewStore()
	srv := New(cfg, "", reg, pipeline.NewEngine(authplugin.New(ks, true)), ks, nil, nil, nil, testModelDBPtr(), ts, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)

	t.Run("non-stream /v1/completions translates to chat completions", func(t *testing.T) {
		w := callerAPIReq(t, srv, http.MethodPost, "/v1/completions", rawKey,
			`{"model":"llama-3.1-8b-instant","prompt":"Say hi","stream":false}`)
		if w.Code != http.StatusOK {
			t.Fatalf("status = %d, want 200; body=%s", w.Code, w.Body.String())
		}
		if completionHits.Load() != 0 {
			t.Fatalf("upstream /v1/completions hits = %d, want 0", completionHits.Load())
		}
		if chatHits.Load() != 1 {
			t.Fatalf("upstream /v1/chat/completions hits = %d, want 1", chatHits.Load())
		}
		var resp models.CompletionResponse
		if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
			t.Fatalf("decode response: %v", err)
		}
		if resp.Object != "text_completion" || len(resp.Choices) != 1 || resp.Choices[0].Text != "hello from groq" {
			t.Fatalf("unexpected completion response: %+v", resp)
		}
	})

	t.Run("an endpoint Groq does not have is the request's error", func(t *testing.T) {
		for path, body := range map[string]string{
			"/v1/ocr":                `{"model":"llama-3.1-8b-instant","document":{"type":"document_url","document_url":"https://example.com/a.pdf"}}`,
			"/v1/images/generations": `{"model":"llama-3.1-8b-instant","prompt":"a cat"}`,
		} {
			w := callerAPIReq(t, srv, http.MethodPost, path, rawKey, body)
			if w.Code != http.StatusBadRequest || !strings.Contains(w.Body.String(), `"code":"route_not_supported_upstream"`) || strings.Contains(w.Body.String(), "api_format") {
				t.Errorf("%s: %d %s, want a 400 route_not_supported_upstream", path, w.Code, w.Body.String())
			}
		}
	})

	t.Run("chat request body metadata is stripped before forwarding to Groq", func(t *testing.T) {
		w := callerAPIReq(t, srv, http.MethodPost, "/v1/chat/completions", rawKey,
			`{"model":"llama-3.1-8b-instant","messages":[{"role":"user","content":"hi"}],"metadata":{"session_id":"sess-groq-1","env":"test"}}`)
		if w.Code != http.StatusOK {
			t.Fatalf("status = %d, want 200; body=%s", w.Code, w.Body.String())
		}
	})
}

func TestListAndGetModelsFilterShutDownModels(t *testing.T) {
	cal, err := catalogdata.Deprecations()
	if err != nil {
		t.Fatalf("load deprecations: %v", err)
	}

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL:   "https://api.openai.com/v1",
		APIKey:    "sk-test-placeholder",
		APIFormat: "openai",
		Models:    []string{"gpt-5-mini", "gpt-image-1-mini", "gpt-6.1-terra"},
	}
	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	ks := auth.NewKeyStore(cfg.Auth)
	byokKey, byokRaw := ks.Create("byok-caller", "owner", nil, nil, map[string]string{"org_id": "org-models"})
	byokKey.KeyType = "byok"
	azureKey, azureRaw := ks.Create("azure-caller", "owner", nil, nil, map[string]string{"org_id": "org-azure"})
	azureKey.KeyType = "byok"
	internalKey, internalRaw := ks.Create("internal-caller", "owner", nil, nil, map[string]string{"org_id": "org-models"})
	internalKey.KeyType = "internal"

	ts := tenant.NewStore()
	ts.Set("org-models", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"openai": {
				Enabled:   true,
				APIKey:    "sk-org-placeholder",
				BaseURL:   "https://api.openai.com/v1",
				APIFormat: "openai",
				Models:    []string{"gpt-5-mini", "gpt-image-1-mini", "gpt-6.1-terra"},
			},
		},
	})
	ts.Set("org-azure", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"azure-eastus": {
				Enabled:   true,
				APIKey:    "az-org-placeholder",
				BaseURL:   "https://acme.openai.azure.com",
				APIFormat: "azure",
				Models:    []string{"gpt-5-mini", "gpt-image-1-mini"},
			},
		},
	})

	srv := New(cfg, "", reg, pipeline.NewEngine(authplugin.New(ks, true)), ks, nil, nil, nil, testModelDBPtr(), ts, nil)
	releaseTestServer(t, srv)
	srv.handlers.deprecations = cal
	srv.ready.Store(true)

	listIDs := func(rawKey string) map[string]bool {
		t.Helper()
		w := callerAPIReq(t, srv, http.MethodGet, "/v1/models", rawKey, nil)
		if w.Code != http.StatusOK {
			t.Fatalf("GET /v1/models status = %d, body=%s", w.Code, w.Body.String())
		}
		var resp models.EnrichedModelListResponse
		if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
			t.Fatalf("decode: %v", err)
		}
		out := make(map[string]bool, len(resp.Data))
		for _, m := range resp.Data {
			out[m.ID] = true
		}
		return out
	}

	// Ended at OpenAI: one that the gateway still sends, one that it refuses.
	for _, ended := range []string{"gpt-5-mini", "gpt-image-1-mini"} {
		t.Run("scoped org openai excludes shut-down "+ended, func(t *testing.T) {
			ids := listIDs(byokRaw)
			if ids[ended] {
				t.Fatalf("shut-down %s appeared in scoped GET /v1/models: %v", ended, ids)
			}
			if !ids["gpt-6.1-terra"] {
				t.Fatalf("active gpt-6.1-terra missing from scoped GET /v1/models: %v", ids)
			}
			w := callerAPIReq(t, srv, http.MethodGet, "/v1/models/"+ended, byokRaw, nil)
			if w.Code != http.StatusNotFound {
				t.Fatalf("GET /v1/models/%s status = %d, want 404; body=%s", ended, w.Code, w.Body.String())
			}
		})

		t.Run("scoped org azure keeps "+ended+" before Azure shutdown date", func(t *testing.T) {
			ids := listIDs(azureRaw)
			if !ids[ended] {
				t.Fatalf("azure %s (shuts down there in 2027) was filtered out: %v", ended, ids)
			}
		})

		t.Run("unscoped internal key excludes shut-down "+ended, func(t *testing.T) {
			ids := listIDs(internalRaw)
			if ids[ended] {
				t.Fatalf("shut-down %s appeared in unscoped GET /v1/models: %v", ended, ids)
			}
			if !ids["gpt-6.1-terra"] {
				t.Fatalf("active gpt-6.1-terra missing from unscoped GET /v1/models: %v", ids)
			}
			w := callerAPIReq(t, srv, http.MethodGet, "/v1/models/"+ended, internalRaw, nil)
			if w.Code != http.StatusNotFound {
				t.Fatalf("unscoped GET /v1/models/%s status = %d, want 404; body=%s", ended, w.Code, w.Body.String())
			}
		})
	}
}

func TestGoogleInvalidAPIKeyClassifiedConsistentlyAcrossChatAndEmbeddings(t *testing.T) {
	const googleKeyObj = `{"error":{"code":400,"message":"API key not valid. Please pass a valid API key.","status":"INVALID_ARGUMENT"}}`
	const googleKeyArr = `[` + googleKeyObj + `]`
	const googleBadParam = `{"error":{"code":400,"message":"Invalid value at 'contents': missing required field","status":"INVALID_ARGUMENT"}}`

	var returnNonAuth atomic.Bool
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadRequest)
		if returnNonAuth.Load() {
			_, _ = io.WriteString(w, googleBadParam)
			return
		}
		switch {
		case strings.HasSuffix(r.URL.Path, "/chat/completions"):
			_, _ = io.WriteString(w, googleKeyArr)
		case strings.HasSuffix(r.URL.Path, "/embeddings"):
			_, _ = io.WriteString(w, googleKeyObj)
		case strings.Contains(r.URL.Path, ":generateContent") || strings.Contains(r.URL.Path, ":embedContent"):
			_, _ = io.WriteString(w, googleKeyObj)
		default:
			_, _ = io.WriteString(w, googleKeyObj)
		}
	}))
	t.Cleanup(upstream.Close)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Providers["google-compat"] = config.ProviderConfig{
		BaseURL:   upstream.URL,
		APIKey:    "bad-google-key",
		APIFormat: "openai",
		Models:    []string{"gemini-2.5-flash", "text-embedding-004"},
	}
	cfg.Providers["google-native"] = config.ProviderConfig{
		BaseURL:   upstream.URL,
		APIKey:    "bad-google-key",
		APIFormat: "gemini",
		Models:    []string{"gemini-2.5-pro", "gemini-embedding-001"},
	}
	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	ks := auth.NewKeyStore(cfg.Auth)
	k, rawKey := ks.Create("google-tester", "owner", nil, nil, map[string]string{"org_id": "org-google"})
	k.KeyType = "internal"
	ts := tenant.NewStore()
	srv := New(cfg, "", reg, pipeline.NewEngine(authplugin.New(ks, true)), ks, nil, nil, nil, testModelDBPtr(), ts, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)

	assertProviderAuthFailed := func(t *testing.T, w *httptest.ResponseRecorder, wantProvider string) {
		t.Helper()
		if w.Code != http.StatusBadGateway {
			t.Fatalf("status = %d, want 502; body=%s", w.Code, w.Body.String())
		}
		var body struct {
			Error struct {
				Type     string         `json:"type"`
				Code     string         `json:"code"`
				Message  string         `json:"message"`
				Metadata map[string]any `json:"metadata"`
			} `json:"error"`
		}
		if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
			t.Fatalf("decode error: %v", err)
		}
		if body.Error.Code != codeProviderAuthFailed || body.Error.Type != models.ErrTypeUpstream {
			t.Fatalf("error = (%q, %q), want (%q, %q)", body.Error.Type, body.Error.Code, models.ErrTypeUpstream, codeProviderAuthFailed)
		}
		if body.Error.Metadata["error_class"] != routing.ClientClassProviderAuth {
			t.Fatalf("error_class = %v, want %q", body.Error.Metadata["error_class"], routing.ClientClassProviderAuth)
		}
		if body.Error.Metadata["provider"] != wantProvider {
			t.Fatalf("provider = %v, want %q", body.Error.Metadata["provider"], wantProvider)
		}
		if body.Error.Metadata["provider_status"] != float64(400) {
			t.Fatalf("provider_status = %v, want 400", body.Error.Metadata["provider_status"])
		}
		if _, leaked := body.Error.Metadata["provider_message"]; leaked {
			t.Fatalf("provider_message must be withheld on provider_auth_failed: %v", body.Error.Metadata)
		}
	}

	t.Run("openai-compat chat array envelope", func(t *testing.T) {
		w := callerAPIReq(t, srv, http.MethodPost, "/v1/chat/completions", rawKey,
			`{"model":"gemini-2.5-flash","messages":[{"role":"user","content":"hi"}]}`)
		assertProviderAuthFailed(t, w, "google-compat")
	})

	t.Run("openai-compat embeddings object envelope", func(t *testing.T) {
		w := callerAPIReq(t, srv, http.MethodPost, "/v1/embeddings", rawKey,
			`{"model":"text-embedding-004","input":"hello"}`)
		assertProviderAuthFailed(t, w, "google-compat")
	})

	t.Run("native gemini chat", func(t *testing.T) {
		w := callerAPIReq(t, srv, http.MethodPost, "/v1/chat/completions", rawKey,
			`{"model":"gemini-2.5-pro","messages":[{"role":"user","content":"hi"}]}`)
		assertProviderAuthFailed(t, w, "google-native")
	})

	t.Run("native gemini embeddings", func(t *testing.T) {
		w := callerAPIReq(t, srv, http.MethodPost, "/v1/embeddings", rawKey,
			`{"model":"gemini-embedding-001","input":"hello"}`)
		assertProviderAuthFailed(t, w, "google-native")
	})

	t.Run("ordinary 400 stays 400 and is not misclassified as auth", func(t *testing.T) {
		returnNonAuth.Store(true)
		defer returnNonAuth.Store(false)
		w := callerAPIReq(t, srv, http.MethodPost, "/v1/chat/completions", rawKey,
			`{"model":"gemini-2.5-flash","messages":[{"role":"user","content":"hi"}]}`)
		if w.Code != http.StatusBadRequest {
			t.Fatalf("non-auth 400 status = %d, want 400; body=%s", w.Code, w.Body.String())
		}
		if strings.Contains(w.Body.String(), codeProviderAuthFailed) {
			t.Fatalf("non-auth 400 misclassified as provider_auth_failed: %s", w.Body.String())
		}
	})
}

func TestGetCallerKeyIncludesOrgKeyBudgetsByNameAndPrefix(t *testing.T) {
	up := startHookUpstream(t, 0)
	srv, ks, ts := newCallerAPITestServer(t, up.URL)

	namedKey, rawNamed := ks.Create("e2e-test-key", "alice", nil, nil, map[string]string{"org_id": "org-named"})
	prefixKey, rawPrefix := ks.Create("prefix-key", "bob", nil, nil, map[string]string{"org_id": "org-prefix"})
	disabledKey, rawDisabled := ks.Create("disabled-budget-key", "carol", nil, nil, map[string]string{"org_id": "org-off"})

	hardTrue := true
	hardFalse := false
	ts.Set("org-named", &tenant.OrgConfig{
		Budgets: &tenant.BudgetsConfig{
			Enabled:       true,
			DefaultPeriod: "daily",
			Keys: map[string]*tenant.BudgetLevelConfig{
				"e2e-test-key": {Limit: 0.50, Hard: &hardTrue},
			},
		},
	})
	ts.Set("org-prefix", &tenant.OrgConfig{
		Budgets: &tenant.BudgetsConfig{
			Enabled: true,
			Keys: map[string]*tenant.BudgetLevelConfig{
				prefixKey.KeyPrefix: {Limit: 15.0, Period: "weekly", Hard: &hardFalse},
			},
		},
	})
	ts.Set("org-off", &tenant.OrgConfig{
		Budgets: &tenant.BudgetsConfig{
			Enabled: false,
			Keys: map[string]*tenant.BudgetLevelConfig{
				disabledKey.Name: {Limit: 5.0, Period: "daily", Hard: &hardTrue},
			},
		},
	})

	t.Run("matches org-config key budget stored by key name", func(t *testing.T) {
		w := callerAPIReq(t, srv, http.MethodGet, "/v1/key", rawNamed, nil)
		if w.Code != http.StatusOK {
			t.Fatalf("status = %d, want 200; body=%s", w.Code, w.Body.String())
		}
		var resp struct {
			Data callerKeyInfo `json:"data"`
		}
		if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
			t.Fatalf("decode: %v", err)
		}
		if resp.Data.ID != namedKey.ID || resp.Data.Budget == nil {
			t.Fatalf("expected budget populated for key %q, got %+v", namedKey.Name, resp.Data)
		}
		if resp.Data.Budget.LimitUSD != 0.50 || resp.Data.Budget.Period != "daily" ||
			resp.Data.Budget.Currency != "USD" || !resp.Data.Budget.Hard || resp.Data.Budget.Action != "block" {
			t.Fatalf("unexpected budget: %+v", resp.Data.Budget)
		}
	})

	t.Run("matches org-config key budget stored by key prefix", func(t *testing.T) {
		w := callerAPIReq(t, srv, http.MethodGet, "/v1/key", rawPrefix, nil)
		if w.Code != http.StatusOK {
			t.Fatalf("status = %d, want 200; body=%s", w.Code, w.Body.String())
		}
		var resp struct {
			Data callerKeyInfo `json:"data"`
		}
		if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
			t.Fatalf("decode: %v", err)
		}
		if resp.Data.Budget == nil || resp.Data.Budget.LimitUSD != 15.0 ||
			resp.Data.Budget.Period != "weekly" || resp.Data.Budget.Hard || resp.Data.Budget.Action != "warn" {
			t.Fatalf("unexpected prefix budget: %+v", resp.Data.Budget)
		}
	})

	t.Run("omits budget when org budgets are disabled", func(t *testing.T) {
		w := callerAPIReq(t, srv, http.MethodGet, "/v1/key", rawDisabled, nil)
		if w.Code != http.StatusOK {
			t.Fatalf("status = %d, want 200; body=%s", w.Code, w.Body.String())
		}
		var resp struct {
			Data callerKeyInfo `json:"data"`
		}
		if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
			t.Fatalf("decode: %v", err)
		}
		if resp.Data.Budget != nil {
			t.Fatalf("disabled org budgets must not appear in GET /v1/key: %+v", resp.Data.Budget)
		}
	})
}

func TestInvalidGuardrailPolicyRejectedWithoutActiveGuardrails(t *testing.T) {
	newTestServer := func(t *testing.T, withEmptyGuardrailPlugin bool) (*Server, string, *atomic.Int32) {
		t.Helper()
		var upstreamCalls atomic.Int32
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			// Ignore background GET /v1/models connectivity probes from NewRegistry.
			if r.Method != http.MethodPost {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = io.WriteString(w, `{"data":[]}`)
				return
			}
			upstreamCalls.Add(1)
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{"id":"chatcmpl-1","object":"chat.completion","model":"gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}`)
		}))
		t.Cleanup(upstream.Close)

		cfg := config.DefaultConfig()
		cfg.Auth.Enabled = true
		cfg.Providers["openai"] = config.ProviderConfig{
			BaseURL:   upstream.URL,
			APIKey:    "sk-test",
			APIFormat: "openai",
			Models:    []string{"gpt-4o"},
		}
		reg, err := providers.NewRegistry(cfg)
		if err != nil {
			t.Fatalf("NewRegistry: %v", err)
		}
		ks := auth.NewKeyStore(cfg.Auth)
		k, rawKey := ks.Create("caller", "owner", nil, nil, map[string]string{"org_id": "org-gp"})
		k.KeyType = "internal"
		ts := tenant.NewStore()
		ts.Set("org-gp", &tenant.OrgConfig{Cache: &tenant.CacheConfig{Enabled: true}})

		plugins := []pipeline.Plugin{
			authplugin.New(ks, true),
			cacheplugin.NewFromStore(cache.NewStore(16), time.Minute),
		}
		var grEngine *guardrails.Engine
		var polStore *policy.Store
		if withEmptyGuardrailPlugin {
			grEngine = guardrails.NewEngine(config.GuardrailsConfig{Enabled: true}, nil)
			polStore = policy.NewStore()
			plugins = append(plugins, guardrails.NewPlugin(grEngine, nil, nil, polStore, ts))
		}
		srv := New(cfg, "", reg, pipeline.NewEngine(plugins...), ks, grEngine, polStore, nil, testModelDBPtr(), ts, nil)
		releaseTestServer(t, srv)
		srv.ready.Store(true)
		return srv, rawKey, &upstreamCalls
	}

	const chatBody = `{"model":"gpt-4o","messages":[{"role":"user","content":"hello"}]}`

	for _, tc := range []struct {
		name            string
		withEmptyPlugin bool
	}{
		{"guardrail plugin disabled", false},
		{"guardrail plugin enabled with zero static rules", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv, rawKey, calls := newTestServer(t, tc.withEmptyPlugin)

			// Warm cache with a valid request first to ensure invalid policy cannot hit cache either.
			if w := callerAPIReq(t, srv, http.MethodPost, "/v1/chat/completions", rawKey, chatBody,
				"X-Guardrail-Policy", "log-only"); w.Code != http.StatusOK {
				t.Fatalf("valid X-Guardrail-Policy status = %d, want 200; body=%s", w.Code, w.Body.String())
			}
			callsBeforeBad := calls.Load()

			for headerName, headerVal := range map[string]string{
				"X-Guardrail-Policy":         "bogus-policy",
				"X-Agentcc-Guardrail-Policy": "bogus-policy",
				"X-Agentcc-Config":           `{"guardrail-policy":"bogus-policy"}`,
			} {
				req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(chatBody))
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set("Authorization", "Bearer "+rawKey)
				req.Header.Set(headerName, headerVal)
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, req)
				if w.Code != http.StatusBadRequest {
					t.Fatalf("%s=%q status = %d, want 400; body=%s", headerName, headerVal, w.Code, w.Body.String())
				}
				if !strings.Contains(w.Body.String(), "invalid_policy") || !strings.Contains(w.Body.String(), "invalid X-Guardrail-Policy value") {
					t.Fatalf("%s=%q unexpected error body: %s", headerName, headerVal, w.Body.String())
				}
			}
			if calls.Load() != callsBeforeBad {
				t.Fatalf("upstream called %d extra times on invalid X-Guardrail-Policy", calls.Load()-callsBeforeBad)
			}
		})
	}
}
