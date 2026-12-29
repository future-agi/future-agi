package capability

import (
	"context"
	"encoding/json"
	"math"
	"net/http"
	"regexp"
	"strconv"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
)

// instant-t2 metering: every managed tool attempt holds the card's worst case
// before any upstream I/O, settles once as the existing managed-spend record
// with product "tool", and never settles above its hold.

// toolCard is a managed card whose only SKU sells results at $0.01 each.
func toolCard(mutate ...func(*Card)) *Card {
	return card("echo", "echo-a", 0, func(c *Card) {
		c.SKUs = []SKU{{SKU: "echo.results", Unit: "result", USDPerUnit: 0.01, FreeOnFailure: true, MaxUnitsPerCall: 10}}
		for _, m := range mutate {
			m(c)
		}
	})
}

// toolLedger records each hold and what the account looked like when it was
// taken, and lets a test run code between the hold and the dispatch.
type toolLedger struct {
	billing.Ledger
	mu        sync.Mutex
	ttls      []time.Duration
	afterHold func()
}

func (l *toolLedger) Reserve(ctx context.Context, org, holdID string, micros int64, ttl time.Duration, mode billing.ReserveMode) (billing.ReserveResult, error) {
	res, err := l.Ledger.Reserve(ctx, org, holdID, micros, ttl, mode)
	l.mu.Lock()
	l.ttls = append(l.ttls, ttl)
	hook := l.afterHold
	l.mu.Unlock()
	if hook != nil && err == nil {
		hook()
	}
	return res, err
}

func toolCore(t *testing.T, ledger billing.Ledger, c *Card, adapter Adapter, mutate ...func(*coreSetup)) *testCore {
	t.Helper()
	s := coreSetup{capability: "echo", cards: []*Card{c}, managed: []string{"echo-a"}, ledger: ledger}
	if adapter != nil {
		s.adapters = map[string]Adapter{"echo-a": adapter}
	}
	for _, m := range mutate {
		m(&s)
	}
	tc := newTestCore(t, s)
	grant(t, ledger, testOrg, 100_000_000)
	return tc
}

func answers(units []Unit, cost *float64) Adapter { return reports(units, cost) }

// records is the org's outbox on l, through a toolLedger if l is one.
func records(t *testing.T, l billing.Ledger) []map[string]string {
	t.Helper()
	if tl, ok := l.(*toolLedger); ok {
		l = tl.Ledger
	}
	return outbox(t, l, testOrg)
}

func spendOf(t *testing.T, l billing.Ledger) map[string]string {
	t.Helper()
	out := records(t, l)
	if len(out) != 1 {
		t.Fatalf("outbox = %v, want one record", out)
	}
	return out[0]
}

// The settlement is the existing managed spend kind, marked as a tool.
func TestToolSettlementCarriesToolFieldsOnTheSpendKind(t *testing.T) {
	ledger := testLedger(t)
	tc := toolCore(t, ledger, toolCard(), nil)
	_, _, err := tc.call(t, "req-tool", "echo", Request{Org: orgConfig("echo", []string{"echo-a"}, true), Units: 3})
	if err != nil {
		t.Fatal(err)
	}
	rec := spendOf(t, ledger)
	want := map[string]string{"v": "2", "kind": "spend", "product": "tool", "dimension": "echo", "provider": "echo-a",
		"model": "echo.results", "unit": "result", "quantity": "3.000000", "charge_state": "priced", "platform_loss_micros": "0",
		"cost_source": "price_card", "usage_estimated": "1", "org_id": testOrg, "api_key_id": "key-1", "workspace_id": ""}
	for k, v := range want {
		if k == "workspace_id" {
			continue
		}
		if rec[k] != v {
			t.Errorf("record %s = %q, want %q", k, rec[k], v)
		}
	}
	if rec["catalog_snapshot_id"] == "" || rec["policy_version"] == "" {
		t.Errorf("no price provenance: snapshot %q policy %q", rec["catalog_snapshot_id"], rec["policy_version"])
	}
	if ts, _ := strconv.ParseInt(rec["ts_ms"], 10, 64); ts <= 0 {
		t.Errorf("ts_ms = %q", rec["ts_ms"])
	}
	var receipt struct {
		Contract string          `json:"contract"`
		Lines    json.RawMessage `json:"lines"`
	}
	if err := json.Unmarshal([]byte(rec["dimensions"]), &receipt); err != nil || receipt.Contract == "" || string(receipt.Lines) != "[]" {
		t.Errorf("dimensions = %q (%v): want a v2 receipt with no lines", rec["dimensions"], err)
	}
}

