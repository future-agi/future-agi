package auth

import (
	"context"
	"encoding/json"
	"net/http"
	"testing"
	"time"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/config"
	ks "github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	keyscopeplugin "github.com/futureagi/agentcc-gateway/internal/plugins/keyscope"
)

// sandboxKeyMetadata is the create metadata Simulate sends for a run's key
// (simulate/services/sandbox_ephemeral_key.py), bound to the run's org.
func sandboxKeyMetadata(bound bool) map[string]string {
	m := map[string]string{
		"budget_limit_usd": "0.01",
		"budget_period":    "grant",
		"scope":            "simulate_sandbox",
		"run_id":           "attempt-1",
		"ephemeral":        "true",
		"max_spend_usd":    "0.01",
	}
	if bound {
		m["org_id"] = "org-sbx"
		m["user_id"] = "user-sbx"
		m["billing"] = models.BillingPlatformFunded
	}
	return m
}

// creditsRequired is the credits plugin with managed credits required and an
// org ledger that grants the sandbox org nothing.
func creditsRequired(store *authpkg.KeyStore) (*credits.Plugin, billing.Ledger) {
	mem := billing.NewMemoryLedger()
	p := credits.New(true, store)
	p.SetOrgLedger(credits.NewOrgLedger(mem), true)
	p.SetPrices(func(string, string, string) (models.PriceCard, bool) {
		return models.PriceCard{Prompt: 3e-6, Completion: 15e-6, Source: models.PriceSourceCatalog}, true
	})
	return p, mem
}

// managedCallFor is a managed chat call made with key, its authority written
// by the auth plugin from the key itself.
func managedCallFor(key *authpkg.APIKey) *models.RequestContext {
	rc := models.AcquireRequestContext()
	writeKeyAuthority(rc, key, key.Metadata)
	rc.RequestID = "req-" + key.ID
	rc.Provider = "openrouter"
	rc.Model = "gpt-4o"
	rc.EndpointType = "chat"
	maxTokens := 100
	rc.Request = &models.ChatCompletionRequest{Model: "gpt-4o",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello world"`)}}, MaxTokens: &maxTokens}
	rc.Metadata["billing_mode"] = models.BillingModeManaged
	return rc
}

// A sandbox key bound to its run's org and user and billed platform_funded is
// created on a control plane that requires a person (the 733 snapshot), passes
// the credits check on a managed call, and is still held to its grant budget.
func TestBoundSandboxKeyPassesCreditsAndKeepsItsGrantBudget(t *testing.T) {
	if bad := authpkg.NotPlatformSetMetadata(sandboxKeyMetadata(true)); len(bad) != 0 {
		t.Fatalf("admin API refuses the sandbox key's metadata: %v", bad)
	}
	// No key list applied yet: create requires org_id and user_id.
	store := authpkg.NewKeyStore(config.AuthConfig{Enabled: true}, true)
	expires := time.Now().Add(time.Hour)
	if unbound, _ := store.CreateExpiring("sandbox-unbound", "simulate-sandbox", nil, nil, sandboxKeyMetadata(false), "off", &expires); unbound != nil {
		t.Fatal("control plane created a sandbox key that names no org_id and user_id")
	}
	key, raw := store.CreateExpiring("sandbox-attempt-1", "simulate-sandbox", nil, nil, sandboxKeyMetadata(true), "off", &expires)
	if key == nil || raw == "" {
		t.Fatal("control plane refused a sandbox key bound to an org and a user")
	}

	// The org has no managed credit: only billing: platform_funded admits it.
	cp, mem := creditsRequired(store)
	ctx := context.Background()
	rc := managedCallFor(key)
	defer rc.Release()
	if res := cp.ProcessRequest(ctx, rc); res.Error != nil {
		t.Fatalf("credits refused the bound sandbox key: %d %s", res.Error.Status, res.Error.Code)
	}
	if a, err := mem.Account(ctx, "org-sbx"); err == nil && (a.HeldMicros != 0 || a.SpentMicros != 0) {
		t.Fatalf("a platform-funded call held the org's credit: %+v", a)
	}
	unfunded := sandboxKeyMetadata(true)
	delete(unfunded, "billing")
	orgPaid := &authpkg.APIKey{ID: "key-org-paid", Name: "sandbox-org-paid", Metadata: unfunded}
	rcOrg := managedCallFor(orgPaid)
	defer rcOrg.Release()
	if res := cp.ProcessRequest(ctx, rcOrg); res.Error == nil {
		t.Fatal("the same key without billing: platform_funded was admitted on an org with no credit")
	}

	scope := keyscopeplugin.New(store, ks.NewSpend(nil))
	first := managedCallFor(key)
	defer first.Release()
	if res := scope.ProcessRequest(ctx, first); res.Error != nil {
		t.Fatalf("first call under the grant refused: %v", res.Error)
	}
	first.Metadata["cost"] = "0.01"
	scope.ProcessResponse(ctx, first)
	next := managedCallFor(key)
	defer next.Release()
	res := scope.ProcessRequest(ctx, next)
	if res.Error == nil {
		t.Fatal("a platform-funded sandbox key went past its grant")
	}
	if res.Error.Status != http.StatusPaymentRequired || res.Error.Code != ks.CodeBudgetExhausted {
		t.Fatalf("got %d %q, want 402 %q", res.Error.Status, res.Error.Code, ks.CodeBudgetExhausted)
	}
}

// Without the binding, the same managed call is refused managed_org_required.
func TestUnboundSandboxKeyIsRefusedManagedOrgRequired(t *testing.T) {
	key := &authpkg.APIKey{ID: "key-unbound", Name: "sandbox-unbound", Metadata: sandboxKeyMetadata(false)}
	rc := managedCallFor(key)
	defer rc.Release()
	cp, _ := creditsRequired(nil)
	res := cp.ProcessRequest(context.Background(), rc)
	if res.Error == nil || res.Error.Status != http.StatusForbidden || res.Error.Code != "managed_org_required" {
		t.Fatalf("got %+v, want 403 managed_org_required", res.Error)
	}
}
