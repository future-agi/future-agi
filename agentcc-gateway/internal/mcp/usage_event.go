package mcp

import "time"

// EventKindMCPCall is the event kind emitted on every dispatched MCP tools/call
// for downstream V2 execution-fee and upstream-pass-through billing (byo and managed).
const EventKindMCPCall = "mcp_call"

// MCPCallUsageEvent carries the per-call execution meter payload consumed by
// billing/v2_usage_ingest (connector_class byo|managed, calls=1, upstream_usd).
type MCPCallUsageEvent struct {
	V                  int     `json:"v"`
	EventID            string  `json:"event_id"`
	ToolCallID         string  `json:"tool_call_id"`
	OrgID              string  `json:"org_id"`
	RequestID          string  `json:"request_id,omitempty"`
	Dimension          string  `json:"dimension"`
	ConnectorClass     string  `json:"connector_class"`
	Calls              int64   `json:"calls"`
	UpstreamUSD        float64 `json:"upstream_usd"`
	UpstreamCostMicros int64   `json:"upstream_cost_micros"`
	BilledCostMicros   int64   `json:"billed_cost_micros"`
	MarkupBps          int     `json:"markup_bps"`
	ServerID           string  `json:"server_id,omitempty"`
	Tool               string  `json:"tool,omitempty"`
	Outcome            string  `json:"outcome"`
	TsMs               int64   `json:"ts_ms"`
}

func buildMCPCallUsageEvent(cc *CallContext, rec ToolCallRecord, now time.Time) MCPCallUsageEvent {
	managed := isManagedBillingCall(cc) || rec.BillingMode == BillingManaged || rec.CredentialType == BillingManaged
	connectorClass := "byo"
	dimension := "mcp_byo_calls"
	var upstreamMicros, billedMicros int64
	var markupBps int
	if managed {
		connectorClass = "managed"
		dimension = "mcp_managed_calls"
		upstreamMicros = rec.UpstreamCostMicros
		billedMicros = rec.BilledCostMicros
		markupBps = rec.MarkupBps
	}
	eventID := rec.ToolCallID
	if eventID != "" {
		eventID = "mcp_call:" + eventID
	}
	return MCPCallUsageEvent{
		V:                  1,
		EventID:            eventID,
		ToolCallID:         rec.ToolCallID,
		OrgID:              rec.OrgID,
		RequestID:          rec.RequestID,
		Dimension:          dimension,
		ConnectorClass:     connectorClass,
		Calls:              1,
		UpstreamUSD:        float64(upstreamMicros) / float64(priceMicrosPerUSD),
		UpstreamCostMicros: upstreamMicros,
		BilledCostMicros:   billedMicros,
		MarkupBps:          markupBps,
		ServerID:           rec.ServerID,
		Tool:               rec.UpstreamTool,
		Outcome:            rec.Outcome,
		TsMs:               now.UnixMilli(),
	}
}