// Every tool call has its own idempotency key, derived only from the
// gateway's attempt id (never from anything the caller sends), so a replay of
// one attempt carries the same key and two attempts never share one.
func TestEveryToolCallHasItsOwnStableIdempotencyKey(t *testing.T) {
	keyRe := regexp.MustCompile(`^[A-Za-z0-9:_.-]{1,128}$`)
	ledger := testLedger(t)
	tc := toolCore(t, ledger, toolCard(), nil)
	rc := newRC(t, "req-two")
	org := orgConfig("echo", []string{"echo-a"}, true)
	for i := 0; i < 2; i++ {
		if _, err := tc.Do(context.Background(), rc, "echo", Request{Org: org, Body: json.RawMessage(`{}`)}); err != nil {
			t.Fatal(err)
		}
	}
	out := records(t, ledger)
	if len(out) != 2 || out[0]["idempotency_key"] == out[1]["idempotency_key"] {
		t.Fatalf("outbox = %v, want two records with distinct idempotency keys", out)
	}
	for _, r := range out {
		if !keyRe.MatchString(r["idempotency_key"]) {
			t.Errorf("idempotency_key %q is not a valid key", r["idempotency_key"])
		}
		if r["idempotency_key"] != "tool:"+r["request_id"] {
			t.Errorf("idempotency_key %q is not derived from the attempt id %q", r["idempotency_key"], r["request_id"])
		}
	}
}

// The hold is taken, and visible in the account, before the vendor is called.
func TestToolHoldIsTakenBeforeDispatchAndTTLOutlivesTheVendorTimeout(t *testing.T) {
	ledger := &toolLedger{Ledger: testLedger(t)}
	var heldAtDispatch int64 = -1
	adapter := AdapterFunc(func(context.Context, VendorCall) (VendorResponse, error) {
		heldAtDispatch = account(t, ledger, testOrg).HeldMicros
		return VendorResponse{Body: json.RawMessage(`{}`)}, nil
	})
	tc := toolCore(t, ledger, toolCard(), adapter, func(s *coreSetup) {
		s.holdTTL = time.Second
		s.timeouts = func(string) time.Duration { return 45 * time.Second }
	})
	if _, _, err := tc.call(t, "req-hold", "echo", Request{Org: orgConfig("echo", []string{"echo-a"}, true), Units: 2}); err != nil {
		t.Fatal(err)
	}
	if heldAtDispatch != 20_000 {
		t.Fatalf("held %d micros when the vendor was called, want the 20000-micro worst case", heldAtDispatch)
	}
	if len(ledger.ttls) != 1 || ledger.ttls[0] <= 45*time.Second {
		t.Fatalf("hold ttls = %v, want one above the 45s vendor timeout", ledger.ttls)
	}
}

