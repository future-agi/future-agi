package guardrails

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func policyFor(mode string) *tenant.GuardrailConfig {
	return &tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{keyTestPolicy("one", mode, "block", false)}}
}

// Without a policy nothing reads a receipt. Everything that is not certain counts as a policy.
func TestKeyHasNoPolicyOnlyWhenTheHeldSnapshotSaysSo(t *testing.T) {
	hold := func(p *GuardrailPlugin, rc *models.RequestContext) { p.orgSnapshotFor(rc, "org") }
	for _, tc := range []struct {
		name  string
		key   string
		cfg   *tenant.GuardrailConfig
		setup func(*GuardrailPlugin, *models.RequestContext)
		want  bool
	}{
		{"the policy names another key", "key-b", policyFor("enforce"), hold, true},
		{"the organization has no guardrails", "key-a", nil, hold, true},
		{"a policy that blocks", "key-a", policyFor("enforce"), hold, false},
		{"a policy that only monitors", "key-a", policyFor("monitor"), hold, false},
		{"no snapshot yet", "key-b", policyFor("enforce"), func(*GuardrailPlugin, *models.RequestContext) {}, false},
		{"a snapshot of another organization", "key-b", policyFor("enforce"), func(p *GuardrailPlugin, rc *models.RequestContext) {
			p.orgSnapshotFor(rc, "other")
		}, false},
		{"an incomplete snapshot", "key-b", policyFor("enforce"), func(p *GuardrailPlugin, rc *models.RequestContext) {
			hold(p, rc)
			whole := rc.GuardrailSnapshot.(*requestSnapshots).get("org")
			rc.GuardrailSnapshot = &requestSnapshots{owner: p, snaps: []*orgSnapshot{{owner: p, orgID: "org", config: whole.config, incomplete: true}}}
		}, false},
		{"a key that was not authenticated", "key-b", policyFor("enforce"), func(p *GuardrailPlugin, rc *models.RequestContext) {
			hold(p, rc)
			rc.Inspection = models.NewInspectionState(rc.Inspection.Contract())
		}, false},
		{"no inspection", "key-b", policyFor("enforce"), func(p *GuardrailPlugin, rc *models.RequestContext) {
			hold(p, rc)
			rc.Inspection = nil
		}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p, rc := keyTestPlugin(tc.cfg, nil), keyTestContext(tc.key)
			defer rc.Release()
			tc.setup(p, rc)
			if got := rc.KeyHasNoPolicy(); got != tc.want {
				t.Fatalf("got %v, want %v", got, tc.want)
			}
		})
	}
}

// A policy that is published while the call runs is for the next one.
func TestKeyHasNoPolicyForTheWholeCall(t *testing.T) {
	p := keyTestPlugin(&tenant.GuardrailConfig{}, nil)
	rc := keyTestContext("key-a")
	defer rc.Release()
	if p.ProcessRequest(context.Background(), rc); !rc.KeyHasNoPolicy() {
		t.Fatal("the key has no policy, and the gateway does not know it after the request's checks")
	}
	p.tenantStore.Set("org", &tenant.OrgConfig{Guardrails: policyFor("enforce")})
	if err := p.ReloadOrg("org"); err != nil {
		t.Fatal(err)
	}
	if !rc.KeyHasNoPolicy() || p.SelectsKeyPolicies(rc) {
		t.Error("the call took the policy in the middle")
	}
	next := keyTestContext("key-a")
	defer next.Release()
	if !p.SelectsKeyPolicies(next) || next.KeyHasNoPolicy() {
		t.Error("the next call has no policy")
	}
}

// The gateway keeps a copy of what the checks read either way. Its receipt is made again
// only when a policy can ask for it, and a new receipt has no decision.
func TestTheCopyForTheChecksGetsAReceiptOnlyForAKeyWithAPolicy(t *testing.T) {
	for key, again := range map[string]bool{"key-a": true, "key-b": false} {
		for name, stage := range map[string]Stage{"request": StagePre, "answer": StagePost} {
			t.Run(key+"/"+name, func(t *testing.T) {
				p, rc := keyTestPlugin(policyFor("enforce"), nil), keyTestContext(key)
				defer rc.Release()
				reloadRespond(rc)
				rc.GuardrailRequest, rc.GuardrailResponse = rc.Request, rc.Response
				completeKeyTestContext(rc)
				p.orgSnapshotFor(rc, "org")
				rc.Inspection.Decide(inspectionStage(stage), inspectionPayload(rc, stage))
				if !rc.Inspection.IsDecided(inspectionStage(stage), inspectionPayload(rc, stage)) {
					t.Fatal("there is no decision to lose")
				}
				preserveSelectedProjection(rc, stage)
				if stage == StagePre && (rc.SelectedGuardrailRequest() == nil || rc.SelectedGuardrailRequest() == rc.Request) ||
					stage == StagePost && (rc.SelectedGuardrailResponse == nil || rc.SelectedGuardrailResponse == rc.Response) {
					t.Fatal("there is no copy")
				}
				if made := !rc.Inspection.IsDecided(inspectionStage(stage), inspectionPayload(rc, stage)); made != again {
					t.Errorf("a new receipt: %v, want %v", made, again)
				}
			})
		}
	}
}
