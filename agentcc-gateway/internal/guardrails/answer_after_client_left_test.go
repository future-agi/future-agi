package guardrails

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// leaverCheck is a check on the answer during which the client leaves.
type leaverCheck struct {
	leave context.CancelFunc
	masks bool
}

func (*leaverCheck) Name() string         { return "leaver" }
func (*leaverCheck) Stage() Stage         { return StagePost }
func (c *leaverCheck) MutatesInput() bool { return c.masks }
func (c *leaverCheck) Check(ctx context.Context, input *CheckInput) *CheckResult {
	c.leave()
	select {
	case <-ctx.Done():
		return &CheckResult{Err: ctx.Err()}
	case <-time.After(20 * time.Millisecond):
	}
	if c.masks {
		input.Response.Choices[0].Message.Content = json.RawMessage(`"my number is ***"`)
	}
	return &CheckResult{Score: 1, Message: "found"}
}

// answerSeen records the answer that a plugin after the checks gets.
type answerSeen struct {
	name    string
	publish bool
	ran     bool
	answer  string
}

func (a *answerSeen) Name() string         { return a.name }
func (*answerSeen) Priority() int          { return 900 }
func (a *answerSeen) IsPostCommit() bool   { return a.publish }
func (a *answerSeen) IsPostParallel() bool { return !a.publish }
func (*answerSeen) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (a *answerSeen) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	a.ran = true
	if rc.Response != nil {
		raw, _ := json.Marshal(rc.Response.Choices)
		a.answer = string(raw)
	}
	return pipeline.ResultContinue()
}

// A client that leaves while a check reads the answer does not make the check
// pass: the answer that is logged, and the one that a cache would serve, is
// what the check left of it. fail_open changes nothing, as the check does not
// fail.
func TestAnswerChecksRunToTheirEndWhenTheClientLeaves(t *testing.T) {
	const number = "123-45-6789"
	for _, tc := range []struct {
		name, by string
		masks    bool
	}{
		{"an organization's check blocks", "org", false},
		{"an organization's check masks", "org", true},
		{"a key policy blocks", "key", false},
		{"a rule blocks", "rule", false},
	} {
		for _, failOpen := range []bool{false, true} {
			t.Run(tc.name+map[bool]string{true: ", fail_open"}[failOpen], func(t *testing.T) {
				ctx, leave := context.WithCancel(context.Background())
				defer leave()
				check := &leaverCheck{leave: leave, masks: tc.masks}
				action := "block"
				if tc.masks {
					action = "log"
				}
				cfg := &tenant.GuardrailConfig{FailOpen: &failOpen, TimeoutMs: 5000}
				checks := map[string]*tenant.GuardrailCheck{"leaver": {Enabled: true, Action: action, ConfidenceThreshold: 0.5}}
				var engine *Engine
				switch tc.by {
				case "org":
					cfg.Checks = checks
				case "key":
					cfg.KeyPolicies = []*tenant.KeyGuardrailPolicy{{ID: "p", Name: "P", Mode: "enforce", KeyIDs: []string{"key-a"}, Checks: checks}}
				case "rule":
					engine = NewEngine(config.GuardrailsConfig{Enabled: true, FailOpen: failOpen, DefaultTimeout: 5 * time.Second, Rules: []config.GuardrailRuleConfig{
						{Name: "leaver", Stage: "post", Mode: "sync", Action: "block", Threshold: 0.5}}}, map[string]Guardrail{"leaver": check})
				}
				store := tenant.NewStore()
				store.Set("org", &tenant.OrgConfig{Guardrails: cfg})
				plugin := NewPlugin(engine, map[string]Guardrail{"leaver": check}, nil, nil, store)
				stored, logged := &answerSeen{name: "store", publish: true}, &answerSeen{name: "log"}
				rc := keyTestContext("key-a")
				defer rc.Release()
				err := pipeline.NewEngine(plugin, stored, logged).Process(ctx, rc, func(context.Context, *models.RequestContext) error {
					rc.Response = &models.ChatCompletionResponse{Model: "m", Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: json.RawMessage(`"my number is ` + number + `"`)}}}}
					rc.Inspection.Complete(models.InspectionOutput, inspectionPayload(rc, StagePost))
					return nil
				})
				if ctx.Err() == nil {
					t.Fatal("the check did not run")
				}
				if !logged.ran || strings.Contains(logged.answer, number) || strings.Contains(stored.answer, number) {
					t.Errorf("logged %q, stored %q, want neither to hold the number", logged.answer, stored.answer)
				}
				if tc.masks {
					if err != nil || !strings.Contains(stored.answer, "***") || !strings.Contains(logged.answer, "***") {
						t.Errorf("error %v, stored %q, logged %q, want the masked answer in both", err, stored.answer, logged.answer)
					}
				} else if err == nil || stored.ran {
					t.Errorf("error %v, stored %v, want the answer refused and not stored", err, stored.ran)
				}
			})
		}
	}
}

// The request's deadline still ends a check: it fails, and fail_open decides.
func TestAnswerChecksEndWithTheRequestsDeadline(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), time.Hour)
	want, _ := ctx.Deadline()
	cancel()
	own, stop := answerContext(ctx)
	defer stop()
	if got, ok := own.Deadline(); !ok || !got.Equal(want) || own.Err() != nil {
		t.Errorf("deadline %v %v, error %v, want %v and none", got, ok, own.Err(), want)
	}
}