// Evidence the vendor reported settles as reported; without it the admitted
// estimate settles and says so.
func TestToolSettlesReportedEvidenceElseTheEstimate(t *testing.T) {
	cost := 0.025
	for name, tt := range map[string]struct {
		card      *Card
		adapter   Adapter
		billed    string
		source    string
		estimated string
	}{
		"reported units": {toolCard(), answers([]Unit{{SKU: "echo.results", Count: 2}}, nil), "20000", "price_card", "0"},
		"reported cost": {toolCard(func(c *Card) { c.SKUs[0].CostFromResultMeta = true }), answers(nil, &cost), "25000",
			"provider_reported", "0"},
		"no evidence": {toolCard(), answers(nil, nil), "40000", "price_card", "1"},
	} {
		t.Run(name, func(t *testing.T) {
			ledger := testLedger(t)
			tc := toolCore(t, ledger, tt.card, tt.adapter)
			if _, _, err := tc.call(t, "req-ev", "echo", Request{Org: orgConfig("echo", []string{"echo-a"}, true), Units: 4}); err != nil {
				t.Fatal(err)
			}
			rec := spendOf(t, ledger)
			if rec["kind"] != "spend" || rec["billed_micros"] != tt.billed || rec["cost_source"] != tt.source || rec["usage_estimated"] != tt.estimated {
				t.Fatalf("record = %v, want billed %s, %s, estimated %s", rec, tt.billed, tt.source, tt.estimated)
			}
		})
	}
}

// A vendor cost above the hold settles AT the hold; the difference is the
// platform's loss, written on the record and never charged.
func TestToolSettleNeverExceedsTheHold(t *testing.T) {
	cost := 0.50 // the hold for one result is $0.01
	ledger := testLedger(t)
	tc := toolCore(t, ledger, toolCard(func(c *Card) { c.SKUs[0].CostFromResultMeta = true }), answers(nil, &cost))
	if _, _, err := tc.call(t, "req-over", "echo", Request{Org: orgConfig("echo", []string{"echo-a"}, true), Units: 1}); err != nil {
		t.Fatal(err)
	}
	rec := spendOf(t, ledger)
	if rec["hold_micros"] != "10000" || rec["billed_micros"] != "10000" || rec["platform_loss_micros"] != "490000" ||
		rec["usage_estimated"] != "0" {
		t.Fatalf("record = %v, want 10000 billed on a 10000 hold with a 490000 platform loss", rec)
	}
	if acct := account(t, ledger, testOrg); acct.SpentMicros != 10_000 || acct.HeldMicros != 0 {
		t.Fatalf("account = %+v, want exactly the hold spent", acct)
	}
}

// A dispatched call is never voided: with no usage evidence it settles at the
// estimate. Only a call that provably never reached the vendor is voided.
func TestToolDispatchedCallIsNeverVoided(t *testing.T) {
	t.Run("transport failure with no answer settles the estimate", func(t *testing.T) {
		ledger := testLedger(t)
		dead := AdapterFunc(func(context.Context, VendorCall) (VendorResponse, error) {
			return VendorResponse{}, &VendorError{Message: "connection reset"}
		})
		tc := toolCore(t, ledger, toolCard(func(c *Card) { c.SKUs[0].FreeOnFailure = false }), dead)
		if _, _, err := tc.call(t, "req-reset", "echo", Request{Org: orgConfig("echo", []string{"echo-a"}, true), Units: 2}); err == nil {
			t.Fatal("a failed call succeeded")
		}
		rec := spendOf(t, ledger)
		if rec["kind"] != "spend" || rec["usage_estimated"] != "1" || rec["billed_micros"] != "20000" {
			t.Fatalf("record = %v, want a 20000-micro estimated spend", rec)
		}
	})
	t.Run("a panicking adapter settles the estimate", func(t *testing.T) {
		ledger := testLedger(t)
		boom := AdapterFunc(func(context.Context, VendorCall) (VendorResponse, error) { panic("adapter bug") })
		tc := toolCore(t, ledger, toolCard(), boom)
		rc := newRC(t, "req-boom")
		func() {
			defer func() { _ = recover() }()
			tc.Do(context.Background(), rc, "echo", Request{Org: orgConfig("echo", []string{"echo-a"}, true), Body: json.RawMessage(`{}`)})
		}()
		rc.RunFinalizers()
		rec := spendOf(t, ledger)
		if rec["kind"] != "spend" || rec["usage_estimated"] != "1" {
			t.Fatalf("record = %v, want an estimated spend, not a void", rec)
		}
	})
	t.Run("a cancel before dispatch voids", func(t *testing.T) {
		ledger := &toolLedger{Ledger: testLedger(t)}
		ctx, cancel := context.WithCancel(context.Background())
		ledger.afterHold = cancel
		var dispatched bool
		tc := toolCore(t, ledger, toolCard(), AdapterFunc(func(context.Context, VendorCall) (VendorResponse, error) {
			dispatched = true
			return VendorResponse{Body: json.RawMessage(`{}`)}, nil
		}))
		rc := newRC(t, "req-cancel")
		if _, err := tc.Do(ctx, rc, "echo", Request{Org: orgConfig("echo", []string{"echo-a"}, true), Body: json.RawMessage(`{}`)}); err == nil {
			t.Fatal("a cancelled call succeeded")
		}
		if dispatched {
			t.Fatal("the vendor was called after the call was cancelled")
		}
		rec := spendOf(t, ledger)
		if rec["kind"] != "void" {
			t.Fatalf("record = %v, want a void", rec)
		}
		if acct := account(t, ledger, testOrg); acct.HeldMicros != 0 || acct.SpentMicros != 0 {
			t.Fatalf("account = %+v, want the hold released", acct)
		}
	})
}

