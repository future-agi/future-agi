package keyscope

import (
	"context"
	"net/http"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	ks "github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A per-run sandbox key minted on a control-plane gateway with a grant
// budget and no scopes is held to that budget: the first call passes and the
// call after the grant is spent is refused 402 agent_key_budget_exhausted,
// also as the platform-funded, platform-org key Simulate now mints.
func TestSandboxEphemeralKeyGrantBudgetEnforced(t *testing.T) {
	metadata := map[string]string{
		"budget_limit_usd": "0.01",
		"budget_period":    "grant",
		"scope":            "simulate_sandbox",
		"run_id":           "build-test-1",
		"ephemeral":        "true",
		"max_spend_usd":    "0.01",
		"org_id":           "11111111-1111-4111-8111-111111111111",
		"user_id":          "sandbox:build-test-1",
		"billing":          "platform_funded",
	}
	if bad := auth.NotPlatformSetMetadata(metadata); len(bad) != 0 {
		t.Fatalf("admin API refuses the sandbox key's metadata: %v", bad)
	}

	store := auth.NewKeyStore(config.AuthConfig{Enabled: true}, true)
	store.SyncFromHashes([]auth.SyncedKey{{ID: "key_other", Name: "other", KeyHash: auth.HashKey("sk-agentcc-other")}})
	expires := time.Now().Add(time.Hour)
	created, raw := store.CreateExpiring("sandbox-build-test-1", "simulate-sandbox", nil, nil, metadata, "off", &expires)
	if created == nil || raw == "" {
		t.Fatal("control-plane store refused the sandbox key after a pre-733 key list")
	}

	p := New(store, ks.NewSpend(nil))
	ctx := context.Background()
	platformFunded := func(rc *models.RequestContext) *models.RequestContext {
		rc.Metadata[models.MetadataKeyBilling] = models.BillingPlatformFunded
		return rc
	}
	rc1 := platformFunded(rcFor(created))
	if res := p.ProcessRequest(ctx, rc1); res.Error != nil {
		t.Fatalf("first call under the grant refused: %v", res.Error)
	}
	rc1.Metadata["cost"] = "0.01"
	p.ProcessResponse(ctx, rc1)

	res := p.ProcessRequest(ctx, platformFunded(rcFor(created)))
	if res.Error == nil {
		t.Fatal("call after the grant was spent was let through")
	}
	if status, code, _ := refusal(t, res.Error); status != http.StatusPaymentRequired || code != ks.CodeBudgetExhausted {
		t.Fatalf("got %d %q, want 402 %q", status, code, ks.CodeBudgetExhausted)
	}
}
