package main

import (
	"context"
	"errors"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
)

type flakySettleLedger struct {
	*billing.MemoryLedger
	failSettle atomic.Bool
}

func (f *flakySettleLedger) Settle(ctx context.Context, org, holdID string, rec billing.Settlement) (billing.SettleResult, error) {
	if f.failSettle.Load() {
		return billing.SettleResult{}, errors.New("redis connection reset")
	}
	return f.MemoryLedger.Settle(ctx, org, holdID, rec)
}

// OME-1614: When Redis fails during MCP settlement, the debit must NOT be
// dropped silently; it is queued durably and committed once the ledger recovers,
// and multi-unit calls charge units * unit_price rather than hardcoded 1.
func TestOME1614_MCPDurableSettlementRetryAndMultiUnitBilling(t *testing.T) {
	flaky := &flakySettleLedger{MemoryLedger: billing.NewMemoryLedger()}
	ledger := creditsplugin.NewOrgLedger(flaky)
	ledger.SetMicros("org-mcp", 1_000_000)

	holder := &mcpOrgCreditsHolder{
		ledger:        ledger,
		holdTTL:       time.Minute,
		retryAfter:    1,
		retryInterval: 20 * time.Millisecond,
	}

	// Simulate a 3-unit managed tool call ($0.01/unit -> 30,000 micros).
	cc := &mcp.CallContext{
		RequestID:  "req-mcp-1614",
		ToolCallID: "call-mcp-1614",
		Principal:  mcp.Principal{OrgID: "org-mcp", KeyID: "key-1"},
		Upstream:   mcp.UpstreamRef{ServerID: "fagi.search", Managed: true},
		Tool:       mcp.ToolRef{UpstreamName: "web_search"},
		Billing: mcp.CallBilling{
			Units:          3,
			UpstreamMicros: 30_000,
			BilledMicros:   30_000,
		},
	}

	hold, denial := holder.Hold(cc, 30_000)
	if denial != nil {
		t.Fatalf("Hold unexpectedly denied: %+v", denial)
	}

	// Simulate Redis outage during Settle: SettleErr must report error and queue debit.
	flaky.failSettle.Store(true)
	sr, ok := hold.(mcp.SettleReporter)
	if !ok {
		t.Fatalf("mcpOrgCreditHold must implement mcp.SettleReporter")
	}
	if err := sr.SettleErr(30_000); err == nil {
		t.Fatalf("expected SettleErr error during Redis outage, got nil")
	}
	if got := holder.PendingCount(); got != 1 {
		t.Fatalf("PendingCount during outage = %d, want 1", got)
	}

	// Ledger recovers: FlushPending commits the exact 30,000 micro debit idempotently.
	flaky.failSettle.Store(false)
	if rem := holder.FlushPending(context.Background()); rem != 0 {
		t.Fatalf("PendingCount after recovery FlushPending = %d, want 0", rem)
	}
	acct, err := ledger.Account(context.Background(), "org-mcp")
	if err != nil {
		t.Fatalf("Account: %v", err)
	}
	if acct.SpentMicros != 30_000 || acct.HeldMicros != 0 {
		t.Fatalf("post-recovery ledger account = spent:%d held:%d, want spent:30000 held:0", acct.SpentMicros, acct.HeldMicros)
	}
}
