package server

import "testing"

// The request log's tool_* keys are written by the gateway when a tool call
// settles (capability.logTool.write). The write builds its map at run time,
// so the source audit cannot see it; a tenant must still be unable to set
// any of them.
func TestToolLogMetadataKeysAreReserved(t *testing.T) {
	for _, k := range []string{
		"tool_capability", "tool_vendor", "tool_sku", "tool_units", "tool_cost_usd",
		"tool_cost_source", "tool_credential_type", "tool_hold_id", "tool_settlement_id",
	} {
		if !isBlockedMetadataKey(k) {
			t.Errorf("a tenant can set the gateway's request-log key %q", k)
		}
	}
}
