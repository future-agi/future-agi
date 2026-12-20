package capability

import (
	"context"
	"encoding/json"
	"log/slog"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Hard cap and switches for managed tools (instant-t3). Defaults are ON.

func isCreditRefusal(t *testing.T, err error) {
	t.Helper()
	apiErr, ok := err.(*models.APIError)
	if !ok || apiErr.Status != http.StatusPaymentRequired {
		t.Fatalf("error %v, want a 402 credit refusal", err)
	}
}

// toolsOnlyOrg enables echo with no mcp.managed_tools block at all: the
// hosted default, managed ON.
func toolsOnlyOrg() *tenant.OrgConfig {
	org := orgConfig("echo", []string{"echo-a"}, false)
	return org
}

func managedSwitch(org *tenant.OrgConfig, enabled bool, workspaces map[string]bool) *tenant.OrgConfig {
	m := &tenant.ToolsManagedConfig{Enabled: &enabled}
	if len(workspaces) > 0 {
		m.Workspaces = map[string]*bool{}
		for w, v := range workspaces {
			v := v
			m.Workspaces[w] = &v
		}
	}
	org.Tools.Managed = m
	return org
}

// capLogs collects slog output for the test.
type capLogBuf struct {
	mu sync.Mutex
	b  strings.Builder
}

func (l *capLogBuf) Write(p []byte) (int, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.b.Write(p)
}

func (l *capLogBuf) String() string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.b.String()
}

func capLogs(t *testing.T) *capLogBuf {
	t.Helper()
	l := &capLogBuf{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(l, nil)))
	t.Cleanup(func() { slog.SetDefault(prev) })
	return l
}

// 402 before any vendor call, at the exact boundary: a grant one micro short
// of the worst-case hold refuses; exactly the hold serves.
func TestCapRefusesAtTheBoundaryBeforeDispatch(t *testing.T) {
	for _, tt := range []struct {
		name    string
		granted int64
		served  bool
	}{{"one micro short", 999, false}, {"exactly the hold", 1000, true}} {
		t.Run(tt.name, func(t *testing.T) {
			ledger := testLedger(t)
			tc := newTestCore(t, coreSetup{capability: "echo", cards: echoFixtureCards(t), managed: []string{"echo-a"}, ledger: ledger})
			grant(t, ledger, testOrg, tt.granted)
			_, _, err := tc.call(t, "req-cap", "echo", Request{Org: toolsOnlyOrg()})
			if tt.served {
				if err != nil {
					t.Fatal(err)
				}
				return
			}
			isCreditRefusal(t, err)
			if tc.vendors.count("echo-a") != 0 {
				t.Fatal("the vendor was called before the cap refused")
			}
		})
	}
}

// One ledger, one cap: a model call's spend leaves a tool call too little.
func TestModelAndToolCallsShareOneCap(t *testing.T) {
	ledger := testLedger(t)
	tc := newTestCore(t, coreSetup{capability: "echo", cards: echoFixtureCards(t), managed: []string{"echo-a"}, ledger: ledger})
	grant(t, ledger, testOrg, 1500)
	ctx := context.Background()
	if res, err := ledger.Reserve(ctx, testOrg, "model-call", 800, 0, billing.ReserveNew); err != nil || res.Status != billing.ReserveOK {
		t.Fatalf("model hold: %+v %v", res, err)
	}
	if _, err := ledger.Settle(ctx, testOrg, "model-call", billing.Settlement{RequestID: "model-call", OrgID: testOrg, BilledMicros: 800, HoldMicros: 800}); err != nil {
		t.Fatal(err)
	}
	_, _, err := tc.call(t, "req-share", "echo", Request{Org: toolsOnlyOrg()})
	isCreditRefusal(t, err)
	if tc.vendors.count("echo-a") != 0 {
		t.Fatal("the vendor was called")
	}
}

// The cap counts spend whose outbox record never drains (dead-lettered): the
// hot-path spent counter advances at settle time, so a call that would cross
// the cap is refused. STOP rule: if this fails, managed tools stay OFF.
func TestCapCountsSpendWhoseRecordsNeverDrain(t *testing.T) {
	ledger := testLedger(t)
	tc := newTestCore(t, coreSetup{capability: "echo", cards: echoFixtureCards(t), managed: []string{"echo-a"}, ledger: ledger})
	grant(t, ledger, testOrg, 3500)
	for i := 0; i < 3; i++ { // the outbox is never drained in this test: every record is "dead"
		if _, _, err := tc.call(t, "req-dead-"+string(rune('a'+i)), "echo", Request{Org: toolsOnlyOrg()}); err != nil {
			t.Fatal(err)
		}
	}
	if acct := account(t, ledger, testOrg); acct.SpentMicros != 3000 {
		t.Fatalf("spent = %d, want 3000 advanced at settle time", acct.SpentMicros)
	}
	_, _, err := tc.call(t, "req-dead-over", "echo", Request{Org: toolsOnlyOrg()})
	isCreditRefusal(t, err)
	if tc.vendors.count("echo-a") != 3 {
		t.Fatalf("vendor calls = %d, want 3", tc.vendors.count("echo-a"))
	}
}

