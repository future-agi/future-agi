package guardrails

import (
	"context"
	"encoding/json"
	"errors"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// toolsReader rewrites the messages and hands them over, and does not come back
// from the tools, which it rewrites too, until it is let go.
type toolsReader struct{ handedOver, letGo, done chan struct{} }

func (toolsReader) Name() string       { return "secret-detection" }
func (toolsReader) Stage() Stage       { return StagePre }
func (toolsReader) MutatesInput() bool { return false } // the action redact does
func (g toolsReader) Check(_ context.Context, in *CheckInput) *CheckResult {
	defer close(g.done)
	in.Request.Messages[0].Content = json.RawMessage(`"my ***"`)
	in.Settled(&CheckResult{Score: 1, Message: "found", Unread: true})
	close(g.handedOver)
	<-g.letGo
	for i := range in.Request.Tools {
		in.Request.Tools[i].Function.Description = "use " + string(in.Request.Messages[0].Content)
	}
	return &CheckResult{Pass: true}
}

// The messages that a check handed over are used when its time limit ends, and
// not when the client left or the server stops. The check goes on beside the
// request, whose tools stay as they were.
func TestSettledMessages(t *testing.T) {
	const text, masked = `"my secret"`, `"my ***"`
	input := func() *CheckInput {
		return &CheckInput{Action: ActionRedact, Request: &models.ChatCompletionRequest{
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(text)}},
			Tools:    []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "f", Description: "use secret"}}},
		}}
	}
	engine := NewEngine(config.GuardrailsConfig{}, nil)
	for runner, run := range map[string]func(context.Context, Guardrail, *CheckInput, time.Duration) *CheckResult{
		"rule": func(ctx context.Context, g Guardrail, in *CheckInput, limit time.Duration) *CheckResult {
			cr, _ := engine.runSync(ctx, resolvedRule{guardrail: g, action: ActionRedact, timeout: limit}, ActionRedact, 0, in, true)
			return cr
		},
		"organization": func(ctx context.Context, g Guardrail, in *CheckInput, limit time.Duration) *CheckResult {
			c := orgCheck{g: g, check: &tenant.GuardrailCheck{Action: "redact", ConfidenceThreshold: 0.5}}
			return (&GuardrailPlugin{}).runOrgCheckForRule(ctx, c, in, limit, false)
		},
	} {
		for _, tc := range []struct {
			name  string
			limit time.Duration
			cause error // of the end of the request's context
			want  string
		}{
			{"the time limit ends", 50 * time.Millisecond, nil, masked},
			{"the client leaves", time.Minute, context.Canceled, text},
			{"the server stops", time.Minute, models.ErrServerShutdown, text},
		} {
			t.Run(runner+", "+tc.name, func(t *testing.T) {
				ctx, end := context.WithCancelCause(context.Background())
				defer end(nil)
				g := toolsReader{make(chan struct{}), make(chan struct{}), make(chan struct{})}
				if tc.cause != nil {
					go func() { <-g.handedOver; end(tc.cause) }()
				}
				in := input()
				cr := run(ctx, g, in, tc.limit)
				close(g.letGo)
				if got := string(in.Request.Messages[0].Content); got != tc.want {
					t.Errorf("message %s, want %s", got, tc.want)
				}
				if used := tc.want == masked; cr.Unread != used || cr.InputRewritten != used || used && cr.Err != nil {
					t.Errorf("unread %v, rewritten %v, error %v", cr.Unread, cr.InputRewritten, cr.Err)
				}
				if left := errors.Is(cr.Err, context.Canceled); tc.cause == models.ErrServerShutdown && !left {
					t.Errorf("error %v, want that the check is unavailable", cr.Err)
				}
				in.Request.Messages[0].Content = json.RawMessage(`"changed"`)
				<-g.done
				if got := in.Request.Tools[0].Function.Description; got != "use secret" {
					t.Errorf("description %q", got)
				}
			})
		}
	}
}
