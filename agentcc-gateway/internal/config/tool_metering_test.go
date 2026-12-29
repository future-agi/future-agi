package config

import "testing"

// Owner default D1: a managed tool call is billed at the card's vendor list
// price, so the tool markup is 0 unless an operator sets one.
func TestToolMarkupDefaultsToZero(t *testing.T) {
	m := DefaultConfig().Managed
	if m.ToolMarkupPercent != 0 || m.ToolMarkupBps() != 0 {
		t.Fatalf("tool_markup_percent = %v (%d bps), want 0 by default, whatever markup_percent says", m.ToolMarkupPercent, m.ToolMarkupBps())
	}
	if m.MarkupPercent != 0 {
		t.Fatalf("markup_percent = %v: default managed markup must be 0", m.MarkupPercent)
	}
	m.MarkupPercent = 5
	m.ToolMarkupPercent = -1
	if m.ToolMarkupBps() != 500 {
		t.Fatalf("-1 no longer inherits markup_percent: %d bps", m.ToolMarkupBps())
	}
}

// managed.tool_settlement_emit is on unless it is set false.
func TestToolSettlementEmitDefaultsOn(t *testing.T) {
	if !DefaultConfig().Managed.ToolSettlementEmitEnabled() {
		t.Fatal("managed.tool_settlement_emit is off by default")
	}
	off := false
	m := ManagedConfig{ToolSettlementEmit: &off}
	if m.ToolSettlementEmitEnabled() {
		t.Fatal("an explicit false is ignored")
	}
	on := true
	if !(ManagedConfig{ToolSettlementEmit: &on}).ToolSettlementEmitEnabled() || !(ManagedConfig{}).ToolSettlementEmitEnabled() {
		t.Fatal("unset or true must emit")
	}
}
