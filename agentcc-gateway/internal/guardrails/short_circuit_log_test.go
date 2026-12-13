package guardrails

import (
	"context"
	"encoding/json"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A parallel check still running when another check blocks is cancelled, not
// timed out, and its log line says so.
func TestParallelSiblingCancelledAfterShortCircuitIsNotLoggedAsTimeout(t *testing.T) {
	logs := &guardrailLogBuffer{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(logs, nil)))
	defer slog.SetDefault(prev)

	blocker := &mockGuardrail{name: "a-block", stage: StagePre, result: &CheckResult{Pass: false, Score: 1, Message: "blocked"}}
	sibling := &mockGuardrail{name: "b-slow", stage: StagePre, delay: time.Minute, result: &CheckResult{Pass: true}}
	store := tenant.NewStore()
	store.Set("synthetic-org", &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{
		PipelineMode: "parallel",
		TimeoutMs:    60_000, // far beyond the test, so no real deadline fires
		Checks: map[string]*tenant.GuardrailCheck{
			"a-block": {Enabled: true, Action: "block", ConfidenceThreshold: 0.5},
			"b-slow":  {Enabled: true, Action: "block", ConfidenceThreshold: 0.5},
		},
	}})
	p := NewPlugin(nil, map[string]Guardrail{"a-block": blocker, "b-slow": sibling}, nil, nil, store)

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Metadata["org_id"] = "synthetic-org"
	rc.Request = &models.ChatCompletionRequest{Model: "synthetic-model", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"synthetic text"`)}}}
	if res := p.ProcessRequest(context.Background(), rc); res.Action != pipeline.ShortCircuit {
		t.Fatalf("expected the blocking check to short-circuit, got %+v", res)
	}

	// The sibling logs from its own goroutine once the cancellation reaches it.
	const cancelled = `msg="dynamic guardrail cancelled after short-circuit"`
	for deadline := time.Now().Add(5 * time.Second); !strings.Contains(logs.String(), cancelled); time.Sleep(10 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatalf("no cancelled log line for the sibling:\n%s", logs.String())
		}
	}
	out := logs.String()
	if !strings.Contains(out, "guardrail=b-slow") {
		t.Errorf("cancelled log line does not name the sibling:\n%s", out)
	}
	if strings.Contains(out, "timed out") {
		t.Errorf("a cancelled sibling was logged as timed out:\n%s", out)
	}
}

// A check that runs past its own deadline is still logged as timed out.
func TestDynamicGuardrailTimeoutStillLoggedAsTimedOut(t *testing.T) {
	logs := &guardrailLogBuffer{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(logs, nil)))
	defer slog.SetDefault(prev)

	slow := &mockGuardrail{name: "slow", stage: StagePre, delay: time.Minute, result: &CheckResult{Pass: true}}
	input := &CheckInput{Request: &models.ChatCompletionRequest{Model: "synthetic-model"}, Metadata: map[string]string{}}
	cr := (&GuardrailPlugin{}).runGuardrailSafe(context.Background(), slow, input, 20*time.Millisecond, false)
	if cr == nil || cr.Err == nil || !strings.Contains(cr.Message, "guardrail_unavailable") {
		t.Fatalf("timed-out check = %+v, want an unavailable failure", cr)
	}

	out := logs.String()
	if !strings.Contains(out, `msg="dynamic guardrail timed out"`) {
		t.Errorf("no timed out log line:\n%s", out)
	}
	if strings.Contains(out, "cancelled after short-circuit") {
		t.Errorf("a real timeout was logged as a short-circuit cancellation:\n%s", out)
	}
}
