package guardrails

import (
	"context"
	"testing"
)

type requestOnly struct{}

func (requestOnly) Name() string                                    { return "request-only" }
func (requestOnly) Stage() Stage                                    { return StagePre }
func (requestOnly) Check(context.Context, *CheckInput) *CheckResult { return &CheckResult{Pass: true} }
func (requestOnly) ChecksRequestOnly()                              {}

// A check that wraps another one, or stands in for one, reads what it wants: it does not
// get the mark of the check inside.
func TestRequestOnlyChecker_IsNotTakenFromAWrappedCheck(t *testing.T) {
	if readsInspectionRequest(requestOnly{}) {
		t.Fatal("the check has the mark")
	}
	for name, g := range map[string]Guardrail{
		"text view":         selectedTextCheck{requestOnly{}},
		"invalid threshold": invalidSelectedThreshold{Guardrail: requestOnly{}},
		"unavailable":       unavailableKeyPolicyCheck{name: "x"},
	} {
		if !readsInspectionRequest(g) {
			t.Errorf("%s: has the mark", name)
		}
	}
}
