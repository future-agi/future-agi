package guardrails

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type stubFailureMode int

const (
	stubFailError stubFailureMode = iota
	stubFailTimeout
	stubFailPanic
)

type stubMutatingCheck struct {
	name            string
	mutates         bool
	mode            stubFailureMode
	mutateBeforeErr bool
	calls           atomic.Int32
}

func (s *stubMutatingCheck) Name() string       { return s.name }
func (s *stubMutatingCheck) Stage() Stage       { return StagePre }
func (s *stubMutatingCheck) MutatesInput() bool { return s.mutates }

// stubRewritingCheck is a stubMutatingCheck that is also a request rewriter,
// as pii-detection is: on the request the static engine runs it on a copy
// (isolate) and refuses a rewrite that did not finish.
type stubRewritingCheck struct{ *stubMutatingCheck }

func (s stubRewritingCheck) RewritesRequest() bool { return s.mutates }

func (s *stubMutatingCheck) Check(ctx context.Context, input *CheckInput) *CheckResult {
	s.calls.Add(1)
	if s.mutateBeforeErr && input != nil && input.Request != nil && len(input.Request.Messages) > 0 {
		input.Request.Messages[0].Content = json.RawMessage(`"partial-rewrite"`)
	}
	switch s.mode {
	case stubFailTimeout:
		<-ctx.Done()
		return &CheckResult{Pass: true}
	case stubFailPanic:
		panic("synthetic check failure")
	default:
		return &CheckResult{Pass: false, Err: errors.New("backend check failed")}
	}
}

func TestRemediatorFailurePolicyMatrixOrgAndKeyPolicy(t *testing.T) {
	modes := []struct {
		name string
		mode stubFailureMode
	}{
		{"error", stubFailError},
		{"timeout", stubFailTimeout},
		{"panic", stubFailPanic},
	}
	actions := []string{"warn", "log", "block"}
	pipelines := []string{"sequential", "parallel"}

	for _, scope := range []string{"org", "key_policy"} {
		for _, pipelineMode := range pipelines {
			for _, fm := range modes {
				for _, action := range actions {
					for _, failOpen := range []bool{false, true} {
						tcName := scope + "/" + pipelineMode + "/" + fm.name + "/" + action + "/fail_open=" + map[bool]string{false: "false", true: "true"}[failOpen]
						t.Run(tcName, func(t *testing.T) {
							remediator := &stubMutatingCheck{
								name:            "content-rewriter",
								mutates:         true,
								mode:            fm.mode,
								mutateBeforeErr: true,
							}
							sibling := &stubMutatingCheck{
								name:    "sibling-observer",
								mutates: false,
								mode:    stubFailError,
							}

							var cfg *tenant.GuardrailConfig
							if scope == "org" {
								cfg = &tenant.GuardrailConfig{
									FailOpen:     ptr(failOpen),
									PipelineMode: pipelineMode,
									TimeoutMs:    30,
									Checks: map[string]*tenant.GuardrailCheck{
										"content-rewriter": {Enabled: true, Action: action, ConfidenceThreshold: 0.5},
										"sibling-observer": {Enabled: true, Action: "log", ConfidenceThreshold: 0.5},
									},
								}
							} else {
								cfg = &tenant.GuardrailConfig{
									FailOpen:     ptr(failOpen),
									PipelineMode: pipelineMode,
									TimeoutMs:    30,
									KeyPolicies: []*tenant.KeyGuardrailPolicy{
										{
											ID:     "pol-1",
											Name:   "key-redaction-policy",
											Mode:   "enforce",
											KeyIDs: []string{"key-a"},
											Checks: map[string]*tenant.GuardrailCheck{
												"content-rewriter": {Enabled: true, Action: action, ConfidenceThreshold: 0.5},
												"sibling-observer": {Enabled: true, Action: "log", ConfidenceThreshold: 0.5},
											},
										},
									},
								}
							}

							p := keyTestPlugin(cfg, map[string]Guardrail{
								"content-rewriter": remediator,
								"sibling-observer": sibling,
							})
							rc := keyTestContext("key-a")
							rc.Request.Messages[0].Content = json.RawMessage(`"sensitive-input-value"`)
							completeKeyTestContext(rc)

							res := p.ProcessRequest(context.Background(), rc)

							// Partial edits must not remain on the live request on failure.
							if got := string(rc.Request.Messages[0].Content); got != `"sensitive-input-value"` {
								t.Fatalf("live request content mutated after check failure: got %s", got)
							}

							if !failOpen {
								if res.Action != pipeline.ShortCircuit || res.Error == nil {
									t.Fatalf("expected fail-closed block for failing content-rewriting check (action=%s), got action=%v err=%v", action, res.Action, res.Error)
								}
								if !strings.Contains(res.Error.Message, "guardrail_unavailable") {
									t.Fatalf("expected guardrail_unavailable message, got %q", res.Error.Message)
								}
								if strings.Contains(res.Error.Message, "sensitive-input-value") {
									t.Fatalf("error message must not echo request content: %q", res.Error.Message)
								}
								if sibling.calls.Load() != 0 {
									t.Fatalf("sibling check must not receive unredacted input after remediator failure: calls=%d", sibling.calls.Load())
								}
							} else {
								if res.Action != pipeline.Continue {
									t.Fatalf("expected fail-open continue, got action=%v err=%v", res.Action, res.Error)
								}
							}
						})
					}
				}
			}
		}
	}
}

