package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// TestOrgProviderSelectionPicksFirstKeyAllowedProvider verifies that when an
// org has multiple providers for a model, chat selects the first org provider
// the key allows instead of refusing on the lexically first provider, and
// refuses with neutral 403 text (naming no provider) when none is allowed.
func TestOrgProviderSelectionPicksFirstKeyAllowedProvider(t *testing.T) {
	var witness lockedFallbackWitness
	opA := lockedFallbackUpstream(t, "operator-a", &witness)
	opB := lockedFallbackUpstream(t, "operator-b", &witness)
	orgAlpha := lockedFallbackUpstream(t, "org-alpha", &witness)
	orgBeta := lockedFallbackUpstream(t, "org-beta", &witness)

	const (
		keyOnlyBeta = "synthetic-key-only-beta"
		keyNone     = "synthetic-key-none"
		sharedModel = "shared-org-model"
	)

	cfg := lockedFallbackConfig(opA.URL, opB.URL, false)
	cfg.Auth.Keys = append(cfg.Auth.Keys,
		config.AuthKeyConfig{
			Key:              keyOnlyBeta,
			Name:             "only-beta",
			KeyType:          "byok",
			Providers: []string{"beta-prov"},
			Metadata:         map[string]string{"org_id": "synthetic-org"},
		},
		config.AuthKeyConfig{
			Key:              keyNone,
			Name:             "none",
			KeyType:          "byok",
			Providers: []string{"gamma-prov"},
			Metadata:         map[string]string{"org_id": "synthetic-org"},
		},
	)

	orgCfg := &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"alpha-prov": {
				Enabled: true,
				APIKey:  "synthetic-alpha-key",
				Models:  []string{sharedModel},
			},
			"beta-prov": {
				Enabled: true,
				APIKey:  "synthetic-beta-key",
				Models:  []string{sharedModel},
			},
		},
	}

	_, ts := lockedFallbackServer(t, cfg, orgCfg, map[string]config.ProviderConfig{
		"alpha-prov": {BaseURL: orgAlpha.URL, APIFormat: "openai", Models: []string{sharedModel}},
		"beta-prov":  {BaseURL: orgBeta.URL, APIFormat: "openai", Models: []string{sharedModel}},
	})

	t.Run("chat_picks_second_org_provider_when_key_allows_only_it", func(t *testing.T) {
		body, _ := json.Marshal(map[string]any{
			"model":    sharedModel,
			"messages": []map[string]string{{"role": "user", "content": "hi"}},
		})
		req, err := http.NewRequest(http.MethodPost, ts.URL+"/v1/chat/completions", bytes.NewReader(body))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Authorization", "Bearer "+keyOnlyBeta)
		req.Header.Set("Content-Type", "application/json")
		resp, err := ts.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("status = %d, want 200 (served by beta-prov)", resp.StatusCode)
		}
		calls := witness.snapshot()
		if len(calls) != 1 || !strings.HasPrefix(calls[0], "org-beta:") {
			t.Fatalf("upstream calls = %v, want single call to org-beta", calls)
		}
	})

	t.Run("chat_refuses_with_neutral_403_when_key_allows_no_org_provider", func(t *testing.T) {
		body, _ := json.Marshal(map[string]any{
			"model":    sharedModel,
			"messages": []map[string]string{{"role": "user", "content": "hi"}},
		})
		req, err := http.NewRequest(http.MethodPost, ts.URL+"/v1/chat/completions", bytes.NewReader(body))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Authorization", "Bearer "+keyNone)
		req.Header.Set("Content-Type", "application/json")
		resp, err := ts.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		if resp.StatusCode != http.StatusForbidden {
			t.Fatalf("status = %d, want 403", resp.StatusCode)
		}
		var errBody struct {
			Error struct {
				Message string `json:"message"`
			} `json:"error"`
		}
		if err := json.NewDecoder(resp.Body).Decode(&errBody); err != nil {
			t.Fatal(err)
		}
		if strings.Contains(errBody.Error.Message, "alpha-prov") || strings.Contains(errBody.Error.Message, "beta-prov") {
			t.Fatalf("403 message %q leaked a disallowed provider name", errBody.Error.Message)
		}
	})
}

