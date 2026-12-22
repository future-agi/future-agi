package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestRouterWildcardParamPrecedenceAndCanonicalSafety(t *testing.T) {
	rt := NewRouter()
	rt.Handle("GET", "/v1/models", dummyHandler("list"))
	rt.Handle("GET", "/v1/models/special", dummyHandler("static_sibling"))
	rt.Handle("GET", "/v1/models/{id}/endpoints", dummyHandler("param_sibling"))
	rt.Handle("GET", "/v1/models/{model...}", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		w.Write([]byte("model=" + r.URL.Query().Get("model")))
	})

	cases := []struct {
		method   string
		path     string
		wantCode int
		wantBody string
	}{
		{"GET", "/v1/models", http.StatusOK, "list"},
		{"GET", "/v1/models/special", http.StatusOK, "static_sibling"},
		{"GET", "/v1/models/foo/endpoints", http.StatusOK, "param_sibling"},
		{"GET", "/v1/models/auto", http.StatusOK, "model=auto"},
		{"GET", "/v1/models/openai/gpt-5", http.StatusOK, "model=openai/gpt-5"},
		{"GET", "/v1/models/google/gemini-3.5-flash", http.StatusOK, "model=google/gemini-3.5-flash"},
		{"GET", "/v1/models/openrouter/openai/gpt-4o-mini", http.StatusOK, "model=openrouter/openai/gpt-4o-mini"},
		{"GET", "/v1/models/openai%2Fgpt-5", http.StatusOK, "model=openai/gpt-5"},
		{"GET", "/v1/models/openrouter%2Fopenai%2Fgpt-4o-mini", http.StatusOK, "model=openrouter/openai/gpt-4o-mini"},
		{"POST", "/v1/models/openai/gpt-5", http.StatusMethodNotAllowed, "method_not_allowed"},
		{"GET", "/v1/models/openai//gpt-5", http.StatusNotFound, "non_canonical_path"},
		{"GET", "/v1/models/openai/gpt-5/", http.StatusNotFound, "non_canonical_path"},
		{"GET", "/v1/models/openai/../gpt-5", http.StatusNotFound, "non_canonical_path"},
		{"GET", "/v1/models/..%2F..%2Fsecret", http.StatusNotFound, "non_canonical_path"},
		{"GET", "/v1/models/openai/gpt-5%3Ffoo=bar", http.StatusBadRequest, "invalid_path_param"},
	}

	for _, tc := range cases {
		t.Run(tc.method+" "+tc.path, func(t *testing.T) {
			req := httptest.NewRequest(tc.method, tc.path, nil)
			w := httptest.NewRecorder()
			rt.ServeHTTP(w, req)
			if w.Code != tc.wantCode {
				t.Fatalf("%s %s: status %d, want %d. Body: %s", tc.method, tc.path, w.Code, tc.wantCode, w.Body.String())
			}
			if !strings.Contains(w.Body.String(), tc.wantBody) {
				t.Fatalf("%s %s: body %q does not contain %q", tc.method, tc.path, w.Body.String(), tc.wantBody)
			}
		})
	}

	if !rt.ServesPath("/v1/models/openai/gpt-5") {
		t.Fatal("ServesPath should return true for multi-segment model path")
	}
	if !rt.hasRoute("GET", "/v1/models/openai/gpt-5") {
		t.Fatal("hasRoute should return true for multi-segment model path")
	}
}