func TestInspectionOnlyWarnAndLogContinueOnFailure(t *testing.T) {
	for _, action := range []string{"warn", "log"} {
		t.Run(action, func(t *testing.T) {
			inspector := &stubMutatingCheck{
				name:    "detect-only",
				mutates: false,
				mode:    stubFailError,
			}
			cfg := &tenant.GuardrailConfig{
				FailOpen:     ptr(false),
				PipelineMode: "sequential",
				TimeoutMs:    30,
				Checks: map[string]*tenant.GuardrailCheck{
					"detect-only": {Enabled: true, Action: action, ConfidenceThreshold: 0.5},
				},
			}
			p := keyTestPlugin(cfg, map[string]Guardrail{"detect-only": inspector})
			rc := keyTestContext("key-a")
			res := p.ProcessRequest(context.Background(), rc)
			if res.Action != pipeline.Continue {
				t.Fatalf("inspection-only %s check should continue on error, got action=%v err=%v", action, res.Action, res.Error)
			}
		})
	}
}

func TestKeyPolicyMonitorModeDoesNotBlockOnRemediatorFailure(t *testing.T) {
	remediator := &stubMutatingCheck{
		name:            "content-rewriter",
		mutates:         true,
		mode:            stubFailError,
		mutateBeforeErr: true,
	}
	cfg := &tenant.GuardrailConfig{
		FailOpen:     ptr(false),
		PipelineMode: "sequential",
		TimeoutMs:    30,
		KeyPolicies: []*tenant.KeyGuardrailPolicy{
			{
				ID:     "pol-mon",
				Name:   "monitor-policy",
				Mode:   "monitor",
				KeyIDs: []string{"key-a"},
				Checks: map[string]*tenant.GuardrailCheck{
					"content-rewriter": {Enabled: true, Action: "warn", ConfidenceThreshold: 0.5},
				},
			},
		},
	}
	p := keyTestPlugin(cfg, map[string]Guardrail{"content-rewriter": remediator})
	rc := keyTestContext("key-a")
	res := p.ProcessRequest(context.Background(), rc)
	if res.Action != pipeline.Continue {
		t.Fatalf("monitor policy must not block even when remediator fails, got action=%v err=%v", res.Action, res.Error)
	}
}

func TestStaticEngineRemediatorFailureBlocksAndPreservesInput(t *testing.T) {
	for _, failOpen := range []bool{false, true} {
		for _, fm := range []struct {
			name string
			mode stubFailureMode
		}{
			{"error", stubFailError},
			{"timeout", stubFailTimeout},
			{"panic", stubFailPanic},
		} {
			for _, action := range []string{"warn", "log", "block"} {
				t.Run(fm.name+"/"+action+"/fail_open="+map[bool]string{false: "false", true: "true"}[failOpen], func(t *testing.T) {
					rem := &stubMutatingCheck{
						name:            "static-rewriter",
						mutates:         true,
						mode:            fm.mode,
						mutateBeforeErr: true,
					}
					eng := NewEngine(config.GuardrailsConfig{
						Enabled:        true,
						FailOpen:       failOpen,
						DefaultTimeout: 30 * time.Millisecond,
						Rules: []config.GuardrailRuleConfig{
							{
								Name:      "static-rewriter",
								Stage:     "pre",
								Action:    action,
								Mode:      "sync",
								Threshold: 0.5,
							},
						},
					}, map[string]Guardrail{"static-rewriter": stubRewritingCheck{rem}})

					raw, _ := json.Marshal("original-static-input")
					input := &CheckInput{
						Request: &models.ChatCompletionRequest{
							Model:    "gpt-4o-mini",
							Messages: []models.Message{{Role: "user", Content: raw}},
						},
						Metadata: map[string]string{},
					}
					res := eng.RunPre(context.Background(), input, nil, policy.RequestPolicyNone)
					if got := string(input.Request.Messages[0].Content); got != `"original-static-input"` {
						t.Fatalf("static mutating check left partial rewrite on input: got %s", got)
					}
					// A request rewrite that did not finish is never applied, and
					// the request is refused whatever fail_open says (isolate,
					// refuseUnappliedRewrite).
					if !res.Blocked || res.Unapplied != "static-rewriter" {
						t.Fatalf("expected the unapplied rewrite to refuse the request, got %+v", res)
					}
				})
			}
		}
	}
}
