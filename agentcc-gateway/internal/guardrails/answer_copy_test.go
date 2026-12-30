package guardrails_test

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/testutil/allocated"
)

type passingRule struct{}

func (passingRule) Name() string            { return "passing" }
func (passingRule) Stage() guardrails.Stage { return guardrails.StagePost }
func (passingRule) Check(context.Context, *guardrails.CheckInput) *guardrails.CheckResult {
	return &guardrails.CheckResult{Pass: true}
}

// An answer is copied for the rules of the config file only when they need the copy.
func TestAnAnswerIsCopiedOnlyForTheRulesThatNeedIt(t *testing.T) {
	content, _ := json.Marshal(strings.Repeat("a large answer ", 1<<16))
	rules := guardrails.NewEngine(config.GuardrailsConfig{Enabled: true, DefaultTimeout: time.Second,
		Rules: []config.GuardrailRuleConfig{{Name: "passing", Stage: "post", Mode: "sync", Action: "block", Threshold: 0.5}}},
		map[string]guardrails.Guardrail{"passing": passingRule{}})
	for _, tc := range []struct {
		name           string
		engine         *guardrails.Engine
		stream, copied bool
	}{
		{name: "no rule"},
		{name: "no rule, streamed", stream: true},
		{name: "a rule", engine: rules},
		{name: "a rule, streamed", engine: rules, stream: true, copied: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			plugin := guardrails.NewPlugin(tc.engine, nil, nil, nil, nil)
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.IsStream = tc.stream
			rc.Request = &models.ChatCompletionRequest{Model: "gpt-4o"}
			rc.Response = &models.ChatCompletionResponse{Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: content}}}}
			perByte := allocated.PerByte(len(content), func() {
				if result := plugin.ProcessResponse(t.Context(), rc); result.Error != nil {
					t.Fatal(result.Error)
				}
			})
			if copied := perByte > 0.5; copied != tc.copied {
				t.Errorf("%.2f bytes for each byte of the answer, copied %t, want %t", perByte, copied, tc.copied)
			}
		})
	}
}
