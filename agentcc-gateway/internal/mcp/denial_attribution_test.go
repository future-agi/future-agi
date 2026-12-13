package mcp

import (
	"encoding/json"
	"fmt"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// CheckPre returns only text. Reproduce ToolGuard's refusal without depending
// on its wall-clock minute buckets.
type legacyRateRefusal struct{ m11Guard }

func (legacyRateRefusal) CheckPre(tool, _ string, _ map[string]interface{}) string {
	return fmt.Sprintf("rate limit exceeded for tool %q", tool)
}

func TestToolCallRecordLegacyRateLimitLayer(t *testing.T) {
	h := newMeterHarness(t)
	h.onHook(attribute("none"))
	h.s.SetGuard(legacyRateRefusal{})
	w := h.post(t, t.Context(), "up_ok", nil)
	resp := decodeResponse(t, w)
	if w.Code != http.StatusOK || resp.Error == nil || resp.Error.Code != ErrCodeInvalidRequest ||
		resp.Error.Message != `guardrail: rate limit exceeded for tool "up_ok"` || resp.Error.Data != nil || resp.Result != nil {
		t.Fatalf("legacy guard returned HTTP %d, error %+v, result %s", w.Code, resp.Error, resp.Result)
	}
	requireRefusalRecord(t, h.sink, "none", "rate_limit", "tool_rate_limited")
	assertGolden(t, h.sink.only(t))
}

func TestAdminTryToolKeepsLegacyRateLimitResponse(t *testing.T) {
	f := newTryToolFixture(t, newOrgConfig)
	f.ten.cfgs["org-a"].Privacy = orgWithContentMode("none").Privacy
	f.SetGuard(legacyRateRefusal{})
	sink := &recordSink{}
	f.SetDeps(Deps{Events: sink.add})
	result := f.adminRun(t, nil)
	if result.Code != "tool_call_blocked" || result.GuardrailPre != "blocked" ||
		result.Error != `guardrail: rate limit exceeded for tool "github__echo" [tool_call_blocked]` {
		t.Errorf("unexpected admin refusal: %+v", result)
	}
	requireRefusalRecord(t, sink, "none", "rate_limit", "tool_rate_limited")
}

func TestToolCallRecordAndSpanFinalOutputPolicyLayer(t *testing.T) {
	exporter := &traceCapture{}
	h := tracedHarness(t, exporter)
	h.s.SetGuard(m11Guard{})
	attach := attribute("none")
	h.onHook(func(hook string, cc *CallContext) {
		attach(hook, cc)
		if hook == hookScanResult {
			// This does not change the typed text parts checked by ScanResult.
			cc.Result = json.RawMessage(`{"content":[{"type":"text","text":"done"}],"structuredContent":{"note":"EVIL"}}`)
		}
	})
	resp := h.call(t, "up_ok", nil)
	if resp.Error == nil || resp.Error.Code != ErrCodeInvalidRequest || resp.Error.Message != "guardrail: blocked by the test guard" {
		t.Fatalf("expected the final output scan to refuse the result, got %+v", resp.Error)
	}
	server, _ := spanPair(t, exporter)
	if attrs := server.Attributes; attrs["mcp.outcome"] != "denied" || attrs["mcp.error.code"] != "tool_result_blocked" || attrs["mcp.denied_by"] != "policy" {
		t.Errorf("span outcome=%v code=%v denied_by=%v, want denied/tool_result_blocked/policy", attrs["mcp.outcome"], attrs["mcp.error.code"], attrs["mcp.denied_by"])
	}
	requireRefusalRecord(t, h.sink, "none", "policy", "tool_result_blocked")
}

type refusingAdmissionPool struct {
	*w3bPool
	refusal *Denial
}

func (p refusingAdmissionPool) ClientAdmission(string) *Denial { return p.refusal }

func TestToolCallRecordFlatConnectorAdmissionPolicyLayer(t *testing.T) {
	cfg := orgConfig(t, `{"mcp":{"virtual_servers":{"eng":{"id":"`+vsEng+`","members":["service"],"naming":"flat","access":{"default_for_org":true}}}}}`)
	cfg.Privacy = orgWithContentMode("none").Privacy
	pool := refusingAdmissionPool{
		w3bPool: &w3bPool{org: "org-a", servers: map[string]PoolServer{
			"service": {ID: "service", Source: "org", Healthy: true, Tools: []Tool{{Name: "echo"}}},
		}},
		refusal: policyUnavailable(),
	}
	ten := &w3bTenancy{
		cfgs:  map[string]*tenant.OrgConfig{"org-a": cfg},
		pools: map[string]TenantPool{"org-a": pool, "": &w3bPool{}},
	}
	f := newW3BOrgFixture(t, ten, newFakeUpstream(t, "/mcp", nil))
	f.principal = Principal{Kind: PrincipalKey, OrgID: "org-a", KeyID: "k1"}
	sink := &recordSink{}
	f.SetDeps(Deps{Events: sink.add})
	resp := f.call(t, "echo")
	requireInBandRefusalCode(t, resp, "policy_unavailable")
	if pool.refusal.Layer != "" {
		t.Fatal("the call changed the pool's denial")
	}
	requireRefusalRecord(t, sink, "none", "policy", "policy_unavailable")
}

func TestToolCallRecordDescribeMissingToolRegistryLayer(t *testing.T) {
	f := newVSFixture(t, searchVS(`["service"]`, `"access":{"default_for_org":true}`))
	f.cfg.Privacy = orgWithContentMode("none").Privacy
	registerTools(f.Server, "service", "echo")
	sink := &recordSink{}
	f.SetDeps(Deps{Events: sink.add})
	w := f.direct(t, "", "describe_tool", map[string]any{"name": "service__missing"}, nil)
	requireUnknownTool(t, decodeResponse(t, w), "service__missing")
	requireRefusalRecord(t, sink, "none", "registry", "unknown_tool")
}
