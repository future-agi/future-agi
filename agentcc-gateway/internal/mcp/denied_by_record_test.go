package mcp

import (
	"encoding/json"
	"errors"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/contracts/schematest"
	otel "github.com/futureagi/agentcc-gateway/internal/otel"
)

const denialArgumentMarker = "synthetic argument text"

func requireRefusalRecord(t *testing.T, sink *recordSink, mode, layer, code string) {
	t.Helper()
	event := wireRecord(t, sink.only(t))
	if event["outcome"] != "denied" || event["error_code"] != code {
		t.Fatalf("tool_call outcome=%v error_code=%v, want denied/%s", event["outcome"], event["error_code"], code)
	}
	if event["content_mode"] != mode {
		t.Fatalf("tool_call content_mode=%v, want %s", event["content_mode"], mode)
	}
	if _, ok := event["result"]; ok {
		t.Errorf("%s tool_call contains result", mode)
	}
	if event["dispatched"] == true { // refused after the tool ran: content mode rules
		if _, ok := event["arguments"]; ok && mode != "full" {
			t.Errorf("%s tool_call contains arguments", mode)
		}
	} else {
		// Refused before the tool was called: only the withheld marker, with
		// no digest (none is configured here), never the arguments.
		args, _ := event["arguments"].(map[string]any)
		if len(args) != 1 || args["withheld"] != "refused" {
			t.Errorf("%s tool_call arguments=%v, want the withheld marker alone (commit 19fbe7fe's sha256 is gone)", mode, event["arguments"])
		}
		if raw, _ := json.Marshal(event["arguments"]); strings.Contains(string(raw), denialArgumentMarker) {
			t.Errorf("%s tool_call keeps argument text", mode)
		}
	}
	// Equality with the layer alone also rules out copying argument text or a
	// free-form refusal reason into the telemetry field.
	if event["denied_by"] != layer {
		t.Errorf("tool_call denied_by=%v, want %q", event["denied_by"], layer)
	}
}

func requireInBandRefusalCode(t *testing.T, resp *Message, code string) {
	t.Helper()
	obj := denial(t, resp)
	if obj == nil || obj.Code != code {
		t.Fatalf("tools/call error=%+v, want in-band %q", obj, code)
	}
	// Validating the raw object ensures telemetry-only fields don't change
	// the client-facing contract (decoding into ErrorObject drops new keys).
	requireDenialSchema(t, resp)
}

func TestToolCallRecordRunGuardLayer(t *testing.T) {
	for _, tc := range []struct {
		code, envelope string
		states         *rgStates
		prefill        bool
	}{
		{code: "agent_run_stopped", states: &rgStates{stopped: map[string]string{"org-a/run_R1": denialArgumentMarker}}},
		{code: "agent_envelope_exceeded", states: &rgStates{}, envelope: `{"defaults":{"max_calls":1}}`, prefill: true},
		{code: "agent_run_paused", states: &rgStates{}, envelope: `{"defaults":{"max_calls":1},"on_breach":"pause"}`, prefill: true},
		{code: "policy_unavailable", states: &rgStates{err: errors.New("run state unavailable")}},
	} {
		for _, mode := range []string{"full", "none", "metadata"} {
			t.Run(tc.code+"/"+mode, func(t *testing.T) {
				h := newMeterHarness(t)
				org := rgOrg(t, tc.envelope, "")
				org.Privacy = orgWithContentMode(mode).Privacy
				attach := attribute(mode)
				h.onHook(func(hook string, cc *CallContext) {
					attach(hook, cc)
					if hook == hookResolveTenant {
						cc.OrgConfig = org
					}
				})
				deps := h.s.Deps()
				deps.RunGuard = rgGuard(tc.states, newRGCounter())
				h.s.SetDeps(*deps)
				if tc.prefill {
					h.call(t, "up_ok", nil)
					if rec := h.sink.only(t); rec.Outcome != OutcomeSuccess {
						t.Fatalf("first call outcome=%q, want success", rec.Outcome)
					}
					h.sink.reset()
				}
				resp := h.call(t, "up_ok", map[string]any{"q": denialArgumentMarker})
				requireInBandRefusalCode(t, resp, tc.code)
				requireRefusalRecord(t, h.sink, mode, "run_guard", tc.code)
			})
		}
	}
}