// BYOK holds and settles nothing.
func TestToolBYOKMakesNoHoldAndNoRecord(t *testing.T) {
	ledger := &toolLedger{Ledger: testLedger(t)}
	tc := toolCore(t, ledger, toolCard(), nil)
	org := withBYOK(orgConfig("echo", []string{"echo-a"}, false), "echo-a")
	if _, _, err := tc.call(t, "req-byok", "echo", Request{Org: org, Units: 3}); err != nil {
		t.Fatal(err)
	}
	if len(ledger.ttls) != 0 || len(records(t, ledger)) != 0 {
		t.Fatalf("holds %v, outbox %v: a BYOK call must hold and settle nothing", ledger.ttls, records(t, ledger))
	}
}

// Units over the SKU's bound, or unbounded, are refused with a 400 before any
// hold or vendor call.
func TestToolUnboundedOrOversizeUnitsAreRefusedBeforeAnyHold(t *testing.T) {
	for name, units := range map[string]float64{"over the card's max": 11, "huge": 1e12, "infinite": math.Inf(1), "not a number": math.NaN()} {
		t.Run(name, func(t *testing.T) {
			ledger := &toolLedger{Ledger: testLedger(t)}
			tc := toolCore(t, ledger, toolCard(), nil)
			_, _, err := tc.call(t, "req-units", "echo", Request{Org: orgConfig("echo", []string{"echo-a"}, true), Units: units})
			wantAPIError(t, err, http.StatusBadRequest, "units_out_of_bounds")
			if len(ledger.ttls) != 0 || tc.vendors.count("echo-a") != 0 || len(records(t, ledger)) != 0 {
				t.Fatal("a refused call took a hold, called the vendor or wrote a record")
			}
		})
	}
	t.Run("a SKU with no declared bound still has the unit's default", func(t *testing.T) {
		ledger := testLedger(t)
		tc := toolCore(t, ledger, toolCard(func(c *Card) { c.SKUs[0].MaxUnitsPerCall = 0 }), nil)
		_, _, err := tc.call(t, "req-default", "echo", Request{Org: orgConfig("echo", []string{"echo-a"}, true), Units: 1e9})
		wantAPIError(t, err, http.StatusBadRequest, "units_out_of_bounds")
	})
}

