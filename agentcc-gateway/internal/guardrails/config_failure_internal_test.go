package guardrails

import (
	"context"
	"errors"
	"fmt"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestAdmitFailure(t *testing.T) {
	misconfigured := ConfigurationFailure("synthetic check: missing eval_id").Err
	outage := ExecutionFailure("synthetic check: provider unavailable").Err
	for _, tc := range []struct {
		failOpen bool
		action   string
		err      error
		want     bool
	}{
		{true, MisconfiguredWarn, outage, true},
		{true, MisconfiguredBlock, outage, true},
		{false, MisconfiguredWarn, outage, false},
		{false, MisconfiguredBlock, outage, false},
		{true, MisconfiguredWarn, misconfigured, true},
		{true, MisconfiguredBlock, misconfigured, false},
		{false, MisconfiguredWarn, misconfigured, false},
		{false, MisconfiguredBlock, misconfigured, false},
		{true, MisconfiguredBlock, fmt.Errorf("wrapped: %w", misconfigured), false},
		{true, MisconfiguredBlock, context.DeadlineExceeded, true},
	} {
		if got := admitFailure(tc.failOpen, tc.action, tc.err); got != tc.want {
			t.Errorf("admitFailure(%v, %q, %v) = %v, want %v", tc.failOpen, tc.action, tc.err, got, tc.want)
		}
	}
}

func TestNewMisconfiguredPolicyDefaultsToWarn(t *testing.T) {
	for action, want := range map[string]string{"": MisconfiguredWarn, "warn": MisconfiguredWarn, "block": MisconfiguredBlock} {
		if got := newMisconfiguredPolicy(action).action; got != want {
			t.Errorf("newMisconfiguredPolicy(%q).action = %q, want %q", action, got, want)
		}
	}
	// A plugin built without an engine has no policy of its own: warn, no counter.
	var none *misconfiguredPolicy
	if !none.admit(true, "", "check", ConfigurationFailure("synthetic").Err) {
		t.Error("a nil policy must behave as warn")
	}
}

// A monitor policy only records: every failed check stays admitted and is
// logged, a misconfigured one included, in either misconfigured_action.
func TestMonitorPolicyStillAdmitsAMisconfiguredCheck(t *testing.T) {
	for _, action := range []string{MisconfiguredWarn, MisconfiguredBlock} {
		for _, sequential := range []bool{true, false} {
			t.Run(fmt.Sprintf("%s/sequential=%v", action, sequential), func(t *testing.T) {
				engine := NewEngine(config.GuardrailsConfig{MisconfiguredAction: action}, nil)
				p := NewPlugin(engine, nil, nil, nil, nil)
				block := &tenant.GuardrailCheck{Enabled: true, Action: "block", ConfidenceThreshold: 0.5}
				failing := orgCheck{name: "check", check: block, g: &mockGuardrail{
					name: "check", stage: StagePre,
					result: ConfigurationFailure("synthetic check: missing eval_id"),
				}}
				passing := orgCheck{name: "other", check: block, g: &mockGuardrail{
					name: "other", stage: StagePre, result: &CheckResult{Pass: true},
				}}
				input := &CheckInput{Request: &models.ChatCompletionRequest{Model: "gpt-4o"}, Metadata: map[string]string{}}

				outcomes := p.simulateKeyPolicy(context.Background(), []orgCheck{failing, passing}, input, time.Second, sequential)

				cr := outcomes[0]
				if cr == nil || !errors.Is(cr.Err, ErrGuardrailMisconfigured) {
					t.Fatalf("outcome = %+v, want the configuration failure", cr)
				}
				if !cr.FailureAdmitted {
					t.Fatal("a monitor run must admit every failed check")
				}

				rc := models.AcquireRequestContext()
				defer rc.Release()
				result := &PipelineResult{}
				pol := &tenant.KeyGuardrailPolicy{ID: "synthetic-policy", Name: "synthetic", Mode: "monitor"}
				p.recordKeyOutcome(result, rc, pol, failing, cr, true)
				if result.Blocked || len(result.Triggered) != 1 {
					t.Fatalf("result = %+v, want one logged trigger", result)
				}
				if tg := result.Triggered[0]; tg.Action != ActionLog || tg.Outcome != "logged" || tg.Mode != "monitor" {
					t.Fatalf("trigger = %+v, want a monitor log", tg)
				}
			})
		}
	}
}