// TestQueuedOrgProviderPinsAndRechecksAllowedProvider verifies queued jobs
// select the allowed org provider, honor a pinned provider ID, and fail closed
// if the pinned provider is removed or no longer permitted before execution.
func TestQueuedOrgProviderPinsAndRechecksAllowedProvider(t *testing.T) {
	var witness lockedFallbackWitness
	opA := lockedFallbackUpstream(t, "operator-a", &witness)
	opB := lockedFallbackUpstream(t, "operator-b", &witness)
	orgAlpha := lockedFallbackUpstream(t, "org-alpha", &witness)
	orgBeta := lockedFallbackUpstream(t, "org-beta", &witness)

	const (
		keyOnlyBeta = "synthetic-queued-only-beta"
		sharedModel = "shared-queued-model"
	)

	cfg := lockedFallbackConfig(opA.URL, opB.URL, false)
	cfg.Auth.Keys = append(cfg.Auth.Keys, config.AuthKeyConfig{
		Key:              keyOnlyBeta,
		Name:             "queued-beta",
		KeyType:          "byok",
		Providers: []string{"beta-prov"},
		Metadata:         map[string]string{"org_id": "synthetic-org"},
	})

	orgCfg := &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"alpha-prov": {
				Enabled: true,
				APIKey:  "synthetic-alpha-key",
				Models:  []string{sharedModel},
			},
			"beta-prov": {
				Enabled: true,
				APIKey:  "synthetic-beta-key",
				Models:  []string{sharedModel},
			},
		},
	}

	srv, _ := lockedFallbackServer(t, cfg, orgCfg, map[string]config.ProviderConfig{
		"alpha-prov": {BaseURL: orgAlpha.URL, APIFormat: "openai", Models: []string{sharedModel}},
		"beta-prov":  {BaseURL: orgBeta.URL, APIFormat: "openai", Models: []string{sharedModel}},
	})

	bindBetaKey := func(t *testing.T) context.Context {
		t.Helper()
		k := srv.handlers.keyStore.Authenticate(keyOnlyBeta)
		if k == nil {
			t.Fatal("Authenticate returned nil")
		}
		ctx, ok := srv.handlers.keyStore.BindScheduledKey(context.Background(), k.ScheduledIdentity())
		if !ok {
			t.Fatal("BindScheduledKey failed")
		}
		return ctx
	}

	t.Run("pinned_provider_serves_when_still_present_and_allowed", func(t *testing.T) {
		ctx := bindBetaKey(t)
		rc := &models.RequestContext{
			Model: sharedModel,
			Metadata: map[string]string{
				"key_type":            "byok",
				"key_org_id":          "synthetic-org",
				"org_id":              "synthetic-org",
				metaQueuedOrgProvider: "beta-prov",
			},
		}
		p, _, err := srv.handlers.queuedOrgProvider(ctx, rc, sharedModel)
		if err != nil {
			t.Fatalf("queuedOrgProvider err = %v, want nil", err)
		}
		if p == nil || rc.Provider != "beta-prov" {
			t.Fatalf("queuedOrgProvider provider=%v rc.Provider=%q, want beta-prov", p, rc.Provider)
		}
	})

	t.Run("unpinned_legacy_job_picks_allowed_second_org_provider", func(t *testing.T) {
		ctx := bindBetaKey(t)
		rc := &models.RequestContext{
			Model: sharedModel,
			Metadata: map[string]string{
				"key_type":   "byok",
				"key_org_id": "synthetic-org",
				"org_id":     "synthetic-org",
			},
		}
		p, _, err := srv.handlers.queuedOrgProvider(ctx, rc, sharedModel)
		if err != nil {
			t.Fatalf("queuedOrgProvider err = %v, want nil", err)
		}
		if p == nil || rc.Provider != "beta-prov" {
			t.Fatalf("queuedOrgProvider provider=%v rc.Provider=%q, want beta-prov", p, rc.Provider)
		}
	})

	t.Run("pinned_provider_disallowed_at_runtime_fails_closed", func(t *testing.T) {
		ctx := bindBetaKey(t)
		rc := &models.RequestContext{
			Model: sharedModel,
			Metadata: map[string]string{
				"key_type":            "byok",
				"key_org_id":          "synthetic-org",
				"org_id":              "synthetic-org",
				metaQueuedOrgProvider: "alpha-prov",
			},
		}
		p, _, err := srv.handlers.queuedOrgProvider(ctx, rc, sharedModel)
		var apiErr *models.APIError
		if p != nil || !errors.As(err, &apiErr) || apiErr.Status != http.StatusForbidden {
			t.Fatalf("queuedOrgProvider = (%v, %v), want nil + 403 APIError", p, err)
		}
		if strings.Contains(apiErr.Message, "alpha-prov") {
			t.Fatalf("403 message %q leaked disallowed provider name", apiErr.Message)
		}
	})

	t.Run("pinned_provider_removed_before_run_fails_closed", func(t *testing.T) {
		// Remove beta-prov from the org config while alpha-prov remains.
		if err := srv.handlers.tenantStore.Set("synthetic-org", &tenant.OrgConfig{
			Providers: map[string]*tenant.ProviderConfig{
				"alpha-prov": orgCfg.Providers["alpha-prov"],
			},
		}); err != nil {
			t.Fatal(err)
		}
		ctx := bindBetaKey(t)
		rc := &models.RequestContext{
			Model: sharedModel,
			Metadata: map[string]string{
				"key_type":            "byok",
				"key_org_id":          "synthetic-org",
				"org_id":              "synthetic-org",
				metaQueuedOrgProvider: "beta-prov",
			},
		}
		p, _, err := srv.handlers.queuedOrgProvider(ctx, rc, sharedModel)
		if p != nil || err == nil {
			t.Fatalf("queuedOrgProvider after removal = (%v, %v), want nil + error", p, err)
		}
	})
}
