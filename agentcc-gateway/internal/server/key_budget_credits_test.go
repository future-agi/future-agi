package server

import (
	"context"
	"net/http"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	ks "github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	keyscopeplugin "github.com/futureagi/agentcc-gateway/internal/plugins/keyscope"
)

// newKeyBudgetGateway is a gateway whose key has a budget of limit USD, and what that
// key has spent, in micros.
func newKeyBudgetGateway(t *testing.T, limit string) (*managedTestGateway, func() int64) {
	t.Helper()
	g, spent, _ := newKeyBudgetGatewayWith(t, limit)
	return g, spent
}

// newKeyBudgetGatewayWith is newKeyBudgetGateway with extra plugins and the plugin of the
// budget.
func newKeyBudgetGatewayWith(t *testing.T, limit string, extra ...pipeline.Plugin) (*managedTestGateway, func() int64, *keyscopeplugin.Plugin) {
	t.Helper()
	keys := []config.AuthKeyConfig{{
		Name: "org-user", Key: managedOrgKey, Owner: "user", KeyType: "byok",
		Metadata: map[string]string{"org_id": "org-m", ks.MetaBudgetLimitUSD: limit, ks.MetaBudgetPeriod: "monthly"},
	}}
	store := auth.NewKeyStore(config.AuthConfig{Enabled: true, Keys: keys})
	spend := ks.NewSpend(nil)
	budgetPlugin := keyscopeplugin.New(store, spend)
	g := newManagedTestGatewayWith(t, managedOptIn(), managedGatewayOptions{
		authPlugin:   true,
		configure:    func(cfg *config.Config) { cfg.Auth.Keys = keys },
		extraPlugins: append(extra, budgetPlugin),
	})
	g.ledger.SetMicros("org-m", auth.USDToMicros(1))
	key := store.Lookup(managedOrgKey)
	budget, ok := ks.ParseBudget(store.MetadataOf(key))
	if !ok {
		t.Fatal("the key has no budget")
	}
	return g, func() int64 { return spend.Spent("org-m", key.ID, budget, time.Now()) }, budgetPlugin
}

// A key's budget counts what credits charged, also for a call without an answer.
func TestKeyBudgetCountsTheChargeWithoutAnAnswer(t *testing.T) {
	for _, surface := range managedSurfaces {
		t.Run(surface, func(t *testing.T) {
			g, spent := newKeyBudgetGateway(t, "1.00")
			atHoldHangingUpstream(g, g.managed, true)
			atHoldStreamToEnd(t, g, surface, atHoldStreamBody(surface), map[string]string{"x-agentcc-request-timeout": "300"})
			charged, _ := settledAccount(t, g)
			if got := spent(); charged != unansweredCharge(surface) || got != charged {
				t.Errorf("the key's budget counts %d, credits charged %d; want both %d", got, charged, unansweredCharge(surface))
			}
		})
	}
}

// A spent key budget still refuses the call before anything is held on credits.
func TestSpentKeyBudgetPlacesNoHold(t *testing.T) {
	for _, surface := range managedSurfaces {
		t.Run(surface, func(t *testing.T) {
			g, spent := newKeyBudgetGateway(t, "0.000001")
			if w := atHoldStreamStart(context.Background(), g, surface, nil); w.Code != http.StatusOK {
				t.Fatalf("the first call answered %d: %s", w.Code, w.Body)
			}
			before, _ := settledAccount(t, g)
			if spent() <= 0 {
				t.Fatal("the first call was not counted")
			}
			if w := atHoldStreamStart(context.Background(), g, surface, nil); w.Code != http.StatusPaymentRequired {
				t.Fatalf("answered %d, want 402: %s", w.Code, w.Body)
			}
			acct := g.account(t, "org-m")
			if g.managed.calls() != 1 || acct.SpentMicros != before || acct.HeldMicros != 0 || len(g.outbox("org-m")) != 1 {
				t.Errorf("%d calls, account %+v, %d records; want no trace of the second call", g.managed.calls(), acct, len(g.outbox("org-m")))
			}
		})
	}
}

// A key's budget does not count a search or a similar call.
func TestKeyBudgetDoesNotCountACapabilityCall(t *testing.T) {
	spend := ks.NewSpend(nil)
	g := newCapcoreGatewayWith(t, capcoreOrgConfig([]string{"echo-a"}, true), 500,
		map[string]string{ks.MetaBudgetLimitUSD: "1.00", ks.MetaBudgetPeriod: "monthly"},
		func(keys *auth.KeyStore) pipeline.Plugin { return keyscopeplugin.New(keys, spend) })
	g.grant(t, 100_000)
	if w := g.post(t, "req-key-budget", `{"input":{"q":"hello"}}`); w.Code != http.StatusOK {
		t.Fatalf("answered %d: %s", w.Code, w.Body)
	}
	acct, err := g.ledger.Account(context.Background(), capcoreOrg)
	if err != nil || acct.SpentMicros <= 0 {
		t.Fatalf("account %+v, %v; want a charge", acct, err)
	}
	key := g.keys.Lookup(capcoreKey)
	budget, _ := ks.ParseBudget(g.keys.MetadataOf(key))
	if got := spend.Spent(capcoreOrg, key.ID, budget, time.Now()); !budget.Valid() || got != 0 {
		t.Errorf("the key's budget (%+v) counts %d, want 0", budget, got)
	}
}
