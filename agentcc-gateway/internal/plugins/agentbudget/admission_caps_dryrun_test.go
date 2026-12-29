package agentbudget

import (
	"encoding/json"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/models"
	capbudget "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestAdmissionDryRunProductionCallCapParity(t *testing.T) {
	for _, tc := range []struct {
		name, policy, scope, code string
		capUSD                    float64
	}{
		{"uncapped execution key", `{"budgets":{"enabled":true,"admission_caps_enabled":true,"fail_mode":"closed","no_max_tokens":"clamp"}}`, "", "", -1},
		{"unrelated daily cap", `{"budgets":{"enabled":true,"admission_caps_enabled":true,"fail_mode":"closed","no_max_tokens":"clamp","key_ids":{"other":{"limit":1,"period":"daily","hard":true,"action":"block"}}}}`, "", "", -1},
		{"per-call cap is evaluated", `{"managed_models":{"max_call_cost_usd":2},"budgets":{"enabled":true,"admission_caps_enabled":true,"fail_mode":"closed","no_max_tokens":"clamp"}}`, "", "", 2},
		{"run ceiling requires scope", `{"routing":{"agents":{"max_run_usd":2}},"budgets":{"enabled":true,"admission_caps_enabled":true,"fail_mode":"closed","no_max_tokens":"clamp","policy_revision":1}}`, "", "call_cap_unenforceable", -1},
		{"run ceiling requires store", `{"routing":{"agents":{"max_run_usd":2}},"budgets":{"enabled":true,"admission_caps_enabled":true,"fail_mode":"closed","no_max_tokens":"clamp","policy_revision":1}}`, "run", "budget_state_unavailable", -1},
		{"missing run revision", `{"routing":{"agents":{"max_run_usd":2}},"budgets":{"enabled":true,"admission_caps_enabled":true,"fail_mode":"closed","no_max_tokens":"clamp"}}`, "", "budget_state_unavailable", -1},
		{"invalid cap policy", `{"budgets":{"enabled":true,"admission_caps_enabled":true,"fail_mode":"open"}}`, "", "call_cap_unenforceable", -1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var org tenant.OrgConfig
			if err := json.Unmarshal([]byte(tc.policy), &org); err != nil {
				t.Fatal(err)
			}
			p := New(Deps{})
			for _, dry := range []bool{true, false} {
				rc := models.AcquireRequestContext()
				rc.Request = &models.ChatCompletionRequest{Model: "vendor/model"}
				rc.EndpointType = "chat"
				rc.Metadata["org_id"] = "org"
				rc.Agent.BudgetScope = tc.scope
				var refusal *models.APIError
				if dry {
					rc.Flags.AdmissionDryRun = &models.AdmissionDryRun{}
				} else {
					var admission *capbudget.Admission
					admission, refusal = capbudget.ResolveAdmission(auth.Identity{OrgID: "org", KeyID: "execution"}, &org, time.Now().Add(time.Minute))
					if refusal == nil {
						capbudget.BindAdmission(rc, admission)
					}
				}
				if refusal == nil {
					refusal = p.CallCap(rc, &org)
				}
				got := ""
				if refusal != nil {
					got = refusal.Code
				}
				if got != tc.code {
					t.Errorf("dry=%t: refusal=%q, want %q", dry, got, tc.code)
				}
				if tc.capUSD >= 0 && (rc.Billing.CallCapUSD == nil || *rc.Billing.CallCapUSD != tc.capUSD) {
					t.Errorf("dry=%t: per-call budget was not evaluated", dry)
				}
				if dry {
					if capbudget.CapRequestChecked(rc) || capbudget.RequestAdmission(rc) != nil {
						t.Error("inspection manufactured execution admission")
					}
					if _, retained := p.states.Load(rc); retained {
						t.Error("inspection retained mutable run state")
					}
				}
				rc.Release()
			}
		})
	}
}

func TestAdmissionDryRunStrictScopeOnlyReads(t *testing.T) {
	store, rdb, prefix := testStore(t)
	var org tenant.OrgConfig
	if err := json.Unmarshal([]byte(`{"routing":{"agents":{"max_run_usd":2}},"budgets":{"enabled":true,"admission_caps_enabled":true,"fail_mode":"closed","no_max_tokens":"clamp","policy_revision":1}}`), &org); err != nil {
		t.Fatal(err)
	}
	p := New(Deps{Store: store})
	rc := call(t, 0)
	rc.Agent.BudgetScope = "inspection-only"
	rc.Flags.AdmissionDryRun = &models.AdmissionDryRun{}
	before := len(scanKeys(rdb, prefix))
	if err := p.CallCap(rc, &org); err != nil {
		t.Fatal(err)
	}
	if rc.Billing.CallCapUSD == nil || *rc.Billing.CallCapUSD != 2 {
		t.Fatal("strict read lost the configured run ceiling")
	}
	rc.RunFinalizers()
	if len(scanKeys(rdb, prefix)) != before || capbudget.CapRequestChecked(rc) {
		t.Fatal("strict inspection created stored state or execution admission")
	}
	if _, retained := p.states.Load(rc); retained {
		t.Fatal("strict inspection retained run state")
	}
}