// a. An account whose state cannot be read: 503 account_state_missing, no
// vendor call, nothing booked.
func TestUnknownAccountStateRefusesWithoutServing(t *testing.T) {
	ledger := testLedger(t) // no grant: no account
	tc := newTestCore(t, coreSetup{capability: "echo", cards: echoFixtureCards(t), managed: []string{"echo-a"}, ledger: ledger})
	_, _, err := tc.call(t, "req-noacct", "echo", Request{Org: toolsOnlyOrg()})
	apiErr := wantAPIError(t, err, http.StatusServiceUnavailable, "managed_billing_unavailable")
	if meta, ok := apiErr.Metadata.(models.PaymentMeta); !ok || meta.Reason != models.ReasonAccountStateMissing {
		t.Fatalf("metadata = %+v, want reason account_state_missing", apiErr.Metadata)
	}
	if tc.vendors.count("echo-a") != 0 || len(outbox(t, ledger, testOrg)) != 0 {
		t.Fatal("a call was served or booked")
	}
}

// c. N concurrent admissions near the cap: spent + held never exceeds granted.
func TestConcurrentAdmissionsNeverExceedTheCap(t *testing.T) {
	ledger := testLedger(t)
	tc := newTestCore(t, coreSetup{capability: "echo", cards: echoFixtureCards(t), managed: []string{"echo-a"}, ledger: ledger})
	const granted = 5000 // five 1000-micro calls fit
	grant(t, ledger, testOrg, granted)
	var wg sync.WaitGroup
	var served, refused atomic.Int64
	for i := 0; i < 40; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.RequestID = "req-conc-" + string(rune('A'+i/26)) + string(rune('a'+i%26))
			rc.Metadata["org_id"], rc.Metadata["auth_key_id"] = testOrg, "key-1"
			_, err := tc.Do(context.Background(), rc, "echo", Request{Org: toolsOnlyOrg(), Body: json.RawMessage(`{}`)})
			if err == nil {
				served.Add(1)
			} else {
				refused.Add(1)
			}
		}(i)
	}
	wg.Wait()
	acct := account(t, ledger, testOrg)
	if acct.SpentMicros+acct.HeldMicros > granted || served.Load() != 5 {
		t.Fatalf("spent %d + held %d vs granted %d, served %d refused %d", acct.SpentMicros, acct.HeldMicros, granted, served.Load(), refused.Load())
	}
}

// d. A settle never exceeds its hold: a vendor that reports more than the
// hold bills the hold, and the over-cost is flagged, never charged past the cap.
func TestSettleNeverExceedsItsHold(t *testing.T) {
	logs := capLogs(t)
	ledger := testLedger(t)
	tc := newTestCore(t, coreSetup{capability: "echo", cards: echoFixtureCards(t), managed: []string{"echo-a"}, ledger: ledger})
	grant(t, ledger, testOrg, 1000)
	body := json.RawMessage(`{"usage":{"units":50}}`)
	if _, _, err := tc.call(t, "req-over", "echo", Request{Org: toolsOnlyOrg(), Body: body}); err != nil {
		t.Fatal(err)
	}
	acct := account(t, ledger, testOrg)
	if acct.SpentMicros > 1000 {
		t.Fatalf("spent %d past the cap of 1000", acct.SpentMicros)
	}
	out := outbox(t, ledger, testOrg)
	if len(out) != 1 || out[0]["billed_micros"] != "1000" {
		t.Fatalf("outbox %v: want one record billed at the hold, 1000", out)
	}
	if out[0]["platform_loss_micros"] != "49000" {
		t.Fatalf("the platform loss is not on the settlement record: %v", out[0])
	}
	if !strings.Contains(logs.String(), "platform_loss_micros=49000") {
		t.Fatalf("the over-cost was not flagged as a platform loss:\n%s", logs.String())
	}
}

// f. A replay of the same hold/event key books once.
func TestReplayedSettlementBooksOnce(t *testing.T) {
	ledger := testLedger(t)
	grant(t, ledger, testOrg, 10_000)
	ctx := context.Background()
	if res, err := ledger.Reserve(ctx, testOrg, "evt-1", 1000, 0, billing.ReserveNew); err != nil || res.Status != billing.ReserveOK {
		t.Fatalf("%+v %v", res, err)
	}
	rec := billing.Settlement{RequestID: "evt-1", OrgID: testOrg, BilledMicros: 1000, HoldMicros: 1000}
	for i := 0; i < 3; i++ {
		if _, err := ledger.Settle(ctx, testOrg, "evt-1", rec); err != nil {
			t.Fatal(err)
		}
	}
	if acct := account(t, ledger, testOrg); acct.SpentMicros != 1000 || len(outbox(t, ledger, testOrg)) != 1 {
		t.Fatalf("spent %d, outbox %d: want one booking", acct.SpentMicros, len(outbox(t, ledger, testOrg)))
	}
}

