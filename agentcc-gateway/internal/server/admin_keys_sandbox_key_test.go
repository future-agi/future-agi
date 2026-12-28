package server

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	keyscope "github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// pythonISOFormat is the layout of Python's datetime.isoformat() for an aware
// UTC time with microseconds, which is how Simulate writes expires_at.
const pythonISOFormat = "2006-01-02T15:04:05.000000-07:00"

// sandboxKeyCreateBody is the create request Simulate sends for one sandbox
// run (futureagi/simulate/services/sandbox_ephemeral_key.py): a models-scoped
// key with an expiry and its spend cap (a grant budget) in metadata, and no
// org_id or user_id.
// It returns the body and the expiry it carries.
func sandboxKeyCreateBody(t *testing.T) (string, time.Time) {
	t.Helper()
	expiry := time.Now().Add(time.Hour).UTC().Truncate(time.Microsecond)
	expiresAt := expiry.Format(pythonISOFormat)
	metadata := map[string]string{
		"scope":            "simulate_sandbox",
		"run_id":           "attempt-synthetic-1",
		"ephemeral":        "true",
		"expires_at":       expiresAt,
		"ttl_seconds":      "3600",
		"max_spend_usd":    "25.00",
		"budget_limit_usd": "25.00",
		"budget_period":    "grant",
	}
	body, err := json.Marshal(map[string]any{
		"name":       "sandbox-attempt-synthetic-1",
		"owner":      "simulate-sandbox",
		"models":     []string{"openai/gpt-4o-mini"},
		"expires_at": expiresAt,
		"metadata":   metadata,
	})
	if err != nil {
		t.Fatal(err)
	}
	return string(body), expiry
}

// A gateway that loads its keys from the control plane creates only keys that
// name a person, so the sandbox key is answered 400 person_required and Simulate
// launches with its shared harness key (the default
// AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY=false). A standalone gateway creates it,
// with the expiry it was sent.
func TestAdminCreateSandboxKeyByDeploymentMode(t *testing.T) {
	for _, tc := range []struct {
		name         string
		controlPlane bool
		wantStatus   int
		wantCode     string
	}{
		{name: "standalone", controlPlane: false, wantStatus: http.StatusCreated},
		{name: "control-plane", controlPlane: true, wantStatus: http.StatusBadRequest, wantCode: "person_required"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ks := auth.NewKeyStore(config.AuthConfig{Enabled: true}, tc.controlPlane)
			h := NewKeyHandlers(ks, "synthetic-admin-fixture")
			body, expiry := sandboxKeyCreateBody(t)
			req := httptest.NewRequest(http.MethodPost, "/-/keys", strings.NewReader(body))
			setAdminAuth(req, "synthetic-admin-fixture")
			w := httptest.NewRecorder()
			h.CreateKey(w, req)

			if w.Code != tc.wantStatus {
				t.Fatalf("status = %d, want %d; body: %s", w.Code, tc.wantStatus, w.Body.String())
			}
			if tc.wantCode != "" {
				if got := errorCode(t, w); got != tc.wantCode {
					t.Fatalf("error code = %q, want %q", got, tc.wantCode)
				}
				if ks.Count() != 0 {
					t.Fatalf("a 400 create stored %d key(s)", ks.Count())
				}
				return
			}
			var created struct {
				Key string `json:"key"`
			}
			if err := json.Unmarshal(w.Body.Bytes(), &created); err != nil {
				t.Fatal(err)
			}
			key := ks.Authenticate(created.Key)
			if key == nil {
				t.Fatal("created sandbox key did not authenticate")
			}
			if key.ExpiresAt == nil || !key.ExpiresAt.Equal(expiry) {
				t.Fatalf("created sandbox key expiry = %v, want %v", key.ExpiresAt, expiry)
			}
		})
	}
}

