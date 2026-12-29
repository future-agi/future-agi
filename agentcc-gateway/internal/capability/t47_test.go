package capability

import (
	"context"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// An org that switches managed tools off for workspace ws-1 refuses managed to
// every call whose workspace is not known from the key's authority: a key with
// no workspace, an org-wide grant, or a label-shaped value that is not set.
func TestWorkspaceUnresolvedFailsClosedWhenTheOrgHasAnOverride(t *testing.T) {
	for _, tt := range []struct {
		name      string
		workspace *string
		wantCode  int
		reason    string
	}{
		{"no workspace on the key", nil, http.StatusServiceUnavailable, ReasonWorkspaceUnresolved},
		{"an empty workspace", ptr(""), http.StatusServiceUnavailable, ReasonWorkspaceUnresolved},
		{"an org-wide grant", ptr("-"), http.StatusServiceUnavailable, ReasonWorkspaceUnresolved},
		{"the authoritative workspace switched off", ptr("ws-1"), http.StatusForbidden, ReasonManagedToolsDisabled},
		{"an authoritative workspace with no override", ptr("ws-2"), 0, ""},
	} {
		t.Run(tt.name, func(t *testing.T) {
			ledger := testLedger(t)
			tc := newTestCore(t, coreSetup{capability: "echo", cards: echoFixtureCards(t), managed: []string{"echo-a"}, ledger: ledger})
			grant(t, ledger, testOrg, 100_000)
			org := managedSwitch(toolsOnlyOrg(), true, map[string]bool{"ws-1": false})
			rc := newRC(t, "req-ws-closed")
			if tt.workspace != nil {
				rc.Metadata["key_workspace_id"] = *tt.workspace
			}
			_, err := tc.Do(context.Background(), rc, "echo", Request{Org: org})
			if tt.wantCode == 0 {
				if err != nil {
					t.Fatalf("served call refused: %v", err)
				}
				return
			}
			apiErr, ok := err.(*models.APIError)
			if !ok || apiErr.Status != tt.wantCode || reasonOf(apiErr) != tt.reason {
				t.Fatalf("error %v, want %d %s", err, tt.wantCode, tt.reason)
			}
			if n := tc.vendors.count("echo-a"); n != 0 {
				t.Fatalf("the vendor was called %d times", n)
			}
			if acct := account(t, ledger, testOrg); acct.HeldMicros != 0 || acct.SpentMicros != 0 {
				t.Fatalf("account = %+v, want nothing held or spent", acct)
			}
			if tc.ManagedAvailable(rc, "echo", "echo-a", Request{Org: org}) {
				t.Fatal("managed reported available")
			}
		})
	}
}

// An org with no workspace override is unaffected by an unknown workspace, and
// BYOK is never refused for one.
func TestWorkspaceUnresolvedOnlyAffectsManagedWithAnOverride(t *testing.T) {
	ledger := testLedger(t)
	tc := newTestCore(t, coreSetup{capability: "echo", cards: echoFixtureCards(t), managed: []string{"echo-a"}, ledger: ledger})
	grant(t, ledger, testOrg, 100_000)
	if _, err := tc.Do(context.Background(), newRC(t, "req-ws-none"), "echo", Request{Org: managedSwitch(toolsOnlyOrg(), true, nil)}); err != nil {
		t.Fatalf("no override: %v", err)
	}
	byok := withBYOK(managedSwitch(toolsOnlyOrg(), true, map[string]bool{"ws-1": false}), "echo-a")
	if _, err := tc.Do(context.Background(), newRC(t, "req-ws-byok"), "echo", Request{Org: byok}); err != nil {
		t.Fatalf("byok refused for an unknown workspace: %v", err)
	}
}

func ptr[T any](v T) *T { return &v }

// Configuring echo lets only the echo vendors be plain http on a private
// address; another vendor in the same core is still refused.
func TestOnlyEchoVendorsMayBePrivate(t *testing.T) {
	cfg := &config.Config{}
	if got := PrivateVendorHosts(cfg); len(got) != 0 {
		t.Fatalf("no echo configured: %v", got)
	}
	cfg.Capabilities.PerCapability = map[string]config.CapabilityConfig{EchoCapability: {}, "search": {}}
	got := PrivateVendorHosts(cfg)
	if len(got) != 2 || !got["echo/echo-a"] || !got["echo/echo-b"] {
		t.Fatalf("PrivateVendorHosts = %v, want the echo vendors only", got)
	}

	ledger := testLedger(t)
	tc := newTestCore(t, coreSetup{capability: "echo", cards: echoFixtureCards(t), managed: []string{"echo-a", "echo-b"}, ledger: ledger, strictEgress: true})
	grant(t, ledger, testOrg, 100_000)
	tc.Core.opts.PrivateVendorHosts = map[string]bool{"echo/echo-a": true}
	org := orgConfig("echo", []string{"echo-a", "echo-b"}, true)

	if _, err := tc.Do(context.Background(), newRC(t, "req-priv-a"), "echo", Request{Org: org, Providers: []string{"echo-a"}}); err != nil {
		t.Fatalf("echo-a (allowed private) refused: %v", err)
	}
	_, err := tc.Do(context.Background(), newRC(t, "req-priv-b"), "echo", Request{Org: org, Providers: []string{"echo-b"}})
	apiErr, ok := err.(*models.APIError)
	if !ok || reasonOf(apiErr) != ReasonVendorEndpointNotAllowed {
		t.Fatalf("echo-b error %v, want vendor_endpoint_not_allowed", err)
	}
	if n := tc.vendors.count("echo-b"); n != 0 {
		t.Fatalf("echo-b was dialled %d times", n)
	}
	// The client of a vendor that is not allowed dials public addresses only.
	if tc.Core.allowPrivate("echo", "echo-b") || !tc.Core.allowPrivate("echo", "echo-a") {
		t.Fatal("allowPrivate does not follow PrivateVendorHosts")
	}
}

// managed_available applies the settlement switch: with settlement emission
// off a managed call is refused, so it is reported unavailable.
func TestManagedAvailableFollowsSettlementEmit(t *testing.T) {
	for _, emitOff := range []bool{false, true} {
		ledger := testLedger(t)
		tc := newTestCore(t, coreSetup{capability: "echo", cards: echoFixtureCards(t), managed: []string{"echo-a"}, ledger: ledger, emitOff: emitOff})
		grant(t, ledger, testOrg, 100_000)
		org := orgConfig("echo", []string{"echo-a"}, true)
		got := tc.ManagedAvailable(newRC(t, "req-avail"), "echo", "echo-a", Request{Org: org})
		if got == emitOff {
			t.Fatalf("emitOff=%v: ManagedAvailable = %v", emitOff, got)
		}
		_, err := tc.Do(context.Background(), newRC(t, "req-avail-do"), "echo", Request{Org: org})
		if (err == nil) != got {
			t.Fatalf("emitOff=%v: Do err=%v disagrees with availability %v", emitOff, err, got)
		}
	}
}
