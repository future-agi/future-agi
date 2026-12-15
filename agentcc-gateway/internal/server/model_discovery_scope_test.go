package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestListAndGetModels_ScopedKeyListsOnlyAuthorizedModels(t *testing.T) {
	t.Parallel()

	registry, err := providers.NewRegistry(config.DefaultConfig())
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	tenantStore := tenant.NewStore()
	tenantStore.Set("org-scoped", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"openrouter": {
				Enabled:   true,
				APIKey:    "sk-or-test-placeholder",
				BaseURL:   "https://openrouter.ai/api/v1",
				APIFormat: "openai",
				Models:    []string{"openai/gpt-4o-mini", "anthropic/claude-haiku-4.5"},
			},
			"openai": {
				Enabled:   true,
				APIKey:    "sk-openai-test-placeholder",
				BaseURL:   "https://api.openai.com/v1",
				APIFormat: "openai",
				Models:    []string{"gpt-4o"},
			},
		},
	})

	keyStore := authpkg.NewKeyStore(config.AuthConfig{Enabled: true})
	scopedKey, scopedRaw := keyStore.Create("scoped-key", "owner", []string{"openrouter/openai/gpt-4o-mini"}, nil, map[string]string{"org_id": "org-scoped"}, "off")
	scopedKey.KeyType = "byok"
	unscopedKey, unscopedRaw := keyStore.Create("unscoped-key", "owner", nil, nil, map[string]string{"org_id": "org-scoped"}, "off")
	unscopedKey.KeyType = "byok"

	h := NewHandlers(registry, nil, 1<<20, 0, 0, nil, nil, nil, nil, nil, nil, nil, nil, config.StreamingGuardrailConfig{}, nil, tenantStore, nil, keyStore)

	t.Run("scoped key lists only its callable qualified model", func(t *testing.T) {
		req := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
		req.Header.Set("Authorization", "Bearer "+scopedRaw)
		rec := httptest.NewRecorder()
		h.ListModels(rec, req)

		if rec.Code != http.StatusOK {
			t.Fatalf("status = %d, want 200; body=%s", rec.Code, rec.Body.String())
		}
		var list models.EnrichedModelListResponse
		if err := json.Unmarshal(rec.Body.Bytes(), &list); err != nil {
			t.Fatalf("decode: %v", err)
		}
		if len(list.Data) != 1 || list.Data[0].ID != "openrouter/openai/gpt-4o-mini" {
			t.Fatalf("got models = %+v, want only [openrouter/openai/gpt-4o-mini]", list.Data)
		}
		if list.Data[0].OwnedBy != "openrouter" {
			t.Errorf("OwnedBy = %q, want openrouter", list.Data[0].OwnedBy)
		}
	})

	t.Run("scoped key GetModel allows qualified model and hides disallowed models", func(t *testing.T) {
		reqAllowed := httptest.NewRequest(http.MethodGet, "/v1/models?model=openrouter/openai/gpt-4o-mini", nil)
		reqAllowed.Header.Set("Authorization", "Bearer "+scopedRaw)
		recAllowed := httptest.NewRecorder()
		h.GetModel(recAllowed, reqAllowed)
		if recAllowed.Code != http.StatusOK {
			t.Fatalf("allowed GetModel status = %d, want 200; body=%s", recAllowed.Code, recAllowed.Body.String())
		}

		for _, denied := range []string{"gpt-4o", "anthropic/claude-haiku-4.5", "auto"} {
			reqDenied := httptest.NewRequest(http.MethodGet, "/v1/models?model="+denied, nil)
			reqDenied.Header.Set("Authorization", "Bearer "+scopedRaw)
			recDenied := httptest.NewRecorder()
			h.GetModel(recDenied, reqDenied)
			if recDenied.Code != http.StatusNotFound {
				t.Errorf("GetModel(%q) status = %d, want 404", denied, recDenied.Code)
			}
		}
	})

	t.Run("unscoped key still lists all org models", func(t *testing.T) {
		req := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
		req.Header.Set("Authorization", "Bearer "+unscopedRaw)
		rec := httptest.NewRecorder()
		h.ListModels(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("status = %d, want 200", rec.Code)
		}
		var list models.EnrichedModelListResponse
		if err := json.Unmarshal(rec.Body.Bytes(), &list); err != nil {
			t.Fatalf("decode: %v", err)
		}
		// Ignore the gateway's synthetic "auto" routing alias when counting org models.
		nonAuto := make([]models.EnrichedModelObject, 0, len(list.Data))
		for _, m := range list.Data {
			if m.ID != "auto" {
				nonAuto = append(nonAuto, m)
			}
		}
		if len(nonAuto) != 3 {
			t.Fatalf("unscoped key got %d non-auto models (%+v), want 3", len(nonAuto), nonAuto)
		}
	})
}

