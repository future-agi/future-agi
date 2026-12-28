package server

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Keys of synthetic-org, whose config the control plane stops being able to
// build, and an internal key of synthetic-plain, built without providers.
const (
	unbuiltOrgByokKey     = "synthetic-unbuilt-byok-probe"
	unbuiltOrgInternalKey = "synthetic-unbuilt-internal-probe"
	unbuiltOrgManagedKey  = "synthetic-unbuilt-managed-probe"
	plainOrgInternalKey   = "synthetic-plain-internal-probe"
)

const (
	unbuiltOrgSyncBody = `{"status": true, "result": {"synthetic-plain": {}}, "unbuilt_org_ids": ["synthetic-org"]}`
	builtOrgSyncBody   = `{"status": true, "result": {"synthetic-plain": {}, "synthetic-org": {"providers": {"openai": {"api_key": "synthetic-org-key", "enabled": true, "models": ["synthetic-model"]}}}}, "unbuilt_org_ids": []}`
)

func unbuiltOrgGatewayConfig(operator string) *config.Config {
	cfg := config.DefaultConfig()
	cfg.Providers = map[string]config.ProviderConfig{
		"openai": {BaseURL: operator, APIFormat: "openai", APIKey: "synthetic-operator-key", Models: []string{"synthetic-model"}},
	}
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Name: "synthetic-byok", Key: unbuiltOrgByokKey, KeyType: "byok", Metadata: map[string]string{"org_id": "synthetic-org"}},
		{Name: "synthetic-internal", Key: unbuiltOrgInternalKey, KeyType: "internal", Metadata: map[string]string{"org_id": "synthetic-org"}},
		{Name: "synthetic-managed", Key: unbuiltOrgManagedKey, KeyType: "managed", CreditBalance: 5, Metadata: map[string]string{"org_id": "synthetic-org"}},
		{Name: "synthetic-plain-internal", Key: plainOrgInternalKey, KeyType: "internal", Metadata: map[string]string{"org_id": "synthetic-plain"}},
	}
	cfg.Routing.ProviderLock = config.ProviderLockConfig{Enabled: true, AllowedProviders: []string{"openai"}}
	return cfg
}

func unbuiltOrgChat(t *testing.T, gateway *httptest.Server, key, lock string) (int, string) {
	t.Helper()
	body := `{"model":"synthetic-model","messages":[{"role":"user","content":"synthetic probe"}]}`
	req, err := http.NewRequest(http.MethodPost, gateway.URL+"/v1/chat/completions", strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+key)
	if lock != "" {
		req.Header.Set("x-agentcc-provider-lock", lock)
	}
	client := gateway.Client()
	client.Timeout = 5 * time.Second
	resp, err := client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	data, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatal(err)
	}
	return resp.StatusCode, string(data)
}

func requireUnbuiltOrgRefusal(t *testing.T, what string, err error) {
	t.Helper()
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) || apiErr.Status != http.StatusServiceUnavailable || apiErr.Code != "all_providers_unavailable" {
		t.Errorf("%s: got %v, want a retryable 503", what, err)
	}
}

