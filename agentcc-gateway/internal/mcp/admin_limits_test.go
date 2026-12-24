package mcp

import (
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/contracts/schematest"
)

// A test run is not counted, but a limit that cannot be read, or
// one of 0, still refuses it, and needs no shared state to do so.
func TestTestRunsAndToolLimits(t *testing.T) {
	for budgets, want := range map[string]string{
		`{"rpm_per_key":1,"max_tool_calls_per_run":1}`:                                "",
		`{"per_tool":{"mock/*":{"rpm":1,"max_calls_per_run":1}}}`:                     "",
		`{"per_tool":{"other/*":{"rpm":-1,"max_calls_per_run":-1}}}`:                  "",
		`{"per_tool":{"other/*":{"rpm":0,"max_calls_per_run":0}}}`:                    "",
		`{"per_tool":{"mock/*":{"max_calls_per_run":5},"mock/x":null,"*/*":null}}`:    "",
		`{"per_tool":{"mock/*":{"max_calls_per_run":5},"*":{"max_calls_per_run":0}}}`: "tool_budget_exhausted",
		`{"per_tool":{"mock/*":{"max_calls_per_run":0},"*":{"max_calls_per_run":5}}}`: "tool_budget_exhausted",
		`{"per_tool":{"mock/*":{"rpm":5},"*":{"rpm":0}}}`:                             "tool_denied",
		`{"per_tool":{"mock/*":{"rpm":0},"*":{"rpm":5}}}`:                             "tool_denied",
		`{"rpm_per_key":-1}`:                 "policy_unavailable",
		`{"per_tool":{"mock/*":{"rpm":-1}}}`: "policy_unavailable",
		`{"max_tool_calls_per_run":-1}`:      "policy_unavailable",
		`{"max_tool_calls_per_run":5,"per_tool":{"mock/*":{"max_calls_per_run":-1}}}`: "policy_unavailable",
		`{"rpm_per_key":0}`:            "tool_denied",
		`{"max_tool_calls_per_run":0}`: "tool_budget_exhausted",
		`{"max_tool_calls_per_run":5,"per_tool":{"mock/*":{"max_calls_per_run":0}}}`: "tool_budget_exhausted",
	} {
		t.Run(budgets, func(t *testing.T) {
			cc := w5bCall("org-admin", budgets)
			cc.Principal = Principal{Kind: PrincipalAdmin, OrgID: "org-admin"}
			cc.ToolCallID = ""
			markTestRun(cc)
			limits := NewToolLimits(nil)
			_, denial := limits.Admit(cc)
			if denial == nil {
				_, denial = limits.Hold(cc, 0)
			}
			if cc.Budget.Scope != "" || cc.Budget.CallsRemaining != nil {
				t.Errorf("budget = %+v, want none", cc.Budget)
			}
			if want == "" {
				if denial != nil {
					t.Fatalf("refused: %v", denial)
				}
				return
			}
			if denial == nil || denial.Code != want {
				t.Fatalf("denial = %v, want %s", denial, want)
			}
			if want == "tool_budget_exhausted" {
				if meta, _ := denial.Metadata.(map[string]any); meta["scope"] != nil || meta["rule"] == nil {
					t.Errorf("metadata = %v, want the rule and no run", meta)
				}
				return // mcp-denial-v1 asks for a run; that object goes to MCP callers only
			}
			if errs := schematest.ValidateDef(t, "mcp-denial-v1.schema.json", "Error", denial.Object()); len(errs) > 0 {
				t.Errorf("the refusal breaks mcp-denial-v1: %v", errs)
			}
		})
	}
}

// Only a marked call of the admin is left out. Any other call that names
// nobody to count for is refused, the admin's own unmarked call included.
func TestOnlyAMarkedAdminCallIsLeftOutOfToolLimits(t *testing.T) {
	for _, tc := range []struct {
		kind   PrincipalKind
		marked bool
	}{
		{PrincipalAdmin, false}, {PrincipalKey, true}, {PrincipalOAuth, true},
		{PrincipalRuntime, true}, {PrincipalCallback, true}, {"", true},
	} {
		cc := w5bCall("org", `{"rpm_per_key":1,"max_tool_calls_per_run":1}`)
		cc.Principal = Principal{Kind: tc.kind, OrgID: "org"}
		if tc.marked {
			markTestRun(cc)
		}
		limits := NewToolLimits(nil)
		if _, denial := limits.Admit(cc); denial == nil || denial.Code != "policy_unavailable" {
			t.Errorf("%+v: rate limit = %v, want policy_unavailable", tc, denial)
		}
		if _, denial := limits.Hold(cc, 0); denial == nil || denial.Code != "policy_unavailable" {
			t.Errorf("%+v: run limit = %v, want policy_unavailable", tc, denial)
		}
	}
}

func markTestRun(cc *CallContext) {
	cc.ctx = WithTestRun(httptest.NewRequest("POST", "/-/mcp/test", nil)).Context()
}