func TestListModels_ProviderRestrictionFiltersModels(t *testing.T) {
	t.Parallel()

	registry, err := providers.NewRegistry(config.DefaultConfig())
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	tenantStore := tenant.NewStore()
	tenantStore.Set("org-prov", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"openrouter": {
				Enabled: true,
				APIKey:  "sk-or-placeholder",
				BaseURL: "https://openrouter.ai/api/v1",
				Models:  []string{"openai/gpt-4o-mini"},
			},
			"openai": {
				Enabled: true,
				APIKey:  "sk-openai-placeholder",
				BaseURL: "https://api.openai.com/v1",
				Models:  []string{"gpt-4o"},
			},
		},
	})

	keyStore := authpkg.NewKeyStore(config.AuthConfig{Enabled: true})
	k, raw := keyStore.Create("prov-scoped", "owner", nil, []string{"openai"}, map[string]string{"org_id": "org-prov"}, "off")
	k.KeyType = "byok"

	h := NewHandlers(registry, nil, 1<<20, 0, 0, nil, nil, nil, nil, nil, nil, nil, nil, config.StreamingGuardrailConfig{}, nil, tenantStore, nil, keyStore)
	req := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
	req.Header.Set("Authorization", "Bearer "+raw)
	rec := httptest.NewRecorder()
	h.ListModels(rec, req)

	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var list models.EnrichedModelListResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &list); err != nil {
		t.Fatalf("decode: %v", err)
	}
	nonAuto := make([]models.EnrichedModelObject, 0, len(list.Data))
	for _, m := range list.Data {
		if m.ID != "auto" {
			nonAuto = append(nonAuto, m)
		}
	}
	if len(nonAuto) != 1 || nonAuto[0].ID != "gpt-4o" {
		t.Fatalf("got %+v, want only [gpt-4o]", nonAuto)
	}
}