// While the control plane cannot build an org's config, no provider serves the
// org's requests: not its own, whose keys may since have been deleted or
// rotated, and not the gateway's configured ones in their place, whatever the
// key type. An org built without providers is served as before, and the org
// is served again once a config that could be built arrives.
func TestUnbuiltOrgIsServedByNoProvider(t *testing.T) {
	var witness lockedFallbackWitness
	operator := lockedFallbackUpstream(t, "operator", &witness)
	orgUpstream := lockedFallbackUpstream(t, "org", &witness)
	orgCfg := &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"openai": {APIKey: "synthetic-org-key", Enabled: true, Models: []string{"synthetic-model"}},
	}}
	orgBases := map[string]config.ProviderConfig{"openai": {BaseURL: orgUpstream.URL, APIFormat: "openai", Models: []string{"synthetic-model"}}}
	srv, gateway := lockedFallbackServer(t, unbuiltOrgGatewayConfig(operator.URL), orgCfg, orgBases)
	store := srv.handlers.tenantStore
	store.Set("synthetic-plain", &tenant.OrgConfig{})
	syncFrom := func(body string) {
		t.Helper()
		controlPlane := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			io.WriteString(w, body)
		}))
		defer controlPlane.Close()
		if err := tenant.SyncFromControlPlane(context.Background(), controlPlane.URL, "synthetic-admin", store); err != nil {
			t.Fatal(err)
		}
	}
	lastCall := func() string {
		calls := witness.snapshot()
		if len(calls) == 0 {
			return ""
		}
		return calls[len(calls)-1]
	}
	const orgCall = "org:synthetic-model:Bearer synthetic-org-key"

	if status, body := unbuiltOrgChat(t, gateway, unbuiltOrgByokKey, ""); status != http.StatusOK || lastCall() != orgCall {
		t.Fatalf("built org: status=%d last call=%q body=%s", status, lastCall(), body)
	}

	syncFrom(unbuiltOrgSyncBody)
	if cfg := store.Get("synthetic-org"); !cfg.Unbuilt() {
		t.Fatalf("synthetic-org should be unbuilt after the sync, got %+v", cfg)
	}
	before := len(witness.snapshot())
	for _, tc := range []struct{ name, key, lock string }{
		{"byok key", unbuiltOrgByokKey, ""},
		{"internal key", unbuiltOrgInternalKey, ""},
		{"managed key under a provider lock", unbuiltOrgManagedKey, "openai"},
	} {
		status, body := unbuiltOrgChat(t, gateway, tc.key, tc.lock)
		if status != http.StatusServiceUnavailable || !strings.Contains(body, "all_providers_unavailable") {
			t.Errorf("%s: unbuilt org answered status=%d body=%s, want a retryable 503", tc.name, status, body)
		}
	}
	if calls := witness.snapshot()[before:]; len(calls) != 0 {
		t.Fatalf("an unbuilt org's requests reached a provider: %q", calls)
	}

	// The other provider routes refuse the same way.
	h := srv.handlers
	unbuilt := store.Get("synthetic-org")
	orgRC := func(orgID, keyType string) *models.RequestContext {
		rc := models.AcquireRequestContext()
		t.Cleanup(rc.Release)
		rc.Metadata[tenant.MetadataKeyOrgID] = orgID
		rc.Metadata["key_type"] = keyType
		return rc
	}
	_, _, err := h.resolveOpenAIProvider(context.Background(), orgRC("synthetic-org", "internal"))
	requireUnbuiltOrgRefusal(t, "assistants provider for an internal key", err)
	_, _, _, err = h.resolveSpeechRelayProvider(context.Background(), orgRC("synthetic-org", "byok"), "synthetic-org", unbuilt, "deepgram")
	requireUnbuiltOrgRefusal(t, "speech relay provider", err)
	_, err = h.orgDecisionTarget(orgRC("synthetic-org", "byok"), http.Header{}, &models.DecisionRequest{Model: "synthetic-decision-model"}, "synthetic-org", unbuilt)
	requireUnbuiltOrgRefusal(t, "decision provider", err)
	_, err = h.resolveLockedProvider(context.Background(), orgRC("synthetic-org", "internal"), "synthetic-org", unbuilt, "openai")
	requireUnbuiltOrgRefusal(t, "locked provider for an internal key", err)
	// Embeddings, images, audio, rerank, OCR, search and responses resolve
	// with no org config of their own: the org's state is read from the store.
	_, _, err = h.resolveProvider(context.Background(), orgRC("synthetic-org", "internal"), nil, "synthetic-model")
	requireUnbuiltOrgRefusal(t, "provider resolved without an org config for an internal key", err)

	// An org built without providers is not affected: its internal key is
	// served by the configured provider, as before.
	if status, body := unbuiltOrgChat(t, gateway, plainOrgInternalKey, ""); status != http.StatusOK || lastCall() != "operator:synthetic-model:Bearer synthetic-operator-key" {
		t.Fatalf("org built without providers: status=%d last call=%q body=%s", status, lastCall(), body)
	}
	want, _ := h.registry.GetProvider("openai")
	if p, _, err := h.resolveOpenAIProvider(context.Background(), orgRC("synthetic-plain", "internal")); err != nil || p != want {
		t.Fatalf("org built without providers: assistants provider %v, err %v; want the configured one", p, err)
	}
	if p, _, err := h.resolveProvider(context.Background(), orgRC("synthetic-plain", "internal"), nil, "synthetic-model"); err != nil || p == nil {
		t.Fatalf("org built without providers: provider resolved without an org config %v, err %v; want the configured one", p, err)
	}

	syncFrom(builtOrgSyncBody)
	if status, body := unbuiltOrgChat(t, gateway, unbuiltOrgByokKey, ""); status != http.StatusOK || lastCall() != orgCall {
		t.Fatalf("org built again: status=%d last call=%q body=%s", status, lastCall(), body)
	}
}