// With managed.tool_settlement_emit false a managed call is refused, never
// served unbilled; BYOK is unaffected.
func TestToolSettlementEmitOffRefusesManagedCalls(t *testing.T) {
	ledger := &toolLedger{Ledger: testLedger(t)}
	tc := toolCore(t, ledger, toolCard(), nil, func(s *coreSetup) { s.emitOff = true })
	_, _, err := tc.call(t, "req-off", "echo", Request{Org: orgConfig("echo", []string{"echo-a"}, true)})
	apiErr := wantAPIError(t, err, http.StatusServiceUnavailable, "managed_capability_unavailable")
	if reasonOf(apiErr) != "settlement_emit_disabled" {
		t.Fatalf("reason = %q", reasonOf(apiErr))
	}
	if len(ledger.ttls) != 0 || tc.vendors.count("echo-a") != 0 {
		t.Fatal("a refused call took a hold or called the vendor")
	}
	if _, _, err := tc.call(t, "req-off-byok", "echo", Request{Org: withBYOK(orgConfig("echo", []string{"echo-a"}, false), "echo-a")}); err != nil {
		t.Fatalf("BYOK call refused: %v", err)
	}
}

// The tool markup is 0 unless configured: billed equals the card's list price.
func TestToolMarkupZeroBillsTheListPrice(t *testing.T) {
	ledger := testLedger(t)
	tc := toolCore(t, ledger, toolCard(), nil) // coreSetup.markupBps is its zero value
	if _, _, err := tc.call(t, "req-list", "echo", Request{Org: orgConfig("echo", []string{"echo-a"}, true), Units: 2}); err != nil {
		t.Fatal(err)
	}
	rec := spendOf(t, ledger)
	if rec["billed_micros"] != "20000" || rec["upstream_micros"] != "20000" || rec["markup_micros"] != "0" || rec["markup_bps"] != "0" {
		t.Fatalf("record = %v, want the list price with no markup", rec)
	}
}

// The request log's metadata names the capability, vendor, sku, units, cost,
// cost source, credential type and the hold and settlement ids, and no key or
// payload.
func TestToolRequestLogFields(t *testing.T) {
	ledger := testLedger(t)
	tc := toolCore(t, ledger, toolCard(), nil)
	rc, _, err := tc.call(t, "req-log", "echo", Request{Org: orgConfig("echo", []string{"echo-a"}, true), Units: 2})
	if err != nil {
		t.Fatal(err)
	}
	Publish(rc)
	rec := spendOf(t, ledger)
	want := map[string]string{"tool_capability": "echo", "tool_vendor": "echo-a", "tool_sku": "echo.results", "tool_units": "2",
		"tool_cost_usd": "0.020000", "tool_cost_source": "price_card", "tool_credential_type": "managed",
		"tool_hold_id": "req-log.1", "tool_settlement_id": rec["idempotency_key"]}
	for k, v := range want {
		if rc.Metadata[k] != v {
			t.Errorf("metadata %s = %q, want %q", k, rc.Metadata[k], v)
		}
	}
	for k, v := range rc.Metadata {
		if v == "fagi-test-echo-a" || v == `{"q":"req-log"}` {
			t.Errorf("metadata %s carries a key or payload", k)
		}
	}
}

// Settling the same tool call again writes nothing: the record is the one
// first written, byte for byte.
func TestToolResettleWritesOneIdenticalRecord(t *testing.T) {
	ledger := testLedger(t)
	tc := toolCore(t, ledger, toolCard(), nil)
	_, _, err := tc.call(t, "req-twice", "echo", Request{Org: orgConfig("echo", []string{"echo-a"}, true), Units: 1})
	if err != nil {
		t.Fatal(err)
	}
	first := spendOf(t, ledger)
	later := billing.Settlement{RequestID: "req-twice.1", OrgID: testOrg, BilledMicros: 999, TsMs: 1, Product: "tool"}
	res, err := ledger.Settle(context.Background(), testOrg, "req-twice.1", later)
	if err != nil || res.Applied {
		t.Fatalf("a second settle applied (%v, %v)", res, err)
	}
	again := spendOf(t, ledger)
	for k, v := range first {
		if again[k] != v {
			t.Fatalf("record field %s changed from %q to %q", k, v, again[k])
		}
	}
}
