package mcp

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp/telemetry"
	otel "github.com/futureagi/agentcc-gateway/internal/otel"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const spanArgumentsKey = "gen_ai.tool.call.arguments"

// refusedSpanCases refuse a call before its tool is called, as an ACL, a
// policy and a guardrail do. setup runs on the traced harness; the call is
// sent with extra headers.
var refusedSpanCases = []struct {
	name  string
	tool  string
	extra []string
	setup func(h *meterHarness)
}{
	{name: "acl", tool: "up_fail", extra: []string{"Authorization: Bearer k-deny"}},
	{name: "policy", tool: "up_ok", setup: func(h *meterHarness) {
		deps := h.s.Deps()
		deps.ToolPolicy = &fakePolicy{decide: func(*CallContext) PolicyDecision {
			return PolicyDecision{Effect: PolicyDeny, RuleID: "fixture-rule"}
		}}
		h.s.SetDeps(*deps)
	}},
	{name: "guardrail", tool: "up_ok", setup: func(h *meterHarness) { h.s.SetGuard(refusedGuard{}) }},
}

// requireNoArgumentText fails if any exported span keeps the refused
// arguments' text in any attribute or field.
func requireNoArgumentText(t *testing.T, spans []*otel.Span) {
	t.Helper()
	raw, _ := json.Marshal(spans)
	if strings.Contains(string(raw), "synthetic refused argument") {
		t.Fatal("refused call span keeps argument text")
	}
}

// TestRefusedCallSpanWithholdsArgumentsInEveryMode: when a span may carry
// arguments at all, a call refused before its tool was called carries the
// same withheld marker its stored record carries (a keyed digest only under
// effective mode full with a key set), and never the arguments.
func TestRefusedCallSpanWithholdsArgumentsInEveryMode(t *testing.T) {
	for _, kc := range digestKeyCases {
		setDigestKey(t, kc.key)
		for _, tc := range refusedSpanCases {
			for _, mode := range []string{"full", "metadata", "none"} {
				t.Run(kc.name+"/"+tc.name+"/"+mode, func(t *testing.T) {
					e := &traceCapture{}
					h := tracedHarness(t, e)
					h.onHook(attribute(mode))
					if tc.setup != nil {
						tc.setup(h)
					}
					h.call(t, tc.tool, refusedArgs, tc.extra...)
					rec := h.sink.only(t)
					if rec.Outcome != "denied" || rec.Dispatched {
						t.Fatalf("outcome=%q dispatched=%v, want a refusal before dispatch", rec.Outcome, rec.Dispatched)
					}
					if len(e.spans) != 1 || e.spans[0].Kind != otel.KindServer {
						t.Fatalf("spans=%d, want the server span only", len(e.spans))
					}
					got, ok := e.spans[0].Attributes[spanArgumentsKey].(string)
					if !ok {
						t.Fatalf("%s refused call span has no arguments marker", mode)
					}
					if want := wantRefusedMarker(mode); got != want {
						t.Fatalf("%s refused call span arguments=%s, want %s (commit 19fbe7fe's unkeyed sha256 marker is gone)", mode, got, want)
					}
					if got != string(rec.Arguments) {
						t.Fatalf("%s span marker %s differs from the stored record's %s", mode, got, rec.Arguments)
					}
					if _, ok := e.spans[0].Attributes["gen_ai.tool.call.result"]; ok {
						t.Fatalf("%s refused call span carries a result", mode)
					}
					requireNoArgumentText(t, e.spans)
					if raw, _ := json.Marshal(e.spans); strings.Contains(string(raw), "sha256") && wantRefusedMarker(mode) == `{"withheld":"refused"}` {
						t.Fatalf("%s refused call span carries a digest", mode)
					}
				})
			}
		}
	}
}

// TestRefusedCallSpanWithoutContentGate: when the node does not include
// bodies or the organization has not consented to span content, a refused
// call's span carries no arguments attribute at all, marker included.
func TestRefusedCallSpanWithoutContentGate(t *testing.T) {
	for _, gate := range []string{"bodies-off", "consent-off"} {
		for _, mode := range []string{"full", "metadata", "none"} {
			t.Run(gate+"/"+mode, func(t *testing.T) {
				e := &traceCapture{}
				h := tracedHarness(t, e)
				if gate == "bodies-off" {
					h.onHook(attribute(mode))
					d := *h.s.Deps()
					d.Tracer = NewToolTracer(telemetry.Options{Export: e.Export, ServiceName: "test", IncludeBodies: false, Propagate: true})
					h.s.SetDeps(d)
				} else {
					h.onHook(func(hook string, cc *CallContext) {
						attribute(mode)(hook, cc)
						if hook == hookResolveTenant {
							cc.OrgConfig = &tenant.OrgConfig{Privacy: &tenant.PrivacyConfig{ContentMode: mode}}
						}
					})
				}
				h.call(t, "up_fail", refusedArgs, "Authorization: Bearer k-deny")
				if h.sink.only(t).Outcome != "denied" || len(e.spans) != 1 {
					t.Fatalf("spans=%d, want one refused call span", len(e.spans))
				}
				if _, ok := e.spans[0].Attributes[spanArgumentsKey]; ok {
					t.Fatalf("%s/%s refused call span carries an arguments attribute", gate, mode)
				}
				requireNoArgumentText(t, e.spans)
			})
		}
	}
}

// TestAllowedCallSpanArgumentsUnchanged: a call that reached its tool keeps
// today's span arguments: the arguments under content mode full, none under
// metadata and none.
func TestAllowedCallSpanArgumentsUnchanged(t *testing.T) {
	for _, mode := range []string{"full", "metadata", "none"} {
		t.Run(mode, func(t *testing.T) {
			e := &traceCapture{}
			h := tracedHarness(t, e)
			h.onHook(attribute(mode))
			h.call(t, "up_ok", refusedArgs)
			if h.sink.only(t).Outcome != OutcomeSuccess {
				t.Fatal("allowed call did not succeed")
			}
			server, client := spanPair(t, e)
			for _, span := range []*otel.Span{server, client} {
				got, ok := span.Attributes[spanArgumentsKey].(string)
				if mode != "full" {
					if ok {
						t.Fatalf("%s allowed call span carries arguments", mode)
					}
					continue
				}
				if got != refusedArgsCanonical {
					t.Fatalf("full allowed call span arguments=%q, want %q", got, refusedArgsCanonical)
				}
			}
		})
	}
}