func TestToolCallRecordPolicyAndRegistryLayers(t *testing.T) {
	for _, mode := range []string{"full", "none", "metadata"} {
		t.Run("tool_denied/"+mode, func(t *testing.T) {
			h := newMeterHarness(t)
			h.onHook(attribute(mode))
			deps := h.s.Deps()
			deps.ToolPolicy = &fakePolicy{decide: func(*CallContext) PolicyDecision {
				return PolicyDecision{Effect: PolicyDeny, RuleID: "fixture-rule"}
			}}
			h.s.SetDeps(*deps)
			resp := h.call(t, "up_ok", map[string]any{"q": denialArgumentMarker})
			requireInBandRefusalCode(t, resp, "tool_denied")
			requireRefusalRecord(t, h.sink, mode, "policy", "tool_denied")
		})
		t.Run("unknown_tool/"+mode, func(t *testing.T) {
			h := newMeterHarness(t)
			h.onHook(attribute(mode))
			resp := h.call(t, "up_does_not_exist", map[string]any{"q": denialArgumentMarker})
			if resp.Error == nil {
				t.Fatal("unknown tool did not return a JSON-RPC error")
			}
			requireRefusalRecord(t, h.sink, mode, "registry", "unknown_tool")
		})
		t.Run("tool_quarantined/"+mode, func(t *testing.T) {
			f := newVSFixture(t, `{"mcp":{"virtual_servers":{"eng":{"id":"`+vsEng+`","members":["zz","aa"],"naming":"flat","access":{"default_for_org":true}}}}}`)
			f.cfg.Privacy = orgWithContentMode(mode).Privacy
			sink := &recordSink{}
			f.SetDeps(Deps{Events: sink.add})
			registerTools(f.Server, "zz", "Deploy")
			if got := strings.Join(f.toolNames(t, "", nil), ","); got != "Deploy" {
				t.Fatalf("first list=%q, want Deploy", got)
			}
			registerTools(f.Server, "aa", "deploy") // Case-folded collision with the incumbent.
			resp := decodeResponse(t, f.post(t, "", MethodToolsCall, ToolCallParams{
				Name: "deploy", Arguments: map[string]any{"q": denialArgumentMarker},
			}, nil))
			requireQuarantined(t, resp)
			requireRefusalRecord(t, sink, mode, "registry", "tool_quarantined")
		})
	}

	t.Run("policy_unavailable", func(t *testing.T) {
		h := newMeterHarness(t)
		h.onHook(attribute(""))
		// No snapshot or pool can be loaded, so the real resolveTenant hook
		// fails closed. Without a snapshot, content mode must be none.
		h.s.SetTenancy(&w3bTenancy{})
		t.Cleanup(func() { h.s.SetTenancy(nil) })
		resp := h.call(t, "up_ok", map[string]any{"q": denialArgumentMarker})
		requireInBandRefusalCode(t, resp, "policy_unavailable")
		requireRefusalRecord(t, h.sink, "none", "policy", "policy_unavailable")
	})
}

func TestToolCallRecordLimitLayers(t *testing.T) {
	for _, tc := range []struct{ layer, code, limits string }{
		{"budget", "tool_budget_exhausted", `{"max_tool_calls_per_run":1}`},
		{"rate_limit", "tool_rate_limited", `{"rpm_per_key":1}`},
	} {
		for _, mode := range []string{"full", "none", "metadata"} {
			t.Run(tc.layer+"/"+mode, func(t *testing.T) {
				h := newMeterHarness(t)
				limits, orgID := w5bLimits(t)
				h.s.virtualServersEnabled = true
				h.s.Registry().SetOrgSource(func(string) MemberSource { return h.s.Registry() })
				org := orgConfig(t, `{"mcp":{"virtual_servers":{"eng":{"id":"`+vsEng+`","members":["up"],"access":{"default_for_org":true},"budgets":`+tc.limits+`}}}}`)
				org.Privacy = orgWithContentMode(mode).Privacy
				attach := attribute(mode)
				h.onHook(func(hook string, cc *CallContext) {
					attach(hook, cc)
					switch hook {
					case hookResolvePrincipal:
						cc.Principal.OrgID = orgID
					case hookResolveTenant:
						cc.OrgConfig = org
					}
				})
				deps := h.s.Deps()
				deps.ToolBudget, deps.RateLimiter = limits, limits
				h.s.SetDeps(*deps)
				h.call(t, "up__ok", nil)
				if rec := h.sink.only(t); rec.Outcome != OutcomeSuccess {
					t.Fatalf("first call outcome=%q error_code=%q, want success", rec.Outcome, rec.ErrorCode)
				}
				h.sink.reset()
				resp := h.call(t, "up__ok", map[string]any{"q": denialArgumentMarker})
				requireInBandRefusalCode(t, resp, tc.code)
				requireRefusalRecord(t, h.sink, mode, tc.layer, tc.code)
			})
		}
	}
}

