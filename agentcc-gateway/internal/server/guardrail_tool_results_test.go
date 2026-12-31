package server

import (
	"context"
	"fmt"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/secrets"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Matches outside the messages have a score of their own. They do not lift the
// messages' score over the threshold, and the messages' matches do not lift
// theirs.
func TestSecretDetection_APlaceDoesNotCountForTheMessages(t *testing.T) {
	const user = `{"model":"gpt-4o","input":[{"role":"user","content":"my SECRET"}`
	const reason = `,{"type":"mcp_list_tools","server_label":"m","tools":[],"error":"SECRET"}`
	one := `],"tools":[{"type":"function","name":"f","description":"use SECRET now"}]}`
	two := `],"tools":[{"type":"function","name":"f","description":"use SECRET now"},{"type":"function","name":"g","description":"or SECRET now"}]}`
	enum := `],"tools":[{"type":"function","name":"f","parameters":{"enum":["SECRET"]}}]}`
	for _, tc := range []struct {
		name, body string
		described  bool // the descriptions are rewritten
		recorded   bool // the places reach the threshold
		refused    bool // the action redact cannot rewrite the matched places
	}{
		{"a message and an enum", user + enum, false, false, false},
		{"a message that cannot be written and an enum", strings.Replace(user, "my SECRET", "hi", 1) + reason + enum, false, true, true},
		{"a message and a description", user + one, false, false, false},
		{"a message and two descriptions", user + two, true, true, false},
	} {
		for _, where := range []string{"rule", "organization", "key policy"} {
			g := secretLimitGateway(t, where, "redact", nil, 2*time.Second, false, secrets.New(map[string]any{"max_secrets": 2}))
			body := strings.ReplaceAll(tc.body, "SECRET", definitionSecret)
			code, reply := g.send(t, postBlockKey, otherAPISurface{path: "/v1/responses", body: func(string) string { return body }}, "", nil)
			if tc.refused {
				if code != http.StatusForbidden || g.providerCalls() != 0 || !strings.Contains(reply, "remediation_unavailable") {
					t.Errorf("%s, %s: status %d, provider calls %d, want 403 remediation_unavailable and none: %s", tc.name, where, code, g.providerCalls(), reply)
				}
				continue
			}
			if code != http.StatusOK || g.providerCalls() != 1 {
				t.Errorf("%s, %s: status %d, provider calls %d, want 200 and 1: %s", tc.name, where, code, g.providerCalls(), reply)
				continue
			}
			want := body
			if tc.described {
				want = strings.NewReplacer("use "+definitionSecret, "use [REDACTED:aws_access_key]", "or "+definitionSecret, "or [REDACTED:aws_access_key]").Replace(body)
			}
			if sent := g.calls.bodies[0]; sent != want {
				t.Errorf("%s, %s: sent %s\nwant %s", tc.name, where, sent, want)
			}
			entry := g.entry(t)
			if record := fmt.Sprint(entry["guardrail_results"]); strings.Contains(record, "outside the messages: aws_access_key (2 found)") != tc.recorded || strings.Contains(record, "detected: ") {
				t.Errorf("%s, %s: record %s", tc.name, where, record)
			}
		}
	}
}

// What one policy takes out of a description does not stand for what the next
// one cannot take out of a text: the request is refused.
func TestSecretDetection_APolicyBeforeDoesNotHideATextThatIsLeft(t *testing.T) {
	policy := func(id, check string) *tenant.KeyGuardrailPolicy {
		return &tenant.KeyGuardrailPolicy{ID: id, Name: id, Mode: "enforce", KeyIDs: []string{"cfg_1"},
			Checks: map[string]*tenant.GuardrailCheck{check: {Enabled: true, Action: "redact", ConfidenceThreshold: 0.1}}}
	}
	only := func(kind string) guardrails.Guardrail { return secrets.New(map[string]any{"types": []any{kind}}) }
	const user = `{"model":"gpt-4o","input":[{"role":"user","content":"my SECRET"}`
	const tool = `],"tools":[{"type":"function","name":"f","description":"use secret: SECRET now"}]}`
	const reason = `,{"type":"mcp_list_tools","server_label":"m","tools":[],"error":"SECRET"}`
	for body, want := range map[string]int{user + reason + tool: http.StatusForbidden, user + tool: http.StatusOK} {
		g := newRF17Gateway(t, postBlockSetup{checks: map[string]guardrails.Guardrail{"keyword-blocklist": only("password_assign"), "secret-detection": only("aws_access_key")},
			keyPolicies: []*tenant.KeyGuardrailPolicy{policy("a", "keyword-blocklist"), policy("b", "secret-detection")}})
		body = strings.ReplaceAll(body, "SECRET", definitionSecret)
		code, reply := g.send(t, postBlockKey, otherAPISurface{path: "/v1/responses", body: func(string) string { return body }}, "", nil)
		if code != want {
			t.Errorf("status %d, want %d: %s", code, want, reply)
		}
		for _, sent := range g.calls.bodies {
			if strings.Contains(sent, definitionSecret) {
				t.Errorf("the provider got the secret: %s", sent)
			}
		}
	}
}

// watchedSecrets calls after with each run's number, input and result.
type watchedSecrets struct {
	*secrets.SecretsGuardrail
	runs  *atomic.Int32
	after func(run int32, input *guardrails.CheckInput, cr *guardrails.CheckResult)
}

func (c watchedSecrets) Check(ctx context.Context, input *guardrails.CheckInput) *guardrails.CheckResult {
	cr := c.SecretsGuardrail.Check(ctx, input)
	c.after(c.runs.Add(1), input, cr)
	return cr
}

// A key policy's check runs on what the policy reads, on the body sent, and to
// confirm its rewrite. The last run shares its time limit with a search of the
// body, so it reads the messages alone. When the run on the body did not read
// every other field, the record says so.
func TestSecretDetection_TheRunsOfAKeyPolicy(t *testing.T) {
	for _, m := range definitionModes {
		if m.action == "block" {
			continue // the message refuses the request
		}
		var all, messagesOnly atomic.Int32
		check := watchedSecrets{secrets.New(m.cfg), &all, func(run int32, input *guardrails.CheckInput, cr *guardrails.CheckResult) {
			if input.MessagesOnly {
				messagesOnly.Store(run)
			}
			cr.Unread = run == 2
		}}
		g := secretLimitGateway(t, "key policy", m.action, m.cfg, 2*time.Second, false, check)
		path, body := "/v1/messages", `{"model":"`+postBlockClaude+`","max_tokens":9,"messages":[{"role":"user","content":"my `+definitionSecret+`"}],"metadata":{"user_id":"u"}}`
		code, reply := g.send(t, postBlockKey, otherAPISurface{path: path, body: func(string) string { return body }}, "", nil)
		if code != http.StatusOK || g.providerCalls() != 1 || strings.Contains(g.calls.bodies[0], definitionSecret) {
			t.Fatalf("%s: status %d, provider calls %d: %s", m.name, code, g.providerCalls(), reply)
		}
		if all.Load() != 3 || messagesOnly.Load() != 3 {
			t.Errorf("%s: %d runs, the last that read the messages alone was %d, want 3 and 3", m.name, all.Load(), messagesOnly.Load())
		}
		if record := fmt.Sprint(g.entry(t)["guardrail_results"]); !strings.Contains(record, "the tools and other fields were not read completely") {
			t.Errorf("%s: record %s, want that the rest was not read", m.name, record)
		}
	}
}