// g. A BYOK call is $0, never held, never counted against the cap.
func TestBYOKCallIsNotCounted(t *testing.T) {
	ledger := testLedger(t)
	tc := newTestCore(t, coreSetup{capability: "echo", cards: echoFixtureCards(t), managed: []string{"echo-a"}, ledger: ledger})
	grant(t, ledger, testOrg, 10)
	org := withBYOK(orgConfig("echo", []string{"echo-a"}, false), "echo-a")
	if _, _, err := tc.call(t, "req-byo", "echo", Request{Org: org}); err != nil {
		t.Fatal(err)
	}
	if acct := account(t, ledger, testOrg); acct.SpentMicros != 0 || acct.HeldMicros != 0 {
		t.Fatalf("a BYOK call touched the cap: %+v", acct)
	}
}

// The default is ON: an org with no managed-tools settings at all is served
// by the managed key. Org off, or its workspace off, refuses 403
// managed_tools_disabled with no hold; a workspace on overrides an org off.
func TestManagedSwitchDefaultsOnAndWorkspaceOverrides(t *testing.T) {
	for _, tt := range []struct {
		name      string
		org       func() *tenant.OrgConfig
		workspace string
		served    bool
	}{
		{"default on", toolsOnlyOrg, "", true},
		{"org off", func() *tenant.OrgConfig { return managedSwitch(toolsOnlyOrg(), false, nil) }, "", false},
		{"workspace off beats org on", func() *tenant.OrgConfig { return managedSwitch(toolsOnlyOrg(), true, map[string]bool{"ws-1": false}) }, "ws-1", false},
		{"workspace on beats org off", func() *tenant.OrgConfig { return managedSwitch(toolsOnlyOrg(), false, map[string]bool{"ws-1": true}) }, "ws-1", true},
		{"other workspace follows the org", func() *tenant.OrgConfig { return managedSwitch(toolsOnlyOrg(), false, map[string]bool{"ws-1": true}) }, "ws-2", false},
	} {
		t.Run(tt.name, func(t *testing.T) {
			ledger := &recordingLedger{Ledger: testLedger(t)}
			tc := newTestCore(t, coreSetup{capability: "echo", cards: echoFixtureCards(t), managed: []string{"echo-a"}, ledger: ledger})
			grant(t, ledger, testOrg, 100_000)
			_, _, err := tc.call(t, "req-sw", "echo", Request{Org: tt.org(), Workspace: tt.workspace})
			if tt.served {
				if err != nil {
					t.Fatal(err)
				}
				return
			}
			apiErr, ok := err.(*models.APIError)
			if !ok || apiErr.Status != http.StatusForbidden || apiErr.Code != ReasonManagedToolsDisabled || reasonOf(apiErr) != ReasonManagedToolsDisabled {
				t.Fatalf("error %v, want 403 with reason managed_tools_disabled", err)
			}
			if len(ledger.holds) != 0 || tc.vendors.count("echo-a") != 0 {
				t.Fatal("a hold or a vendor call happened")
			}
		})
	}
}

// managed_available is per vendor, for the caller: it follows the switches and the cap.
func TestManagedAvailableReflectsSwitchesAndCap(t *testing.T) {
	ledger := testLedger(t)
	tc := newTestCore(t, coreSetup{capability: "echo", cards: echoFixtureCards(t), managed: []string{"echo-a"}, ledger: ledger})
	grant(t, ledger, testOrg, 100_000)
	rc := newRC(t, "req-avail")
	if !tc.ManagedAvailable(rc, "echo", "echo-a", Request{Org: toolsOnlyOrg()}) {
		t.Fatal("managed_available false with the default switch and credit")
	}
	if tc.ManagedAvailable(rc, "echo", "echo-a", Request{Org: managedSwitch(toolsOnlyOrg(), false, nil)}) {
		t.Fatal("managed_available true with the org switch off")
	}
	if tc.ManagedAvailable(rc, "echo", "echo-b", Request{Org: toolsOnlyOrg()}) {
		t.Fatal("managed_available true for a vendor with no managed key")
	}
	grant(t, ledger, "org-broke", 0)
	broke := newRC(t, "req-avail-broke")
	broke.Metadata["org_id"] = "org-broke"
	if tc.ManagedAvailable(broke, "echo", "echo-a", Request{Org: toolsOnlyOrg()}) {
		t.Fatal("managed_available true with no credit left")
	}
}

// Unbounded requests are refused at admission: a call whose worst case is
// beyond the per-call ceiling, on a SKU with no max_usd_per_call, never
// reaches the vendor.
func TestUnboundedRequestRefusedAtAdmission(t *testing.T) {
	ledger := testLedger(t)
	tc := newTestCore(t, coreSetup{capability: "echo", cards: echoFixtureCards(t), managed: []string{"echo-a"}, ledger: ledger})
	grant(t, ledger, testOrg, 1_000_000_000)
	_, _, err := tc.call(t, "req-unbounded", "echo", Request{Org: toolsOnlyOrg(), Units: 1e9})
	if err == nil {
		t.Fatal("an unbounded request was served")
	}
	if tc.vendors.count("echo-a") != 0 || len(outbox(t, ledger, testOrg)) != 0 {
		t.Fatal("the vendor was called or a hold booked")
	}
}
