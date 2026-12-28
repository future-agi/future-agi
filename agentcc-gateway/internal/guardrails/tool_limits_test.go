package guardrails_test

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/mcpsec"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/secrets"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/toolperm"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A request whose tools have more members than a rule on tools reads is refused, whether or
// not a check that fails lets requests through. Plain functions have no limit.
func TestTheLimitOfARuleOnTools(t *testing.T) {
	list := func(entry string, n int, last string) string {
		var all strings.Builder
		for i := range n {
			fmt.Fprintf(&all, entry+",", i)
		}
		return "[" + all.String() + last + "]"
	}
	const (
		custom     = `{"type":"custom","custom":{"name":"f%d"}}`
		function   = `{"type":"function","function":{"name":"f%d"}}`
		old        = `{"name":"f%d"}`
		denied     = `{"type":"function","function":{"name":"delete_all"}}`
		limit      = "200000"
		deniedName = "delete_all"
	)
	for name, tc := range map[string]struct{ body, message string }{
		"custom tools":                     {`"tools":` + list(custom, 41_000, denied), limit},
		"custom tools, none denied":        {`"tools":` + list(custom, 41_000, `{"type":"custom","custom":{"name":"f"}}`), limit},
		"old functions":                    {`"functions":` + list(old, 100_001, `{"name":"delete_all"}`), limit},
		"a long list of custom tools":      {`"tools":` + list(custom, 10_000, denied), deniedName},
		"a long list, none denied":         {`"tools":` + list(custom, 10_000, `{"type":"custom","custom":{"name":"f"}}`), ""},
		"a long list of old functions":     {`"functions":` + list(old, 10_000, `{"name":"delete_all"}`), deniedName},
		"a very long list of functions":    {`"tools":` + list(function, 210_000, denied), deniedName},
		"very many functions, none denied": {`"tools":` + list(function, 210_000, `{"type":"function","function":{"name":"f"}}`), ""},
	} {
		req := &models.ChatCompletionRequest{}
		if err := json.Unmarshal([]byte(`{"model":"m","messages":[{"role":"user","content":"go"}],`+tc.body+`}`), req); err != nil {
			t.Fatal(name, err)
		}
		for _, check := range []guardrails.Guardrail{
			toolperm.New("rule", map[string]any{"mode": "denylist", "tools": deniedName}),
			mcpsec.New("rule", map[string]any{"blocked_tools": deniedName}),
		} {
			for _, failOpen := range []bool{true, false} {
				got := run(check, req, failOpen, time.Minute)
				if got.Blocked != (tc.message != "") {
					t.Errorf("%s, %T, fail_open %t: blocked %t", name, check, failOpen, got.Blocked)
				} else if got.Blocked && (len(got.Triggered) != 1 || !strings.Contains(got.Triggered[0].Message, tc.message)) {
					t.Errorf("%s, %T, fail_open %t: %.300s", name, check, failOpen, fmt.Sprint(got.Triggered))
				}
			}
		}
		// An audit writes down what it can read.
		if audit := toolperm.New("rule", map[string]any{"mode": "audit", "tools": deniedName}); run(audit, req, false, time.Minute).Blocked {
			t.Errorf("%s: an audit refuses it", name)
		}
	}
}

// A secret in a message is found, however long the texts of the custom tools beside it are.
func TestASecretBesideLongCustomTools(t *testing.T) {
	const secret = "AKIA" + "QYLPMN5HFIQR7BBC"
	for text, blocked := range map[string]bool{"the key is " + secret: true, "go": false} {
		req := &models.ChatCompletionRequest{}
		body := `{"model":"m","messages":[{"role":"user","content":"` + text + `"}],"tools":[{"type":"custom","custom":{"name":"f","description":"` + strings.Repeat("secret_ke= ", 4<<20) + `"}}]}`
		if err := json.Unmarshal([]byte(body), req); err != nil {
			t.Fatal(err)
		}
		if got := run(secrets.New(map[string]any{}), req, true, 2*time.Second); got.Blocked != blocked {
			t.Errorf("%s: blocked %t", text, got.Blocked)
		}
	}
}

func run(check guardrails.Guardrail, req *models.ChatCompletionRequest, failOpen bool, limit time.Duration) *guardrails.PipelineResult {
	engine := guardrails.NewEngine(config.GuardrailsConfig{Enabled: true, FailOpen: failOpen, DefaultTimeout: limit, Rules: []config.GuardrailRuleConfig{
		{Name: check.Name(), Stage: "pre", Mode: "sync", Action: "block", Threshold: 0.5},
	}}, map[string]guardrails.Guardrail{check.Name(): check})
	return engine.RunPre(context.Background(), &guardrails.CheckInput{Request: req, Metadata: map[string]string{}}, nil, policy.RequestPolicyNone)
}
