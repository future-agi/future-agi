package server

import (
	"context"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/scheduled"
)

type scheduledBlock struct{ stage guardrails.Stage }

func (g scheduledBlock) Name() string            { return "scheduled-test-policy" }
func (g scheduledBlock) Stage() guardrails.Stage { return g.stage }
func (g scheduledBlock) Check(context.Context, *guardrails.CheckInput) *guardrails.CheckResult {
	return &guardrails.CheckResult{Pass: false, Score: 1}
}

func TestScheduledPolicyRefusalIsTerminal(t *testing.T) {
	for name, stage := range map[string]guardrails.Stage{"pre": guardrails.StagePre, "post": guardrails.StagePost} {
		t.Run(name, func(t *testing.T) {
			check := scheduledBlock{stage}
			checks := map[string]guardrails.Guardrail{check.Name(): check}
			ge := guardrails.NewEngine(config.GuardrailsConfig{Enabled: true, DefaultTimeout: time.Second, Rules: []config.GuardrailRuleConfig{
				{Name: check.Name(), Stage: name, Mode: "sync", Action: "block", Threshold: .5},
			}}, checks)
			f := newScheduledExecutionFixture(t, nil, guardrails.NewPlugin(ge, checks, nil, nil, nil))
			id := f.submit(t, scheduledCreator, time.Second)
			f.wait(t)
			job, err := f.srv.handlers.scheduledStore.Get(id)
			wantCalls := int32(0)
			if stage == guardrails.StagePost {
				wantCalls = 1
			}
			if err != nil || job.Status != scheduled.StatusFailed || job.Response != nil || job.Attempts != 1 || f.calls.Load() != wantCalls {
				t.Fatal("policy refusal released a result or did not stop after the first attempt")
			}
		})
	}
}

func TestKeyedScheduledJobRequiresAuthenticatedPipeline(t *testing.T) {
	f := newScheduledExecutionFixture(t, nil)
	id := f.submit(t, scheduledCreator, time.Hour)
	job, err := f.srv.handlers.scheduledStore.Get(id)
	if err != nil {
		t.Fatal(err)
	}
	f.srv.handlers.engine = pipeline.NewEngine(f.observer)
	if _, err := f.srv.executeScheduled(job); err != scheduled.ErrNotAuthorized || f.calls.Load() != 0 {
		t.Fatal("keyed job dispatched without the key gate")
	}
}
