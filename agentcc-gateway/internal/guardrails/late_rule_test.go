package guardrails

import (
	"context"
	"encoding/json"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// lateRule reads the answer when the test lets it, after its time limit.
type lateRule struct {
	goOn chan struct{}
	read chan string
}

func (lateRule) Name() string { return "late" }
func (lateRule) Stage() Stage { return StagePost }
func (r lateRule) Check(_ context.Context, in *CheckInput) *CheckResult {
	<-r.goOn
	message := in.Response.Choices[0].Message
	r.read <- string(message.Content) + " " + message.Audio.Transcript
	return &CheckResult{Pass: true}
}

// A rule that runs longer than its limit reads the answer that it was given, whatever takes
// the place of a choice, a text or a transcript after that.
func TestALateRuleReadsTheAnswerItWasGiven(t *testing.T) {
	rule := lateRule{make(chan struct{}), make(chan string, 1)}
	engine := NewEngine(config.GuardrailsConfig{Enabled: true, FailOpen: true,
		Rules: []config.GuardrailRuleConfig{{Name: "late", Stage: "post", Mode: "sync", Action: "block", Timeout: 20 * time.Millisecond}}},
		map[string]Guardrail{"late": rule})
	resp := &models.ChatCompletionResponse{Choices: []models.Choice{{Message: models.Message{Role: "assistant",
		Content: json.RawMessage(`"given"`), Audio: &models.MessageAudio{Data: "sound", Transcript: "said"}}}}}
	view := newAnswerView(resp)
	engine.RunPost(t.Context(), &CheckInput{Response: view.resp}, nil, policy.RequestPolicyNone)

	view.resp.Choices[0].Message.Content = json.RawMessage(`"other"`)
	view.resp.Choices[1].Message.Content = json.RawMessage(`"***"`)
	writeBackAnswerView(view)
	close(rule.goOn)
	if got := <-rule.read; got != `"given" said` {
		t.Errorf("the late rule reads %s", got)
	}
	if m := resp.Choices[0].Message; string(m.Content) != `"other"` || m.Audio.Transcript != "***" || m.Audio.Data != "" {
		t.Errorf("the answer is %s with the audio %+v", m.Content, m.Audio)
	}
}