// The sandbox key's metadata parses as a valid grant budget of its spend cap,
// and GET /-/keys/{id} reports that budget.
func TestSandboxKeyCarriesItsSpendCapAsAGrantBudget(t *testing.T) {
	body, _ := sandboxKeyCreateBody(t)
	var sent struct {
		Metadata map[string]string `json:"metadata"`
	}
	if err := json.Unmarshal([]byte(body), &sent); err != nil {
		t.Fatal(err)
	}
	b, ok := keyscope.ParseBudget(sent.Metadata)
	if !ok || !b.Valid() || b.Period != keyscope.PeriodGrant || b.LimitMicros != 25_000_000 {
		t.Fatalf("ParseBudget = %+v ok=%v, want a valid 25.00 grant", b, ok)
	}

	h := newTestHandlers("admin-secret")
	h.SetKeyScopeSpend(keyscope.NewSpend(nil))
	id := createKeyFor(t, h, body)
	budget, ok := getKeyBudget(t, h, id)
	if !ok {
		t.Fatal("sandbox key has no budget in GET /-/keys/{id}")
	}
	if budget["state"] != "ok" || budget["period"] != "grant" || budget["limit_usd"] != 25.0 || budget["spent_usd"] != 0.0 {
		t.Fatalf("budget = %v, want ok grant 25 spent 0", budget)
	}
}