func TestListAndGetModels_AccountPoolRespectsModelAndProviderACLs(t *testing.T) {
	t.Parallel()

	srv := newKeyAuthRouteServer(t)
	ts := tenant.NewStore()
	ts.Set("org-pool-acl", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"openrouter": {
				Enabled:   true,
				APIKey:    "sk-or-test-placeholder",
				BaseURL:   "https://openrouter.ai/api/v1",
				APIFormat: "openai",
				Models:    []string{"openai/gpt-4o-mini", "openai/gpt-4o"},
			},
			"OpenAI": {
				Enabled:   true,
				APIKey:    "sk-openai-case-placeholder",
				BaseURL:   "https://api.openai.com/v1",
				APIFormat: "openai",
				Models:    []string{"gpt-4.1"},
			},
			"anthropic": {
				Enabled:   true,
				APIKey:    "sk-ant-test-placeholder",
				BaseURL:   "https://api.anthropic.com/v1",
				APIFormat: "anthropic",
				Models:    []string{"claude-sonnet-4-6"},
			},
		},
	})
	srv.handlers.tenantStore = ts

	adminCaller := accountpool.Caller{WorkspaceID: "org-pool-acl", UserID: "user-1", KeyID: "k-admin", IsAdmin: true}
	if _, err := srv.accountPoolMgr.CreateAccount(adminCaller, accountpool.CreateAccountRequest{
		Provider:          "xai",
		Label:             "Pooled xAI",
		AuthType:          "oauth2",
		Scope:             accountpool.ScopeWorkspacePool,
		OAuthAccessToken:  "oa-test-pool-discovery-9f2a",
		Models:            []string{"grok-4.5", "grok-4.6"},
	}); err != nil {
		t.Fatalf("CreateAccount: %v", err)
	}
	srv.handlers.SetAccountPoolManager(srv.accountPoolMgr, func(r *http.Request) (accountpool.Caller, error) {
		return adminCaller, nil
	})

	ks := srv.handlers.keyStore
	modelScoped, modelScopedRaw := ks.Create(
		"model-scoped-pool",
		"owner",
		[]string{"openrouter/openai/gpt-4o-mini", "xai/grok-4.5"},
		nil,
		map[string]string{"org_id": "org-pool-acl"},
		"off",
	)
	modelScoped.KeyType = "byok"

	provScoped, provScopedRaw := ks.Create(
		"prov-scoped-pool",
		"owner",
		nil,
		[]string{"xai"},
		map[string]string{"org_id": "org-pool-acl"},
		"off",
	)
	provScoped.KeyType = "byok"

	t.Run("model-restricted key sees exact ACL BYOK and permitted pooled model only", func(t *testing.T) {
		rr := serveRouteTest(srv, http.MethodGet, "/v1/models", modelScopedRaw)
		if rr.Code != http.StatusOK {
			t.Fatalf("status = %d, want 200; body=%s", rr.Code, rr.Body.String())
		}
		var list models.EnrichedModelListResponse
		if err := json.Unmarshal(rr.Body.Bytes(), &list); err != nil {
			t.Fatalf("decode: %v", err)
		}
		gotIDs := make(map[string]string, len(list.Data))
		for _, m := range list.Data {
			gotIDs[m.ID] = m.OwnedBy
		}
		if len(gotIDs) != 2 || gotIDs["openrouter/openai/gpt-4o-mini"] != "openrouter" || gotIDs["xai/grok-4.5"] != "xai" {
			t.Fatalf("got models = %v, want only openrouter/openai/gpt-4o-mini and xai/grok-4.5", gotIDs)
		}
		if rrGet := serveRouteTest(srv, http.MethodGet, "/v1/models/grok-4.6", modelScopedRaw); rrGet.Code != http.StatusNotFound {
			t.Fatalf("disallowed pooled GetModel status = %d, want 404", rrGet.Code)
		}
		if rrGetOK := serveRouteTest(srv, http.MethodGet, "/v1/models/xai/grok-4.5", modelScopedRaw); rrGetOK.Code != http.StatusOK {
			t.Fatalf("allowed pooled GetModel status = %d, want 200; body=%s", rrGetOK.Code, rrGetOK.Body.String())
		}
	})

	t.Run("case-mismatched provider ACL does not expose uncallable OpenAI models", func(t *testing.T) {
		_, caseRaw := ks.Create("case-mismatch", "owner", nil, []string{"openai"}, map[string]string{"org_id": "org-pool-acl"}, "off")
		rr := serveRouteTest(srv, http.MethodGet, "/v1/models", caseRaw)
		if rr.Code != http.StatusOK {
			t.Fatalf("status = %d, want 200", rr.Code)
		}
		var list models.EnrichedModelListResponse
		if err := json.Unmarshal(rr.Body.Bytes(), &list); err != nil {
			t.Fatalf("decode: %v", err)
		}
		for _, m := range list.Data {
			if m.ID != "auto" {
				t.Fatalf("unexpected model %q listed when provider ACL casing mismatches org config", m.ID)
			}
		}
	})

	t.Run("provider-restricted key filters pooled and org models by AllowedProviders", func(t *testing.T) {
		rr := serveRouteTest(srv, http.MethodGet, "/v1/models", provScopedRaw)
		if rr.Code != http.StatusOK {
			t.Fatalf("status = %d, want 200; body=%s", rr.Code, rr.Body.String())
		}
		var list models.EnrichedModelListResponse
		if err := json.Unmarshal(rr.Body.Bytes(), &list); err != nil {
			t.Fatalf("decode: %v", err)
		}
		got := make(map[string]bool)
		for _, m := range list.Data {
			if m.ID != "auto" {
				got[m.ID] = true
			}
		}
		if len(got) != 2 || !got["grok-4.5"] || !got["grok-4.6"] {
			t.Fatalf("got pooled models = %v, want only [grok-4.5, grok-4.6]", got)
		}
	})
}
