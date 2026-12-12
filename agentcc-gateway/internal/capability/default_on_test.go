package capability

import (
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// bareOrg is an org with no tools or mcp block at all.
func bareOrg() *tenant.OrgConfig {
	return &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{}}
}

// An org with no tools.capabilities block calls a priced capability on its
// own key.
func TestDefaultOnBYOKServed(t *testing.T) {
	tc := newTestCore(t, coreSetup{capability: "echo", cards: echoFixtureCards(t), managed: []string{"echo-a"}, markupBps: 500})
	_, res, err := tc.call(t, "req-default-byok", "echo", Request{Org: withBYOK(bareOrg(), "echo-a")})
	if err != nil {
		t.Fatal(err)
	}
	if res.Usage.BillingMode != BillingBYOK {
		t.Fatalf("billing mode %s, want byok", res.Usage.BillingMode)
	}
}

// ... and on managed credit: held and settled.
func TestDefaultOnManagedHeldAndSettled(t *testing.T) {
	ledger := testLedger(t)
	tc := newTestCore(t, coreSetup{capability: "echo", cards: echoFixtureCards(t), managed: []string{"echo-a"}, ledger: ledger, markupBps: 500})
	grant(t, ledger, testOrg, 10_000)
	_, res, err := tc.call(t, "req-default-managed", "echo", Request{Org: bareOrg(), Providers: []string{"echo-a"}})
	if err != nil {
		t.Fatal(err)
	}
	if got := res.Attempts[len(res.Attempts)-1].BilledCostMicros; got != 1050 {
		t.Fatalf("billed %d micros, want 1050", got)
	}
	if acct := account(t, ledger, testOrg); acct.SpentMicros != 1050 || acct.HeldMicros != 0 {
		t.Fatalf("account = %+v, want 1050 spent, nothing held", acct)
	}
}

// An explicit enabled: false still turns the capability off.
func TestExplicitFalseStaysOff(t *testing.T) {
	tc := newTestCore(t, coreSetup{capability: "echo", cards: echoFixtureCards(t), managed: []string{"echo-a"}, markupBps: 500})
	off := false
	org := withBYOK(bareOrg(), "echo-a")
	org.Tools = &tenant.ToolsConfig{Capabilities: map[string]*tenant.ToolsCapabilityConfig{"echo": {Enabled: &off}}}
	_, _, err := tc.call(t, "req-explicit-off", "echo", Request{Org: org})
	apiErr := wantAPIError(t, err, http.StatusForbidden, CodePolicyTermsViolation)
	if reasonOf(apiErr) != PolicyCapabilityNotEnabled {
		t.Fatalf("reason %q, want %s", reasonOf(apiErr), PolicyCapabilityNotEnabled)
	}
	if n := tc.vendors.count("echo-a"); n != 0 {
		t.Fatalf("vendor called %d times", n)
	}
}

// A capability with no priced card stays off unless the org turns it on.
func TestNoPricedCardStaysOff(t *testing.T) {
	free := func(c *Card) { c.SKUs[0].USDPerUnit = 0 }
	tc := newTestCore(t, coreSetup{capability: "echo", cards: []*Card{card("echo", "echo-a", 0, free)}, managed: []string{"echo-a"}, markupBps: 500})
	_, _, err := tc.call(t, "req-no-priced", "echo", Request{Org: withBYOK(bareOrg(), "echo-a")})
	apiErr := wantAPIError(t, err, http.StatusForbidden, CodePolicyTermsViolation)
	if reasonOf(apiErr) != PolicyCapabilityNotEnabled {
		t.Fatalf("reason %q, want %s", reasonOf(apiErr), PolicyCapabilityNotEnabled)
	}
	on := true
	org := withBYOK(bareOrg(), "echo-a")
	org.Tools = &tenant.ToolsConfig{Capabilities: map[string]*tenant.ToolsCapabilityConfig{"echo": {Enabled: &on}}}
	if _, _, err := tc.call(t, "req-no-priced-on", "echo", Request{Org: org}); err != nil {
		t.Fatalf("explicit enabled: true refused: %v", err)
	}
}

// The default opens no spend path: a managed call with zero credit is 402.
func TestDefaultOnManagedZeroCreditStill402(t *testing.T) {
	ledger := testLedger(t)
	tc := newTestCore(t, coreSetup{capability: "echo", cards: echoFixtureCards(t), managed: []string{"echo-a"}, ledger: ledger, markupBps: 500})
	grant(t, ledger, testOrg, 0)
	_, _, err := tc.call(t, "req-default-zero", "echo", Request{Org: bareOrg(), Providers: []string{"echo-a"}})
	wantAPIError(t, err, http.StatusPaymentRequired, codeCreditsExhausted)
	if n := tc.vendors.count("echo-a"); n != 0 {
		t.Fatalf("vendor called %d times, want 0", n)
	}
}