func TestSandboxEphemeralKeyResolvesOwnOrgVertexProviderOnly(t *testing.T) {
	const (
		orgA            = "11111111-1111-4111-8111-111111111111"
		orgB            = "22222222-2222-4222-8222-222222222222"
		orgC            = "33333333-3333-4333-8333-333333333333"
		wsA             = "44444444-4444-4444-8444-444444444444"
		modelA          = "vertex_ai/gemini-3.7-flash"
		modelB          = "vertex_ai/gemini-3.8-flash"
		adminToken      = "synthetic-admin-fixture"
		upstreamBaseURL = "https://example.com"
	)

	autoDiscoverOff := false
	cfg := config.DefaultConfig()
	cfg.Admin.Token = adminToken
	cfg.Auth.Enabled = true
	cfg.Providers["vertex_ai"] = config.ProviderConfig{
		BaseURL:   upstreamBaseURL,
		APIKey:    "global-vertex-key",
		APIFormat: "gemini",
		Models:    []string{modelA, modelB},
	}
	cfg.Providers["deepgram"] = config.ProviderConfig{
		BaseURL:      upstreamBaseURL,
		APIKey:       "platform-deepgram-key",
		APIFormat:    "deepgram",
		AutoDiscover: &autoDiscoverOff,
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	t.Cleanup(func() { registry.Close() })

	tenants := tenant.NewStore()
	tenants.Set(orgA, &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"vertex_ai": {
				Enabled:   true,
				APIKey:    "org-a-vertex-key",
				BaseURL:   upstreamBaseURL,
				APIFormat: "gemini",
				Models:    []string{modelA},
			},
		},
	})
	tenants.Set(orgB, &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"vertex_ai": {
				Enabled:   true,
				APIKey:    "org-b-vertex-key",
				BaseURL:   upstreamBaseURL,
				APIFormat: "gemini",
				Models:    []string{modelA, modelB},
			},
		},
	})
	tenants.Set(orgC, &tenant.OrgConfig{})

	ks := auth.NewKeyStore(cfg.Auth, true)
	srv := New(cfg, "", registry, pipeline.NewEngine(), ks, nil, nil, nil, testModelDBPtr(), tenants, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)

	// keyType is the create request's key_type, "" for none.
	mintKey := func(orgID, runID, keyType string, allowedModels []string, extra map[string]string) (string, string) {
		t.Helper()
		expiry := time.Now().Add(time.Hour).UTC().Truncate(time.Microsecond)
		expiresAt := expiry.Format(pythonISOFormat)
		meta := map[string]string{
			"scope":      "simulate_sandbox",
			"run_id":     runID,
			"ephemeral":  "true",
			"expires_at": expiresAt,
			"org_id":     orgID,
			"user_id":    "sandbox:" + runID,
		}
		for k, v := range extra {
			meta[k] = v
		}
		create := map[string]any{
			"name":       "sandbox-" + runID,
			"owner":      "simulate-sandbox",
			"models":     allowedModels,
			"expires_at": expiresAt,
			"metadata":   meta,
		}
		if keyType != "" {
			create["key_type"] = keyType
		}
		body, marshalErr := json.Marshal(create)
		if marshalErr != nil {
			t.Fatal(marshalErr)
		}
		req := httptest.NewRequest(http.MethodPost, "/-/keys", strings.NewReader(string(body)))
		setAdminAuth(req, adminToken)
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		if w.Code != http.StatusCreated {
			t.Fatalf("create sandbox key %s: status %d, body %s", runID, w.Code, w.Body.String())
		}
		var created struct {
			ID  string `json:"id"`
			Key string `json:"key"`
		}
		if decodeErr := json.Unmarshal(w.Body.Bytes(), &created); decodeErr != nil {
			t.Fatal(decodeErr)
		}
		return created.ID, created.Key
	}

	idA, rawA := mintKey(orgA, "job-a", "", []string{modelA, modelB}, map[string]string{
		"customer_org_id":       orgC,
		"customer_workspace_id": wsA,
		"auth_platform_speech":  "true",
		"billing":               models.BillingPlatformFunded,
	})
	_, rawC := mintKey(orgC, "job-c", "", []string{modelA}, nil)
	// The same two mints as the platform sends them, with key_type.
	idPlatformA, rawPlatformA := mintKey(orgA, "job-pa", auth.KeyTypePlatformSandbox, []string{modelA, modelB}, nil)
	idPlatformC, rawPlatformC := mintKey(orgC, "job-pc", auth.KeyTypePlatformSandbox, []string{modelA}, nil)

	storedA := ks.Get(idA)
	if storedA == nil || storedA.Source != "ephemeral" {
		t.Fatalf("expected ephemeral stored key for platform org A, got %+v", storedA)
	}
	if storedA.Metadata["customer_org_id"] != orgC || storedA.Metadata["customer_workspace_id"] != wsA {
		t.Fatalf("customer attribution = (%q, %q), want (%q, %q)",
			storedA.Metadata["customer_org_id"], storedA.Metadata["customer_workspace_id"], orgC, wsA)
	}
	if storedA.Metadata["workspace_id"] != "" {
		t.Fatalf("workspace_id = %q, want empty on platform-org key", storedA.Metadata["workspace_id"])
	}
	if storedA.Metadata["auth_platform_speech"] != "true" || storedA.Metadata["billing"] != models.BillingPlatformFunded {
		t.Fatalf("platform markers = speech:%q billing:%q, want true/%s",
			storedA.Metadata["auth_platform_speech"], storedA.Metadata["billing"], models.BillingPlatformFunded)
	}
	if id := ks.Identity(storedA); id.OrgID != orgA || id.UserID != "" {
		t.Fatalf("identity = %+v, want OrgID=%s and empty non-person UserID", id, orgA)
	}

	ks.SyncFromHashes([]auth.SyncedKey{{
		ID:       "listed-org-a",
		KeyHash:  auth.HashKey("sk-listed-org-a"),
		Metadata: map[string]string{"org_id": orgA, "user_id": "user-1"},
	}})
	if ks.Authenticate(rawA) == nil {
		t.Fatal("sandbox key for org A dropped by SyncFromHashes")
	}
	// A key sync holds a platform_sandbox key as it holds any ephemeral key,
	// and leaves its type and org as they were minted.
	for id, org := range map[string]string{idPlatformA: orgA, idPlatformC: orgC} {
		stored := ks.Get(id)
		if stored == nil || stored.Source != "ephemeral" || stored.KeyType != auth.KeyTypePlatformSandbox || ks.Identity(stored).OrgID != org {
			t.Fatalf("platform_sandbox key after a key sync = %+v, want an ephemeral %s key of org %s", stored, auth.KeyTypePlatformSandbox, org)
		}
	}

	resolve := func(rawKey, model string) (providers.Provider, string, error) {
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.Model = model
		rc.Request = &models.ChatCompletionRequest{Model: model}
		rc.Metadata["authorization"] = "Bearer " + rawKey
		srv.handlers.peekKeyOrgID(rc)
		orgID, orgCfg := srv.handlers.resolveOrgConfig(rc)
		if orgID != "" {
			rc.Metadata["org_id"] = orgID
		}
		p, _, resolveErr := srv.handlers.resolveProviderOrgFirst(context.Background(), rc, orgID, orgCfg, model)
		return p, rc.Provider, resolveErr
	}

	providerA, providerID, err := resolve(rawA, modelA)
	if err != nil {
		t.Fatalf("org A sandbox key failed to resolve %s: %v", modelA, err)
	}
	if providerID != "vertex_ai" || !providers.IsOrgInstance(providerA, orgA) || providers.IsOrgInstance(providerA, orgB) {
		t.Fatalf("resolved provider id=%q isOrgA=%v isOrgB=%v, want org A vertex_ai",
			providerID, providers.IsOrgInstance(providerA, orgA), providers.IsOrgInstance(providerA, orgB))
	}

	for _, tc := range []struct {
		name  string
		key   string
		model string
	}{
		{name: "org-a-cannot-reach-org-b-model", key: rawA, model: modelB},
		{name: "org-c-without-vertex-cannot-reach-global-or-other-org", key: rawC, model: modelA},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_, _, resolveErr := resolve(tc.key, tc.model)
			var apiErr *models.APIError
			if !errors.As(resolveErr, &apiErr) || apiErr.Status != http.StatusForbidden {
				t.Fatalf("resolve(%s) err = %v, want 403 APIError", tc.model, resolveErr)
			}
		})
	}

	// A platform_sandbox key keeps its org's provider first and reaches the
	// gateway's own for what its org does not serve, whether its org holds a
	// provider (A) or none (C). The keys above, of the same orgs and with no
	// key_type, stay refused: the type alone opens the gateway's providers.
	for _, tc := range []struct {
		name    string
		key     string
		model   string
		wantOrg string // the org whose provider serves it; "" for the gateway's own
	}{
		{name: "platform-sandbox-org-a-uses-org-a-provider-first", key: rawPlatformA, model: modelA, wantOrg: orgA},
		{name: "platform-sandbox-org-a-reaches-global-for-unserved-model", key: rawPlatformA, model: modelB},
		{name: "platform-sandbox-org-c-without-vertex-reaches-global", key: rawPlatformC, model: modelA},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p, id, resolveErr := resolve(tc.key, tc.model)
			if resolveErr != nil || id != "vertex_ai" {
				t.Fatalf("resolve(%s) = provider %q, err %v, want vertex_ai", tc.model, id, resolveErr)
			}
			for _, org := range []string{orgA, orgB, orgC} {
				if got, want := providers.IsOrgInstance(p, org), org == tc.wantOrg; got != want {
					t.Fatalf("resolve(%s) is org %s's provider = %v, want %v", tc.model, org, got, want)
				}
			}
		})
	}

	speechRC := models.AcquireRequestContext()
	defer speechRC.Release()
	speechRC.Metadata["authorization"] = "Bearer " + rawA
	if res := authplugin.New(ks, true).ProcessRequest(context.Background(), speechRC); res.Error != nil {
		t.Fatalf("auth plugin rejected platform sandbox key: %v", res.Error)
	}
	if speechRC.Metadata[models.MetadataKeyBilling] != models.BillingPlatformFunded || !platformSpeechKey(speechRC) {
		t.Fatalf("auth metadata billing=%q speech=%q, want %s/true",
			speechRC.Metadata[models.MetadataKeyBilling], speechRC.Metadata[platformSpeechMetadata], models.BillingPlatformFunded)
	}
	if speechRC.Metadata["key_customer_org_id"] != orgC || speechRC.Metadata["key_workspace_id"] != "" {
		t.Fatalf("auth attribution customer_org=%q workspace=%q, want %q/empty",
			speechRC.Metadata["key_customer_org_id"], speechRC.Metadata["key_workspace_id"], orgC)
	}
	resolvedOrgID, resolvedOrgCfg := srv.handlers.resolveOrgConfig(speechRC)
	_, speechProviderID, isOrgSpeech, speechErr := srv.handlers.resolveSpeechRelayProvider(
		context.Background(), speechRC, resolvedOrgID, resolvedOrgCfg, "deepgram",
	)
	if speechErr != nil || speechProviderID != "deepgram" || isOrgSpeech {
		t.Fatalf("speech relay = (%q, isOrg=%v, err=%v), want (deepgram, false, nil)",
			speechProviderID, isOrgSpeech, speechErr)
	}

	for _, targetOrg := range []string{orgB, orgC} {
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"`+modelA+`","messages":[{"role":"user","content":"hi"}]}`))
		req.Header.Set("Authorization", "Bearer "+rawA)
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("X-Org-Id", targetOrg)
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		if w.Code != http.StatusForbidden || errorCode(t, w) != middleware.CodeOrgMismatch {
			t.Fatalf("cross-org X-Org-Id=%s status = %d %s, want 403 %s", targetOrg, w.Code, w.Body.String(), middleware.CodeOrgMismatch)
		}
	}
}