func TestGetModel_SlashAndEncodedIDs(t *testing.T) {
	up := startACLUpstream(t)
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	const (
		orgKey      = "sk-agentcc-slash-org"
		internalKey = "sk-agentcc-slash-internal"
		orgID       = "org-slash-models"
	)
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Name: "org-byok", Key: orgKey, Owner: "t", KeyType: "byok", Metadata: map[string]string{"org_id": orgID}},
		{Name: "internal", Key: internalKey, Owner: "t", KeyType: "internal"},
	}
	cfg.Providers["openrouter"] = config.ProviderConfig{
		BaseURL:   up.URL,
		APIKey:    "op-key",
		APIFormat: "openai",
		Models:    []string{"openai/operator-only"},
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("registry: %v", err)
	}
	tenants := tenant.NewStore()
	tenants.Set(orgID, &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"openrouter": {
				APIKey:  "org-or-key",
				Enabled: true,
				Models:  []string{"openai/gpt-5.4", "google/gemini-3.5-flash", "openai/gpt-4o-mini"},
			},
		},
	})
	keyStore := auth.NewKeyStore(cfg.Auth)
	srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keyStore, true)), keyStore, nil, nil, nil, testModelDBPtr(), tenants, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)

	get := func(path, key string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodGet, path, nil)
		if key != "" {
			req.Header.Set("Authorization", "Bearer "+key)
		}
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	okCases := []struct {
		name   string
		path   string
		key    string
		wantID string
	}{
		{"slash openai/gpt-5.4", "/v1/models/openai/gpt-5.4", orgKey, "openai/gpt-5.4"},
		{"slash google/gemini-3.5-flash", "/v1/models/google/gemini-3.5-flash", orgKey, "google/gemini-3.5-flash"},
		{"encoded openai%2Fgpt-5.4", "/v1/models/openai%2Fgpt-5.4", orgKey, "openai/gpt-5.4"},
		{"encoded google%2Fgemini-3.5-flash", "/v1/models/google%2Fgemini-3.5-flash", orgKey, "google/gemini-3.5-flash"},
		{"provider-prefixed openrouter/openai/gpt-4o-mini", "/v1/models/openrouter/openai/gpt-4o-mini", orgKey, "openai/gpt-4o-mini"},
		{"encoded provider-prefixed", "/v1/models/openrouter%2Fopenai%2Fgpt-4o-mini", orgKey, "openai/gpt-4o-mini"},
		{"single segment auto", "/v1/models/auto", orgKey, "auto"},
		{"internal global slash model", "/v1/models/openai/operator-only", internalKey, "openai/operator-only"},
		{"internal encoded global slash model", "/v1/models/openai%2Foperator-only", internalKey, "openai/operator-only"},
	}

	for _, tc := range okCases {
		t.Run(tc.name, func(t *testing.T) {
			w := get(tc.path, tc.key)
			if w.Code != http.StatusOK {
				t.Fatalf("GET %s -> %d %s; want 200", tc.path, w.Code, w.Body.String())
			}
			var got struct {
				ID     string `json:"id"`
				Object string `json:"object"`
			}
			if err := json.Unmarshal(w.Body.Bytes(), &got); err != nil {
				t.Fatalf("unmarshal response: %v (body=%s)", err, w.Body.String())
			}
			if got.ID != tc.wantID || got.Object != "model" {
				t.Fatalf("GET %s -> %+v; want id=%q object=model", tc.path, got, tc.wantID)
			}
		})
	}

	// Unauthenticated slash and encoded requests must still be 401.
	for _, p := range []string{"/v1/models/openai/gpt-5.4", "/v1/models/openai%2Fgpt-5.4"} {
		if w := get(p, ""); w.Code != http.StatusUnauthorized {
			t.Fatalf("unauthenticated GET %s -> %d; want 401", p, w.Code)
		}
	}

	// Org key must not retrieve operator's slash model (tenant isolation).
	if w := get("/v1/models/openai/operator-only", orgKey); w.Code != http.StatusNotFound || !strings.Contains(w.Body.String(), "model_not_found") {
		t.Fatalf("org key GET operator slash model -> %d %s; want 404 model_not_found", w.Code, w.Body.String())
	}

	// Missing model returns model_not_found (not Unknown endpoint).
	if w := get("/v1/models/openai/does-not-exist", orgKey); w.Code != http.StatusNotFound || !strings.Contains(w.Body.String(), "model_not_found") {
		t.Fatalf("GET missing slash model -> %d %s; want 404 model_not_found", w.Code, w.Body.String())
	}

	// Non-canonical spellings are still rejected with 404 non_canonical_path.
	for _, p := range []string{"/v1/models/openai//gpt-5", "/v1/models/openai/gpt-5/", "/v1/models/openai/../gpt-5"} {
		if w := get(p, orgKey); w.Code != http.StatusNotFound || !strings.Contains(w.Body.String(), "non_canonical_path") {
			t.Fatalf("non-canonical GET %s -> %d %s; want 404 non_canonical_path", p, w.Code, w.Body.String())
		}
	}
}
