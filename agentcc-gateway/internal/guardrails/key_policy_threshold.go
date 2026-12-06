package guardrails

import (
	"context"
	"math"

	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Threshold readiness belongs to the selected caller, not the shared leaf:
// legacy org/static checks retain their existing threshold semantics. Preserve
// a resolved stage so an invalid output policy cannot disappear on stored reads.
func selectedThresholdReady(g Guardrail, check *tenant.GuardrailCheck) Guardrail {
	if g == nil || check == nil {
		return g
	}
	// Keep an existing unavailable envelope's stage/identity intact.
	if _, unavailable := g.(unavailableKeyPolicyCheck); unavailable {
		return g
	}
	threshold := check.ConfidenceThreshold
	if math.IsNaN(threshold) || math.IsInf(threshold, 0) || threshold < 0 || threshold > 1 {
		return invalidSelectedThreshold{Guardrail: g}
	}
	return g
}

// invalidSelectedThreshold is a check whose policy threshold is not a number in
// [0, 1]: it can never run as configured, so it is a configuration failure,
// which misconfigured_action governs under fail_open.
type invalidSelectedThreshold struct{ Guardrail }

func (invalidSelectedThreshold) Check(context.Context, *CheckInput) *CheckResult {
	return ConfigurationFailure("configured guardrail threshold is unavailable")
}
