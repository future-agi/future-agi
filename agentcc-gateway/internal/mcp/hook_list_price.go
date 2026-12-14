package mcp

import (
	"encoding/json"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/mcp/protocol"
)

// hookPriceMeta is a tools/list step (chain.go).
const hookPriceMeta = "priceMeta"

const gatewayPricingMetaKey = protocol.GatewayMetaPrefix + "pricing"

type toolListPricingMeta struct {
	AppID                 string `json:"app_id"`
	ToolName              string `json:"tool_name,omitempty"`
	Unit                  string `json:"unit"`
	UpstreamMicrosPerUnit int64  `json:"upstream_micros_per_unit"`
	BilledMicrosPerUnit   int64  `json:"billed_micros_per_unit"`
	MarkupBps             int    `json:"markup_bps"`
	FreeOnFailure         bool   `json:"free_on_failure"`
	BillingModel          string `json:"billing_model"`
	CostSource            string `json:"cost_source"`
}

// priceMeta annotates each managed tool in cc.ToolList with its active live
// price card in _meta["pricing"] and _meta["io.futureagi/pricing"]. When no
// ManagedToolPriceTable is installed on Deps, it is a no-op.
// Keep observeHook as its first statement.
func priceMeta(s *Server, cc *CallContext) *Denial {
	observeHook(cc, hookPriceMeta)
	table := s.Deps().ToolPrices
	if table == nil || len(cc.ToolList) == 0 {
		return nil
	}

	// Build exposed-name -> (serverID, upstreamTool) map from the active view
	// or legacy registry so per-tool overrides resolve accurately.
	type toolTarget struct {
		serverID     string
		upstreamTool string
	}
	targets := make(map[string]toolTarget, len(cc.ToolList))
	if v := callViewOf(cc); v != nil {
		for _, e := range v.tools.Entries {
			targets[e.Exposed] = toolTarget{serverID: e.Member.Server, upstreamTool: e.Name}
		}
	} else {
		for _, rt := range s.registry.ListTools() {
			targets[rt.Name] = toolTarget{serverID: rt.Server, upstreamTool: rt.OrigName}
		}
	}

	const sep = "_"

	pool := TenantPoolOf(cc)
	for i := range cc.ToolList {
		t := &cc.ToolList[i]
		target, ok := targets[t.Name]
		if !ok {
			if serverID, toolName, found := strings.Cut(t.Name, sep); found {
				target = toolTarget{serverID: serverID, upstreamTool: toolName}
			} else {
				target = toolTarget{serverID: t.Name}
			}
		}
		// When a tenant pool is active, only advertise managed pricing on servers
		// that are actually managed (not BYO org servers whose ID happens to match).
		if pool != nil && !isManagedUpstreamServer(cc, target.serverID) {
			continue
		}
		card, found := table.Lookup(target.serverID, target.upstreamTool)
		if !found && target.serverID != "" {
			var catalogRef string
			if cc.OrgConfig != nil {
				if cfg, exists := cc.OrgConfig.MCPServer(target.serverID); exists {
					catalogRef = cfg.CatalogRef
				}
			}
			if catalogRef == "" {
				s.clientsMu.RLock()
				if client, exists := s.clients[target.serverID]; exists && client != nil {
					catalogRef = client.cfg.CatalogRef
				}
				s.clientsMu.RUnlock()
			}
			if appID, _, hasApp := strings.Cut(catalogRef, "/"); hasApp && appID != "" {
				card, found = table.Lookup(appID, target.upstreamTool)
			}
		}
		if !found {
			continue
		}
		upstreamMicros, billedMicros, _ := card.ComputeCosts(1)
		payload, err := json.Marshal(toolListPricingMeta{
			AppID:                 card.AppID,
			ToolName:              card.ToolName,
			Unit:                  card.Unit,
			UpstreamMicrosPerUnit: upstreamMicros,
			BilledMicrosPerUnit:   billedMicros,
			MarkupBps:             card.MarkupBps,
			FreeOnFailure:         card.FreeOnFailure,
			BillingModel:          "managed_mcp_credits",
			CostSource:            "price_card",
		})
		if err != nil {
			continue
		}
		if t.GatewayMeta == nil {
			t.GatewayMeta = map[string]json.RawMessage{}
		}
		t.GatewayMeta[gatewayPricingMetaKey] = payload
		t.Meta = mergePricingMeta(t.Meta, payload)
		if len(t.Raw) > 0 {
			t.Raw = mergePricingIntoRaw(t.Raw, payload)
		}
	}
	return nil
}

func mergePricingMeta(existing, pricing json.RawMessage) json.RawMessage {
	meta := map[string]json.RawMessage{}
	if len(existing) > 0 {
		_ = json.Unmarshal(existing, &meta)
	}
	meta["pricing"] = pricing
	out, err := json.Marshal(meta)
	if err != nil {
		return existing
	}
	return out
}

func mergePricingIntoRaw(raw, pricing json.RawMessage) json.RawMessage {
	var obj map[string]json.RawMessage
	if json.Unmarshal(raw, &obj) != nil || obj == nil {
		return raw
	}
	obj["_meta"] = mergePricingMeta(obj["_meta"], pricing)
	out, err := json.Marshal(obj)
	if err != nil {
		return raw
	}
	return out
}
