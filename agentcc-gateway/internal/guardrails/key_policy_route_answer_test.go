package guardrails

import (
	"context"
	"encoding/json"
	"fmt"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// policyOfChecks is a policy for key-a with n checks that pass, and their registry.
func policyOfChecks(n int, mode string, stage Stage) (*tenant.GuardrailConfig, map[string]Guardrail) {
	checks, registry := map[string]*tenant.GuardrailCheck{}, map[string]Guardrail{}
	for i := range n {
		name := fmt.Sprintf("check-%02d", i)
		checks[name] = &tenant.GuardrailCheck{Enabled: true, Action: "block"}
		registry[name] = &runtimeAdmissionCheck{name: name, stage: stage}
	}
	return &tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{{ID: "one", Name: "one", Mode: mode, KeyIDs: []string{"key-a"}, Checks: checks}}}, registry
}

// changesTheRequest rewrites the request while the policy's checks are collected, once the
// first of them is. No real check does this: it shows whether the payload is read again.
type changesTheRequest struct {
	runtimeAdmissionCheck
	rc *models.RequestContext
}

func (g *changesTheRequest) Stage() Stage {
	if g.rc.Inspection.Required(models.InspectionInput) {
		g.rc.Request.Messages[0].Content = json.RawMessage(`"changed"`)
	}
	return StagePre
}

// The checks of a policy share one look at whether the payload is the complete one. In
// this test, a change after that look is still held back.
func TestTheChecksOfAPolicyShareOneLookAtThePayload(t *testing.T) {
	cfg, registry := policyOfChecks(2, "enforce", StagePre)
	rc := keyTestContext("key-a")
	defer rc.Release()
	registry["check-01"] = &changesTheRequest{runtimeAdmissionCheck{name: "check-01"}, rc}
	res := keyTestPlugin(cfg, registry).runKeyPolicies(context.Background(), rc, "org", cfg, StagePre, nil)
	if string(rc.Request.Messages[0].Content) != `"changed"` {
		t.Fatal("the request did not change")
	}
	if res.Action != pipeline.Continue {
		t.Errorf("the second check looked at the payload again: %+v", res)
	}
	if err := rc.Inspection.ReleaseError(); err == nil || err.Code != "input_guardrail_unsupported" {
		t.Errorf("the answer to a changed request would go out: %v", err)
	}
}

// A payload that is not complete is so for each check of the policy, with the same reason.
func TestEachCheckOfAPolicyHearsThatThePayloadIsNotComplete(t *testing.T) {
	const missing = ": complete payload inspection receipt is missing or stale"
	for stage, reason := range map[Stage]string{StagePre: "input_guardrail_unsupported" + missing, StagePost: "output_guardrail_unsupported" + missing} {
		for _, mode := range []string{"enforce", "monitor"} {
			t.Run(fmt.Sprintf("%v/%s", stage, mode), func(t *testing.T) {
				cfg, registry := policyOfChecks(3, mode, stage)
				p, rc := keyTestPlugin(cfg, registry), keyTestContext("key-a")
				defer rc.Release()
				reloadRespond(rc)
				completeKeyTestContext(rc)
				rc.Request.Messages[0].Content = json.RawMessage(`"changed"`)
				rc.Response.Choices[0].Message.Content = json.RawMessage(`"changed"`)
				res := p.runKeyPolicies(context.Background(), rc, "org", cfg, stage, nil)
				for name, g := range registry {
					if calls := g.(*runtimeAdmissionCheck).calls; calls != 0 {
						t.Errorf("%s ran on a payload that is not complete", name)
					}
				}
				if mode == "enforce" {
					if res.Action != pipeline.ShortCircuit || res.Error == nil || res.Error.Message != reason {
						t.Errorf("not refused for that reason: %+v", res)
					}
					return
				}
				if res.Action != pipeline.Continue || len(rc.GuardrailResults) != 3 {
					t.Fatalf("got %+v with %d results, want 3 checks that could not run", res, len(rc.GuardrailResults))
				}
				for i, r := range rc.GuardrailResults {
					if name := fmt.Sprintf("check-%02d", i); r.Name != name || r.Message != fmt.Sprintf("guardrail_unavailable: %q", name) || r.WouldAction != "block" {
						t.Errorf("%s is not reported as one that could not run: %+v", name, r)
					}
				}
			})
		}
	}
}

// A check of the first policy rewrites the request, and the next policy's checks read the
// new text.
func TestTheNextPolicyLooksAtTheRewrittenRequest(t *testing.T) {
	for text, blocked := range map[string]bool{"secret": false, "rewritten": true} {
		t.Run("the second policy blocks "+text, func(t *testing.T) {
			first := keyTestPolicy("first", "enforce", "log", true)
			second := keyTestPolicy("second", "enforce", "block", false)
			first.Priority, second.Priority = 1, 2
			p := keyTestPlugin(&tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{second, first}}, map[string]Guardrail{
				"pii": &keyTestCheck{name: "pii", mutate: true}, "secret": wordCheck{word: text},
			})
			rc := keyTestContext("key-a")
			defer rc.Release()
			res := p.ProcessRequest(context.Background(), rc)
			if got := res.Action == pipeline.ShortCircuit; got != blocked {
				t.Fatalf("blocked: %v, want %v (%+v, %+v)", got, blocked, res, rc.GuardrailResults)
			}
			if blocked && (res.Error == nil || res.Error.Code != "content_blocked") {
				t.Errorf("refused, but not by the check: %+v", res.Error)
			}
			if string(rc.Request.Messages[0].Content) != `"rewritten"` {
				t.Errorf("the request holds %s", rc.Request.Messages[0].Content)
			}
		})
	}
}

// changesWhenItRuns rewrites the request behind the gateway's back.
type changesWhenItRuns struct{ rc *models.RequestContext }

func (changesWhenItRuns) Name() string { return "secret" }
func (changesWhenItRuns) Stage() Stage { return StagePre }
func (g changesWhenItRuns) Check(context.Context, *CheckInput) *CheckResult {
	g.rc.Request.Messages[0].Content = json.RawMessage(`"changed"`)
	return &CheckResult{Pass: true}
}

// The look of one policy does not stand for the next one: a check ran in between.
func TestTheNextPolicyLooksAtThePayloadItself(t *testing.T) {
	first, second := keyTestPolicy("first", "enforce", "log", false), keyTestPolicy("second", "enforce", "block", false)
	first.Priority, second.Priority = 1, 2
	second.Checks = map[string]*tenant.GuardrailCheck{"other": {Enabled: true, Action: "block"}}
	other := &runtimeAdmissionCheck{name: "other", stage: StagePre}
	rc := keyTestContext("key-a")
	defer rc.Release()
	cfg := &tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{first, second}}
	res := keyTestPlugin(cfg, map[string]Guardrail{"secret": changesWhenItRuns{rc}, "other": other}).runKeyPolicies(context.Background(), rc, "org", cfg, StagePre, nil)
	if res.Action != pipeline.ShortCircuit || res.Error == nil || res.Error.Code != "input_guardrail_unsupported" || other.calls != 0 {
		t.Errorf("the second policy did not look at the changed request: %+v, its check ran %d times", res, other.calls)
	}
}
