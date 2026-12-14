package mcp

import "testing"

func TestDefaultManagedToolPriceTableZeroMarkupAndVerifiedMetadata(t *testing.T) {
	table := DefaultManagedToolPriceTable()
	cards := table.All()
	if len(cards) != 26 {
		t.Fatalf("expected 26 managed tool price cards, got %d", len(cards))
	}
	for _, c := range cards {
		if c.MarkupBps != 0 {
			t.Fatalf("tool %s has markup_bps=%d, want 0", c.AppID, c.MarkupBps)
		}
		if err := c.ValidateMetadata(); err != nil {
			t.Fatalf("metadata invalid for %s: %v", c.AppID, err)
		}
	}

	// Public free APIs must be $0 upstream (OME-1596 AC2).
	for _, freeApp := range []string{"sec-edgar", "arxiv-papers-mcp", "noaa-weather-mcp"} {
		card, ok := table.Lookup(freeApp)
		if !ok {
			t.Fatalf("missing card %s", freeApp)
		}
		if card.UpstreamUSDPerUnit != 0 || card.BilledMicrosPerUnit != 0 {
			t.Fatalf("expected %s to be free ($0), got usd=%v micros=%d", freeApp, card.UpstreamUSDPerUnit, card.BilledMicrosPerUnit)
		}
	}

	// Exa: $0.005 = 5,000 micros at 0% markup.
	exa, ok := table.Lookup("exa")
	if !ok {
		t.Fatalf("missing exa card")
	}
	up, billed, markup := exa.ComputeCosts(1)
	if up != 4000 || billed != 4000 || markup != 0 {
		t.Fatalf("exa ComputeCosts(1) = (%d,%d,%d), want (4000,4000,0)", up, billed, markup)
	}
}

func TestRateMCPCallExecutionSeparatesBYOAndManagedFees(t *testing.T) {
	table := DefaultManagedToolPriceTable()

	// BYO call emits 1 mcp_byo_calls unit; 240 micros after allowance.
	byoFree := RateMCPCallExecution(table, "custom-byo", false, 0, false)
	if byoFree.Dimension != DimensionMCPBYOCalls || byoFree.Units != 1 || byoFree.ExecutionFeeMicros != 0 {
		t.Fatalf("unexpected BYO within-allowance record: %+v", byoFree)
	}
	byoPaid := RateMCPCallExecution(table, "custom-byo", false, 0, true)
	if byoPaid.Dimension != DimensionMCPBYOCalls || byoPaid.Units != 1 || byoPaid.ExecutionFeeMicros != 240 || byoPaid.TotalBilledMicros != 240 {
		t.Fatalf("unexpected BYO post-allowance record: %+v", byoPaid)
	}

	// Managed OAuth paid-tool call emits 1 mcp_managed_calls unit (1,500 micros after allowance) + 5,000 micros vendor cost.
	managedPaid := RateMCPCallExecution(table, "exa", true, 1, true)
	if managedPaid.Dimension != DimensionMCPManagedCalls || managedPaid.Units != 1 || managedPaid.ExecutionFeeMicros != 1500 || managedPaid.UpstreamCostMicros != 4000 || managedPaid.TotalBilledMicros != 5500 {
		t.Fatalf("unexpected managed post-allowance record: %+v", managedPaid)
	}
}
