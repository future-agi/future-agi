package guardrails

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

type passCheck struct{ name string }

func (g passCheck) Name() string                                    { return g.name }
func (g passCheck) Stage() Stage                                    { return StagePre }
func (g passCheck) Check(context.Context, *CheckInput) *CheckResult { return &CheckResult{Pass: true} }

// BenchmarkSyncChecksLargePrompt measures the per-request cost of running N
// synchronous pre-stage checks that do no work themselves, so the result is
// the engine's own overhead: snapshotting the input for each check, the
// goroutine and the timeout. Review on PR 334 asked for 1 to 5 MB prompts
// with 3 to 5 sync checks.
func BenchmarkSyncChecksLargePrompt(b *testing.B) {
	for _, mb := range []int{1, 5} {
		for _, n := range []int{3, 5} {
			b.Run(fmt.Sprintf("prompt=%dMB/checks=%d", mb, n), func(b *testing.B) {
				registry := map[string]Guardrail{}
				var rules []config.GuardrailRuleConfig
				for i := 0; i < n; i++ {
					name := fmt.Sprintf("check-%d", i)
					registry[name] = passCheck{name: name}
					rules = append(rules, config.GuardrailRuleConfig{Name: name, Stage: "pre", Mode: "sync", Action: "block"})
				}
				engine := NewEngine(config.GuardrailsConfig{DefaultTimeout: 30 * time.Second, Rules: rules}, registry)
				content, _ := json.Marshal(strings.Repeat("lorem ipsum dolor sit amet ", mb<<20/27))
				input := &CheckInput{
					Request:  &models.ChatCompletionRequest{Model: "gpt-4o", Messages: []models.Message{{Role: "user", Content: content}}},
					Metadata: map[string]string{"org_id": "org"},
				}
				b.SetBytes(int64(len(content)))
				b.ReportAllocs()
				b.ResetTimer()
				for i := 0; i < b.N; i++ {
					if r := engine.RunPre(context.Background(), input, nil, policy.RequestPolicyNone); r.Blocked {
						b.Fatal("pass checks blocked")
					}
				}
			})
		}
	}
}
