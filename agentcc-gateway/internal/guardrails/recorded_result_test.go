package guardrails

import (
	"context"
	"errors"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A result of a check that did not read every place is recorded, whatever it
// found and whatever the threshold, and its count and score stay.
func TestRecordedResult(t *testing.T) {
	const more = "; " + unreadMessage
	hit := func() *CheckResult { return &CheckResult{Score: 1, Message: "found"} }
	place := func(score float64) *CheckResult { return &CheckResult{Score: score, Message: "place"} }
	for name, tc := range map[string]struct {
		cr        *CheckResult
		action    Action
		threshold float64
		message   string // not recorded when empty
		score     float64
		want      Action
	}{
		"a match":                        {hit(), ActionRedact, 0.5, "found", 1, ActionRedact},
		"a match, unread":                {&CheckResult{Score: 1, Message: "found", Unread: true}, ActionWarn, 0.5, "found" + more, 1, ActionWarn},
		"a match and a place":            {&CheckResult{Score: 1, Message: "found", Places: place(1)}, ActionWarn, 0.5, "found; place", 1, ActionWarn},
		"both, unread":                   {&CheckResult{Score: 0.7, Message: "found", Places: place(1), Unread: true}, ActionWarn, 0.5, "found; place" + more, 0.7, ActionWarn},
		"a place under the threshold":    {&CheckResult{Score: 1, Message: "found", Places: place(0.5)}, ActionWarn, 0.5, "found", 1, ActionWarn},
		"a match under the threshold":    {&CheckResult{Score: 0.5, Message: "found", Places: place(1)}, ActionRedact, 0.5, "place", 1, ActionRedact},
		"both under the threshold":       {&CheckResult{Score: 0.5, Message: "found", Places: place(0.5)}, ActionRedact, 0.5, "", 0, 0},
		"nothing found, unread":          {&CheckResult{Pass: true, Unread: true}, ActionRedact, 0.5, unreadMessage, 0, ActionLog},
		"under the threshold, unread":    {&CheckResult{Score: 0.2, Message: "found", Unread: true}, ActionRedact, 0.5, unreadMessage, 0, ActionLog},
		"the highest threshold, unread":  {&CheckResult{Pass: true, Unread: true}, ActionRedact, 1, unreadMessage, 0, ActionLog},
		"block, a match":                 {&CheckResult{Score: 1, Message: "found", Unread: true, Places: place(1)}, ActionBlock, 0.5, "found", 1, ActionBlock},
		"block, a place":                 {&CheckResult{Pass: true, Places: place(1)}, ActionBlock, 0.5, "place", 1, ActionLog},
		"block, a place, unread":         {&CheckResult{Pass: true, Unread: true, Places: place(1)}, ActionBlock, 0.5, "place" + more, 1, ActionLog},
		"block, nothing found, unread":   {&CheckResult{Pass: true, Unread: true}, ActionBlock, 0.5, unreadMessage, 0, ActionLog},
		"a failure keeps its own record": {&CheckResult{Score: 1, Message: "unavailable", Err: errors.New("x"), Unread: true}, ActionBlock, 0.5, "unavailable", 1, ActionBlock},
	} {
		got, action := recordedResult("c", tc.cr, tc.action, tc.threshold)
		if tc.message == "" {
			if shouldTrigger(got, tc.threshold) {
				t.Errorf("%s: recorded as %q", name, got.Message)
			}
			continue
		}
		if got.Message != tc.message || got.Score != tc.score || action != tc.want || !shouldTrigger(got, tc.threshold) {
			t.Errorf("%s: %q, score %v, action %v, want %q, %v, %v, recorded", name, got.Message, got.Score, action, tc.message, tc.score, tc.want)
		}
	}
}

// A rule that runs beside the request logs what it found outside the messages.
func TestAsyncRule_LogsAPlaceOutsideTheMessages(t *testing.T) {
	logs := &guardrailLogBuffer{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(logs, nil)))
	defer slog.SetDefault(prev)

	found := &CheckResult{Pass: true, Places: &CheckResult{Score: 1, Message: "a place"}}
	engine := NewEngine(config.GuardrailsConfig{Enabled: true, DefaultTimeout: time.Second,
		Rules: []config.GuardrailRuleConfig{{Name: "c", Stage: "pre", Mode: "async", Action: "log", Threshold: 0.5}},
	}, map[string]Guardrail{"c": &mockGuardrail{name: "c", stage: StagePre, result: found}})
	engine.RunPre(context.Background(), &CheckInput{Request: &models.ChatCompletionRequest{Model: "m"}, Metadata: map[string]string{}}, nil, policy.RequestPolicyNone)
	for deadline := time.Now().Add(5 * time.Second); !strings.Contains(logs.String(), "a place"); time.Sleep(time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatalf("the log does not name the place: %s", logs.String())
		}
	}
}
