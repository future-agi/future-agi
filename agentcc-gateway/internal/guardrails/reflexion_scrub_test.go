package guardrails

import (
	"context"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

// When response repair ends in an error that has nothing to do with the
// response (here an upstream 503 on the retry), the pre-stage warning about
// the caller's own request must survive as it was. Only response-stage
// results are scrubbed, because they can quote the withheld candidate.
func TestRepairFailureKeepsPreStageWarnings(t *testing.T) {
	registry := map[string]Guardrail{
		"input": &callbackGuardrail{name: "input", check: func(*CheckInput) *CheckResult {
			return &CheckResult{Pass: false, Score: 1, Message: "prompt mentions a vendor"}
		}},
		"output": &responseWordCheck{name: "output", word: "bad", stage: StagePost},
	}
	engine := NewEngine(config.GuardrailsConfig{DefaultTimeout: time.Second, Rules: []config.GuardrailRuleConfig{
		{Name: "input", Stage: "pre", Action: "warn"},
		{Name: "output", Stage: "post", Action: "block", Config: map[string]interface{}{"on_block": "reflect"}},
	}}, registry)
	pipe := pipeline.NewEngine(NewPlugin(engine, registry, nil, nil, nil))
	rc := reflectionRC()
	defer rc.Release()
	calls := 0
	err := pipe.Process(context.Background(), rc, func(_ context.Context, rc *models.RequestContext) error {
		calls++
		if calls == 1 {
			rc.Response = reflectionResponse("bad private candidate")
			return nil
		}
		return models.ErrUpstreamProvider(503, "upstream unavailable")
	})
	if err == nil || calls != 2 {
		t.Fatalf("calls=%d err=%v, want the retry's upstream error", calls, err)
	}
	if got := rc.Metadata["guardrail_warnings"]; got == "" || got == "response check failed" {
		t.Fatalf("pre-stage warning lost: guardrail_warnings=%q", got)
	}
	if len(rc.GuardrailResults) == 0 || rc.GuardrailResults[0].Name != "input" || rc.GuardrailResults[0].Message != "prompt mentions a vendor" {
		t.Fatalf("pre-stage result rewritten: %+v", rc.GuardrailResults)
	}
	for _, r := range rc.GuardrailResults[1:] {
		if r.Message != "response check failed" {
			t.Fatalf("response-stage result not scrubbed: %+v", r)
		}
	}
}
