package guardrails

import (
	"context"
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestKeyPolicyRemediationReportsRedactedOnlyWhenWireRewritten(t *testing.T) {
	cases := []struct {
		name           string
		configure      func(rc *models.RequestContext)
		enforceOutcome string
		monitorOutcome string
		wantNote       bool
		wantBody       string
	}{
		{
			name: "projection_guardrail_request_with_live_request",
			configure: func(rc *models.RequestContext) {
				rc.GuardrailRequest = &models.ChatCompletionRequest{
					Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"secret"`)}},
				}
			},
			enforceOutcome: "logged",
			monitorOutcome: "logged",
			wantNote:       true,
			wantBody:       `"secret"`,
		},
		{
			name: "projection_selected_guardrail_request_with_live_request",
			configure: func(rc *models.RequestContext) {
				rc.SetSelectedGuardrailRequest(&models.ChatCompletionRequest{
					Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"secret"`)}},
				})
			},
			enforceOutcome: "logged",
			monitorOutcome: "logged",
			wantNote:       true,
			wantBody:       `"secret"`,
		},
		{
			name: "native_completions_inspection_only",
			configure: func(rc *models.RequestContext) {
				rc.GuardrailInspectionOnly = true
			},
			enforceOutcome: "logged",
			monitorOutcome: "logged",
			wantNote:       true,
			wantBody:       `"secret"`,
		},
		{
			name: "native_pass_through_nil_request",
			configure: func(rc *models.RequestContext) {
				rc.Request = nil
				rc.GuardrailRequest = &models.ChatCompletionRequest{
					Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"secret"`)}},
				}
			},
			enforceOutcome: "logged",
			monitorOutcome: "logged",
			wantNote:       true,
		},
		{
			name:           "direct_wire_backed_chat_request",
			configure:      func(rc *models.RequestContext) {},
			enforceOutcome: "redacted",
			monitorOutcome: "would_redact",
			wantNote:       false,
			wantBody:       `"rewritten"`,
		},
	}

	for _, tc := range cases {
		for _, mode := range []string{"enforce", "monitor"} {
			t.Run(tc.name+"/"+mode, func(t *testing.T) {
				g := &keyTestCheck{name: "pii", mutate: true}
				p := keyTestPlugin(
					&tenant.GuardrailConfig{
						KeyPolicies: []*tenant.KeyGuardrailPolicy{
							keyTestPolicy("pol", mode, "log", true),
						},
					},
					map[string]Guardrail{"pii": g},
				)
				rc := keyTestContext("key-a")
				defer rc.Release()
				tc.configure(rc)
				completeKeyTestContext(rc)

				res := p.ProcessRequest(context.Background(), rc)
				if res.Action != pipeline.Continue {
					t.Fatalf("unexpected action: %+v", res)
				}
				if len(rc.GuardrailResults) != 1 {
					t.Fatalf("got %d results, want 1: %+v", len(rc.GuardrailResults), rc.GuardrailResults)
				}
				got := rc.GuardrailResults[0]
				wantOutcome := tc.enforceOutcome
				if mode == "monitor" {
					wantOutcome = tc.monitorOutcome
				}
				if got.Outcome != wantOutcome {
					t.Fatalf("outcome=%q, want %q (result=%+v)", got.Outcome, wantOutcome, got)
				}
				hasNote := strings.Contains(got.Message, passThroughNote)
				if hasNote != tc.wantNote {
					t.Fatalf("message=%q hasNote=%v, want %v", got.Message, hasNote, tc.wantNote)
				}
				if rc.Request != nil {
					wantBody := tc.wantBody
					if mode == "monitor" {
						wantBody = `"secret"`
					}
					if body := string(rc.Request.Messages[0].Content); body != wantBody {
						t.Fatalf("upstream request body=%s, want %s", body, wantBody)
					}
				}
				if rc.GuardrailRequest != nil {
					if body := string(rc.GuardrailRequest.Messages[0].Content); body != `"secret"` {
						t.Fatalf("projection body mutated: %s", body)
					}
				}
				if rc.SelectedGuardrailRequest() != nil {
					if body := string(rc.SelectedGuardrailRequest().Messages[0].Content); body != `"secret"` {
						t.Fatalf("selected projection body mutated: %s", body)
					}
				}
			})
		}
	}
}
