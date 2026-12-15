package server

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestOrgFallbackRetriesAllowedProviderOnSameModelBeforeNextModel(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	}))
	t.Cleanup(upstream.Close)

	cfg := config.DefaultConfig()
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name:      "scoped-user",
			Key:       "sk-scoped-user-key",
			KeyType:   "user",
			Providers: []string{"prov-b"},
			Metadata:  map[string]string{"org_id": "org-fb-scope"},
		},
	}
	cfg.Routing.ModelFallbacks = map[string][]string{
		"primary-model": {"fb-model-1", "fb-model-2"},
	}

	srv, _ := adaptiveServer(t, cfg)

	orgCfg := &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"prov-a": {
				Enabled:   true,
				APIKey:    "key-a",
				BaseURL:   upstream.URL,
				APIFormat: "openai",
				Models:    []string{"fb-model-1"},
			},
			"prov-b": {
				Enabled:   true,
				APIKey:    "key-b",
				BaseURL:   upstream.URL,
				APIFormat: "openai",
				Models:    []string{"fb-model-1", "fb-model-2"},
			},
		},
	}
	store := tenant.NewStore()
	store.Set("org-fb-scope", orgCfg)
	srv.handlers.tenantStore = store
	srv.handlers.keyStore = auth.NewKeyStore(cfg.Auth)

	rc := &models.RequestContext{
		Model: "primary-model",
		Request: &models.ChatCompletionRequest{
			Model: "primary-model",
		},
		Metadata: map[string]string{
			"org_id":        "org-fb-scope",
			"key_type":      "user",
			"authorization": "Bearer sk-scoped-user-key",
		},
	}

	ctx := withOrgBuildError(context.Background(), errors.New("primary provider setup failure"))
	p, resolvedModel, err := srv.handlers.resolveProviderFor(ctx, rc, orgCfg, "primary-model")
	if err != nil {
		t.Fatalf("resolveProviderFor returned error: %v", err)
	}
	if p == nil {
		t.Fatalf("resolveProviderFor returned nil provider")
	}
	if rc.Provider != "prov-b" {
		t.Fatalf("provider = %q, want %q", rc.Provider, "prov-b")
	}
	if resolvedModel != "fb-model-1" {
		t.Fatalf("resolvedModel = %q, want %q (must retry allowed provider on same fallback model before skipping to fb-model-2)", resolvedModel, "fb-model-1")
	}
}
