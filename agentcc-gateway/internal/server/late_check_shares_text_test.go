package server

import (
	"bytes"
	"context"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/blocklist"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// lateCheck reads the text of the answer until the test lets it go, also after its time.
type lateCheck struct {
	release chan struct{}
	read    chan string // the text, or what it became
}

func (lateCheck) Name() string            { return "late" }
func (lateCheck) Stage() guardrails.Stage { return guardrails.StagePost }
func (c lateCheck) Check(_ context.Context, in *guardrails.CheckInput) *guardrails.CheckResult {
	first := bytes.Clone(in.Response.Choices[0].Message.Content)
	for {
		content := in.Response.Choices[0].Message.Content
		if !bytes.Equal(content, first) {
			c.read <- "changed: " + string(content)
			return &guardrails.CheckResult{Pass: true}
		}
		select {
		case <-c.release:
			c.read <- string(content)
			return &guardrails.CheckResult{Pass: true}
		default:
			time.Sleep(time.Millisecond)
		}
	}
}

// A check that goes on after its time limit, or beside the call, has the same text as the
// answer. That text stays as it is, also when another check puts a new one in its place and
// while the client and the log get the answer.
func TestALateCheckReadsTheSameTextToItsEnd(t *testing.T) {
	const word = "DROP"
	routes := append([]heldRoute{}, heldRoutes...)
	routes = append(routes, heldRoute{"responses, translated", "/v1/responses", strings.Replace(responsesBody(true), "gpt-4o", postBlockClaude, 1), openaiWire})
	for _, rt := range routes {
		whole := heldRoute{rt.name + ", whole", strings.Replace(rt.path, ":streamGenerateContent", ":generateContent", 1),
			strings.Replace(rt.body, `"stream":true`, `"stream":false`, 1), rt.format}
		for _, rt := range []heldRoute{rt, whole} {
			for _, way := range []string{"late rule", "rule beside the call", "late organization check"} {
				t.Run(rt.name+"/"+way, func(t *testing.T) {
					late := lateCheck{make(chan struct{}), make(chan string, 1)}
					words := map[string]any{"words": []any{word}, "remediation": "mask"}
					setup := postBlockSetup{failOpen: true, capture: true, checkTimeout: 300 * time.Millisecond, upstream: serveStreamedAnswer([]string{postBlockLeak}),
						checks: map[string]guardrails.Guardrail{"late": late, "keyword-blocklist": blocklist.New(words)}}
					mask := config.GuardrailRuleConfig{Name: "keyword-blocklist", Stage: "post", Mode: "sync", Action: "redact", Threshold: 0.1}
					rule := config.GuardrailRuleConfig{Name: "late", Stage: "post", Mode: "sync", Action: "block", Threshold: 0.1}
					switch way {
					case "late organization check":
						setup.orgChecks = map[string]*tenant.GuardrailCheck{"late": {Enabled: true, Action: "block", ConfidenceThreshold: 0.1}}
						setup.rules = []config.GuardrailRuleConfig{mask}
					case "rule beside the call":
						rule.Mode, rule.Action = "async", "log"
						fallthrough
					default:
						setup.rules = []config.GuardrailRuleConfig{rule, mask}
					}
					g := newPostBlockGateway(t, setup)
					code, body := g.do(t, rt.path, rt.body)
					if code != http.StatusOK || !strings.Contains(body, "to delete everything") {
						t.Errorf("answer %d: %s", code, body)
					}
					if logged := loggedAnswer(t, g.entry(t)); strings.Contains(logged, word) || !strings.Contains(logged, "to delete everything") {
						t.Errorf("the log has %q, want it masked", logged)
					}
					close(late.release)
					select {
					case got := <-late.read:
						if strings.HasPrefix(got, "changed: ") || way != "late organization check" && !strings.Contains(got, word) {
							t.Errorf("the late check read %s", got)
						}
					case <-time.After(10 * time.Second):
						t.Error("the late check did not run")
					}
				})
			}
		}
	}
}
