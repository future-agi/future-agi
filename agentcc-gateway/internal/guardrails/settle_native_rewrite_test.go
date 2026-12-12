package guardrails

import (
	"context"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type alwaysTriggerReadOnlyCheck struct {
	name string
}

func (g *alwaysTriggerReadOnlyCheck) Name() string { return g.name }
func (g *alwaysTriggerReadOnlyCheck) Stage() Stage { return StagePre }
func (g *alwaysTriggerReadOnlyCheck) Check(_ context.Context, _ *CheckInput) *CheckResult {
	return &CheckResult{Score: 1, Message: "read-only match"}
}

func TestSettleNativeInputRewritePreservesReadOnlyAndKeyRows(t *testing.T) {
	newNativeContext := func(t *testing.T) *GuardrailPlugin {
		t.Helper()
		registry := map[string]Guardrail{
			"pii":       &keyTestCheck{name: "pii", mutate: true},
			"read-only": &alwaysTriggerReadOnlyCheck{name: "read-only"},
		}
		keyPol := keyTestPolicy("key-log", "enforce", "log", true)
		cfg := &tenant.GuardrailConfig{
			PipelineMode: "sequential",
			Checks: map[string]*tenant.GuardrailCheck{
				"pii":       {Enabled: true, Action: "log"},
				"read-only": {Enabled: true, Action: "log"},
			},
			KeyPolicies: []*tenant.KeyGuardrailPolicy{keyPol},
		}
		return keyTestPlugin(cfg, registry)
	}

	t.Run("committed_promotes_only_working_rewrite_rows", func(t *testing.T) {
		p := newNativeContext(t)
		rc := keyTestContext("key-a")
		defer rc.Release()
		rc.GuardrailRequest = rc.Request
		rc.Request = nil

		if res := p.ProcessRequest(context.Background(), rc); res.Action != pipeline.Continue {
			t.Fatalf("unexpected pre result: %+v", res)
		}
		// Before settlement, no row on a native route may already claim "redacted".
		for _, r := range rc.GuardrailResults {
			if r.Outcome == "redacted" {
				t.Fatalf("row marked redacted before wire scan/commit: %+v", r)
			}
		}

		SettleNativeInputRewrite(rc, true)

		var sawOrgPII, sawOrgReadOnly, sawKeyPII bool
		for _, r := range rc.GuardrailResults {
			if strings.Contains(r.Message, passThroughNote) {
				t.Fatalf("settled row still claims body forwarded unchanged: %+v", r)
			}
			switch {
			case r.PolicyScope == "org" && r.Name == "pii":
				sawOrgPII = true
				if r.Outcome != "redacted" {
					t.Fatalf("org remediator row outcome=%q want=redacted", r.Outcome)
				}
			case r.PolicyScope == "org" && r.Name == "read-only":
				sawOrgReadOnly = true
				if r.Outcome != "logged" {
					t.Fatalf("org read-only row outcome=%q want=logged", r.Outcome)
				}
			case r.PolicyScope == "key" && r.Name == "pii":
				sawKeyPII = true
				if r.Outcome != "logged" {
					t.Fatalf("key inspection-only row outcome=%q want=logged", r.Outcome)
				}
			}
		}
		if !sawOrgPII || !sawOrgReadOnly || !sawKeyPII {
			t.Fatalf("missing expected rows: orgPII=%v orgReadOnly=%v keyPII=%v results=%+v",
				sawOrgPII, sawOrgReadOnly, sawKeyPII, rc.GuardrailResults)
		}
	})

	t.Run("rejected_never_marks_any_row_redacted", func(t *testing.T) {
		p := newNativeContext(t)
		rc := keyTestContext("key-a")
		defer rc.Release()
		rc.GuardrailRequest = rc.Request
		rc.Request = nil

		if res := p.ProcessRequest(context.Background(), rc); res.Action != pipeline.Continue {
			t.Fatalf("unexpected pre result: %+v", res)
		}

		SettleNativeInputRewrite(rc, false)

		for _, r := range rc.GuardrailResults {
			if r.Outcome == "redacted" {
				t.Fatalf("rejected commit marked row redacted: %+v", r)
			}
			if strings.Contains(r.Message, passThroughNote) {
				t.Fatalf("rejected commit row still claims body forwarded unchanged: %+v", r)
			}
		}
	})
}
