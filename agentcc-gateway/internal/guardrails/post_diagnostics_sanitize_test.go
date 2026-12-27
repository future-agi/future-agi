package guardrails

import (
	"context"
	"math"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestPostDiagnosticsSanitizedOnBlockAndWarn(t *testing.T) {
	const rawSecret = "upstream-vault-credential-9921-raw"
	rawMsg := "matched output secret=" + rawSecret + "\r\n" + strings.Repeat("A", 1024)

	t.Run("static post block", func(t *testing.T) {
		registry := map[string]Guardrail{
			"output-check": &mockGuardrail{
				name:   "output-check",
				stage:  StagePost,
				result: &CheckResult{Pass: false, Score: 0.95, Message: rawMsg},
			},
		}
		eng := NewEngine(config.GuardrailsConfig{
			Rules: []config.GuardrailRuleConfig{
				{Name: "output-check", Stage: "post", Mode: "sync", Action: "block", Threshold: 0.5},
			},
		}, registry)
		plugin := NewPlugin(eng, registry, nil, nil, nil)

		rc := orgPostContext()
		defer rc.Release()
		rc.AddLogSecrets(rawSecret)

		res := plugin.ProcessResponse(context.Background(), rc)
		if res.Error == nil {
			t.Fatal("expected static post block error")
		}
		if strings.Contains(res.Error.Message, rawSecret) {
			t.Fatalf("block error leaked registered secret: %q", res.Error.Message)
		}
		if strings.ContainsAny(res.Error.Message, "\r\n") {
			t.Fatalf("block error kept control chars: %q", res.Error.Message)
		}
		if len(rc.GuardrailResults) != 1 {
			t.Fatalf("GuardrailResults = %+v, want 1 entry", rc.GuardrailResults)
		}
		stored := rc.GuardrailResults[0].Message
		if strings.Contains(stored, rawSecret) {
			t.Fatalf("stored GuardrailResult leaked secret: %q", stored)
		}
		if len(stored) > maxGuardrailDiagnosticBytes {
			t.Fatalf("stored GuardrailResult length = %d, want <= %d", len(stored), maxGuardrailDiagnosticBytes)
		}
	})

	t.Run("org post warn", func(t *testing.T) {
		registry := map[string]Guardrail{
			"output-check": &mockGuardrail{
				name:   "output-check",
				stage:  StagePost,
				result: &CheckResult{Pass: false, Score: 0.95, Message: rawMsg},
			},
		}
		tenants := tenant.NewStore()
		tenants.Set("org-post", &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{
			Checks: map[string]*tenant.GuardrailCheck{
				"output-check": {Enabled: true, Action: "warn", ConfidenceThreshold: 0.5},
			},
		}})
		plugin := NewPlugin(nil, registry, nil, nil, tenants)

		rc := orgPostContext()
		defer rc.Release()
		rc.AddLogSecrets(rawSecret)

		res := plugin.ProcessResponse(context.Background(), rc)
		if res.Error != nil {
			t.Fatalf("warn check returned unexpected error: %v", res.Error)
		}
		warn := rc.Metadata["guardrail_warnings"]
		if strings.Contains(warn, rawSecret) {
			t.Fatalf("guardrail_warnings leaked secret: %q", warn)
		}
		if len(warn) > maxGuardrailDiagnosticBytes {
			t.Fatalf("guardrail_warnings length = %d, want <= %d", len(warn), maxGuardrailDiagnosticBytes)
		}
	})
}

// An organization's check with a finite threshold runs as in v1.68: its score,
// at most 1, never exceeds a threshold of 1 or more, and always exceeds a
// negative one.
func TestOrgCheckRunsWithAThresholdOutsideZeroToOne(t *testing.T) {
	for _, tc := range []struct {
		threshold, score float64
		blocked          bool
	}{
		{50, 1, false}, {1.5, 1, false}, {50, 0, false}, {1, 1, false}, {-1, 0, true}, {0.8, 1, true}, {0.8, 0, false},
	} {
		for _, failOpen := range []bool{false, true} {
			registry := map[string]Guardrail{
				"output-check": &mockGuardrail{name: "output-check", stage: StagePre, result: &CheckResult{Pass: tc.score == 0, Score: tc.score}},
			}
			tenants := tenant.NewStore()
			tenants.Set("org-post", &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{
				FailOpen: &failOpen,
				Checks: map[string]*tenant.GuardrailCheck{
					"output-check": {Enabled: true, Action: "block", ConfidenceThreshold: tc.threshold},
					"empty-check":  nil,
				},
			}})
			plugin := NewPlugin(nil, registry, nil, nil, tenants)
			if err := plugin.ReloadOrg("org-post"); err != nil {
				t.Fatalf("threshold %v: ReloadOrg: %v", tc.threshold, err)
			}
			rc := orgPostContext()
			res := plugin.ProcessRequest(context.Background(), rc)
			if (res.Error != nil) != tc.blocked || res.Error != nil && res.Error.Code == "guardrail_unavailable" {
				t.Errorf("threshold %v, score %v, fail open %v: got %v, want blocked %v", tc.threshold, tc.score, failOpen, res.Error, tc.blocked)
			}
			rc.Release()
		}
	}
}

// A stored check, key policy or check of a key policy without content is passed
// over, and the calls of the key go on with the checks that have content.
func TestOrgChecksWithoutContentArePassedOver(t *testing.T) {
	for _, score := range []float64{0, 1} {
		registry := map[string]Guardrail{
			"output-check": &mockGuardrail{name: "output-check", stage: StagePre, result: &CheckResult{Pass: score == 0, Score: score}},
		}
		tenants := tenant.NewStore()
		tenants.Set("org", &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{
			Checks: map[string]*tenant.GuardrailCheck{"empty-check": nil},
			KeyPolicies: []*tenant.KeyGuardrailPolicy{nil, {
				ID: "p1", Mode: "enforce", KeyIDs: []string{"key-a"},
				Checks: map[string]*tenant.GuardrailCheck{
					"empty-check":  nil,
					"output-check": {Enabled: true, Action: "block", ConfidenceThreshold: 0.8},
				},
			}},
		}})
		plugin := NewPlugin(nil, registry, nil, nil, tenants)
		rc := keyTestContext("key-a")
		if res := plugin.ProcessRequest(context.Background(), rc); (res.Error != nil) != (score == 1) {
			t.Errorf("score %v: got %v", score, res.Error)
		}
		rc.Release()
	}
}

func TestOrgSnapshot_RejectsAThresholdThatIsNoNumber(t *testing.T) {
	for _, bad := range []float64{math.NaN(), math.Inf(1), math.Inf(-1)} {
		registry := map[string]Guardrail{
			"output-check": &mockGuardrail{
				name:   "output-check",
				stage:  StagePre,
				result: &CheckResult{Pass: true},
			},
		}
		tenants := tenant.NewStore()
		tenants.Set("org-bad-thresh", &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{
			Checks: map[string]*tenant.GuardrailCheck{
				"output-check": {Enabled: true, Action: "block", ConfidenceThreshold: bad},
			},
		}})
		plugin := NewPlugin(nil, registry, nil, nil, tenants)

		if err := plugin.ReloadOrg("org-bad-thresh"); err == nil {
			t.Fatalf("ReloadOrg accepted invalid confidence_threshold=%v", bad)
		}
	}
}
