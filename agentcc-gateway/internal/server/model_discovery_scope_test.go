package server

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestListAndGetModelsRespectAllowedModelsAndProviders(t *testing.T) {
	const scopedKey = "sk-agentcc-scoped-openrouter"
	const providerKey = "sk-agentcc-scoped-provider"
	cfg := config.DefaultConfig()
	cfg.Auth = config.AuthConfig{
		Enabled: true,
		Keys: []config.AuthKeyConfig{
			{
				Key:      scopedKey,
				Name:     "scoped-openrouter",
				Models:   []string{"openrouter/openai/gpt-4o-mini"},
				Metadata: map[string]string{"org_id": "org-scope-1"},
			},
			{
				Key:       providerKey,
				Name:      "scoped-provider",
				Providers: []string{"anthropic"},
				Metadata:  map[string]string{"org_id": "org-scope-1"},
			},
		},
	}
	ks := auth.NewKeyStore(cfg.Auth)

	ts := tenant.NewStore()
	ts.Set("org-scope-1", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"OpenRouter": {
				Enabled: true,
				APIKey:  "sk-or-test",
				Models:  []string{"openai/gpt-4o-mini", "openai/gpt-4o"},
			},
			"anthropic": {
				Enabled: true,
				APIKey:  "sk-ant-test",
				Models:  []string{"claude-sonnet-4-6"},
			},
		},
	})

	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	eng := pipeline.NewEngine()
	srv := New(cfg, "", reg, eng, ks, nil, nil, nil, nil, ts, nil)

	code, ids := listModelIDs(t, srv, "/v1/models", scopedKey)
	if code != http.StatusOK {
		t.Fatalf("GET /v1/models status = %d, want 200", code)
	}
	if len(ids) != 1 || !ids["openrouter/openai/gpt-4o-mini"] {
		t.Fatalf("scoped key listed %v, want only openrouter/openai/gpt-4o-mini", ids)
	}

	for _, tc := range []struct {
		model string
		want  int
	}{
		{"openrouter/openai/gpt-4o-mini", http.StatusOK},
		{"auto", http.StatusNotFound},
		{"claude-sonnet-4-6", http.StatusNotFound},
		{"openai/gpt-4o", http.StatusNotFound},
	} {
		req := httptest.NewRequest(http.MethodGet, "/v1/models/"+tc.model, nil)
		req.Header.Set("Authorization", "Bearer "+scopedKey)
		rr := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rr, req)
		if rr.Code != tc.want {
			t.Errorf("GET /v1/models/%s status = %d, want %d (body=%s)", tc.model, rr.Code, tc.want, rr.Body.String())
		}
	}

	code, ids = listModelIDs(t, srv, "/v1/models", providerKey)
	if code != http.StatusOK {
		t.Fatalf("provider key GET /v1/models status = %d, want 200", code)
	}
	if len(ids) != 1 || !ids["claude-sonnet-4-6"] {
		t.Fatalf("provider-scoped key listed %v, want only claude-sonnet-4-6", ids)
	}
}
