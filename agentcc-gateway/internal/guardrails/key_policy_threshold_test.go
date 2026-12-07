package guardrails

import (
	"context"
	"fmt"
	"math"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestSelectedThresholdReadiness(t *testing.T) {
	for _, threshold := range []float64{-0.1, 1.1, math.NaN(), math.Inf(1), math.Inf(-1), 0, 0.5, 1} {
		for _, stage := range []Stage{StagePre, StagePost} {
			t.Run(fmt.Sprintf("%v/%v", threshold, stage), func(t *testing.T) {
				g := &runtimeAdmissionCheck{name: "custom", stage: stage}
				p := keyTestPlugin(nil, map[string]Guardrail{"custom": g})
				check := &tenant.GuardrailCheck{Enabled: true, ConfidenceThreshold: threshold}
				got := p.getKeyPolicyGuardrail("org-a", "custom", "threshold", check)
				invalid := math.IsNaN(threshold) || math.IsInf(threshold, 0) || threshold < 0 || threshold > 1
				if got.Stage() != stage {
					t.Fatalf("stage lost: %v", got.Stage())
				}
				result := got.Check(context.Background(), &CheckInput{})
				if (result.Err != nil) != invalid {
					t.Fatalf("threshold=%v error=%v", threshold, result.Err)
				}
				if invalid && g.calls != 0 {
					t.Fatal("invalid threshold executed implementation")
				}
			})
		}
	}
}

// A selected check whose threshold is out of range can never run. On Enforce
// misconfigured_action alone decides it, whatever fail_open says: warn leaves
// it out (no outcome recorded, the request flagged); block refuses the request
// when its action is block and records the unavailable outcome otherwise. A
// Monitor policy records it in either mode.
func TestSelectedThresholdUnavailableEnvelope(t *testing.T) {
	for _, misconfigured := range []string{MisconfiguredWarn, MisconfiguredBlock} {
		for _, mode := range []string{"enforce", "monitor"} {
			for _, open := range []bool{false, true} {
				for _, action := range []string{"block", "warn", "log"} {
					t.Run(fmt.Sprintf("%s/%s/%v/%s", misconfigured, mode, open, action), func(t *testing.T) {
						g := &runtimeAdmissionCheck{name: "custom", stage: StagePre}
						pol := &tenant.KeyGuardrailPolicy{ID: "threshold", Mode: mode, KeyIDs: []string{"key-a"}, Checks: map[string]*tenant.GuardrailCheck{"custom": {Enabled: true, Action: action, ConfidenceThreshold: 1.1}}}
						p := keyTestPlugin(&tenant.GuardrailConfig{FailOpen: open, KeyPolicies: []*tenant.KeyGuardrailPolicy{pol}}, map[string]Guardrail{"custom": g})
						p.misconfigured = newMisconfiguredPolicy(misconfigured)
						rc := keyTestContext("key-a")
						defer rc.Release()
						res := p.ProcessRequest(context.Background(), rc)
						leftOut := mode == "enforce" && misconfigured == MisconfiguredWarn
						if mode == "enforce" && misconfigured == MisconfiguredBlock && action == "block" {
							if res.Error == nil || res.Error.Code != "guardrail_unavailable" || res.Error.Status != 503 {
								t.Fatalf("expected unavailable: %+v", res)
							}
						} else if res.Action != pipeline.Continue {
							t.Fatalf("nonblocking control refused: %+v", res)
						}
						wantResults := 1
						if leftOut {
							wantResults = 0
						}
						if g.calls != 0 || len(rc.GuardrailResults) != wantResults {
							t.Fatalf("calls=%d results=%+v, want %d", g.calls, rc.GuardrailResults, wantResults)
						}
						if flag := rc.Metadata[MisconfiguredMetadataKey]; leftOut != (flag == "1") {
							t.Fatalf("misconfigured flag = %q, left out = %v", flag, leftOut)
						}
					})
				}
			}
		}
	}
}