func TestToolCallRecordWithoutRefusingLayer(t *testing.T) {
	for _, tc := range []struct{ name, tool, outcome, code string }{
		{"success", "up_ok", "success", ""},
		{"upstream_error", "up_broken", "error", "upstream_error"},
		{"auth_required", "up_ok", "denied", "auth_required"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			h := newMeterHarness(t)
			h.onHook(attribute("metadata"))
			if tc.code == "auth_required" {
				deps := h.s.Deps()
				deps.CredentialResolver = userTokens{}
				h.s.SetDeps(*deps)
			}
			h.call(t, tc.tool, map[string]any{"q": denialArgumentMarker})
			rec := h.sink.only(t)
			if rec.Outcome != tc.outcome || rec.ErrorCode != tc.code {
				t.Fatalf("tool_call outcome=%q error_code=%q, want %s/%s", rec.Outcome, rec.ErrorCode, tc.outcome, tc.code)
			}
			if _, ok := wireRecord(t, rec)["denied_by"]; ok {
				t.Fatal("tool_call has denied_by without an in-scope refusing layer")
			}
		})
	}
}

func TestToolCallSpanRunGuardLayer(t *testing.T) {
	exporter := &traceCapture{}
	h := tracedHarness(t, exporter)
	deps := h.s.Deps()
	deps.RunGuard = rgGuard(&rgStates{stopped: map[string]string{"org-a/run_R1": "operator"}}, newRGCounter())
	h.s.SetDeps(*deps)
	resp := h.call(t, "up_ok", map[string]any{"q": denialArgumentMarker})
	requireInBandRefusalCode(t, resp, "agent_run_stopped")
	if len(exporter.spans) != 1 || exporter.spans[0].Kind != otel.KindServer {
		t.Fatalf("exported %d spans, want one server span", len(exporter.spans))
	}
	attrs := exporter.spans[0].Attributes
	if attrs["mcp.outcome"] != "denied" || attrs["mcp.error.code"] != "agent_run_stopped" {
		t.Fatalf("span outcome=%v error.code=%v, want denied/agent_run_stopped", attrs["mcp.outcome"], attrs["mcp.error.code"])
	}
	if attrs["mcp.denied_by"] != "run_guard" {
		t.Errorf("span mcp.denied_by=%v, want run_guard", attrs["mcp.denied_by"])
	}
}

func TestToolCallContractRefusingLayer(t *testing.T) {
	const schema = "mcp-tool-call-v1.schema.json"
	for _, layer := range []string{"policy", "registry", "run_guard", "budget", "rate_limit", "unknown"} {
		t.Run(layer, func(t *testing.T) {
			event := schematest.ReadExample(t, "mcp-tool-call-v1.json")
			event["outcome"], event["is_error"], event["dispatched"] = "denied", true, false
			event["error_code"], event["denied_by"] = "tool_denied", layer
			errs := schematest.Validate(t, schema, event)
			if layer == "unknown" {
				if len(errs) == 0 {
					t.Fatal("schema accepted an unknown denied_by value")
				}
			} else if len(errs) != 0 {
				t.Errorf("schema rejected denied_by=%q: %v", layer, errs)
			}
		})
	}
}
