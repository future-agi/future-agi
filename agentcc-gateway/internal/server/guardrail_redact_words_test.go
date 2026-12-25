package server

import (
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/blocklist"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pii"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/secrets"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// keyCheckGateway runs check g, named name, for a key policy in Enforce mode.
func keyCheckGateway(t *testing.T, name, action string, cfg map[string]any, g guardrails.Guardrail) *rf17Gateway {
	return newRF17Gateway(t, postBlockSetup{checks: map[string]guardrails.Guardrail{name: g},
		keyPolicies: []*tenant.KeyGuardrailPolicy{{ID: "p", Name: "P", Mode: "enforce", KeyIDs: []string{"cfg_1", "cfg_4"},
			Checks: map[string]*tenant.GuardrailCheck{name: {Enabled: true, Action: action, ConfidenceThreshold: 0.1, Config: cfg}}}}})
}

// A word that a key policy redacts may also be in the body where no text is: a
// field's name, the model, a part of another word. The request goes on with
// the word taken out of its texts. A text that the rewrite does not reach
// refuses it.
func TestKeyPolicyRedact_AWordThatIsAlsoElsewhereInTheBody(t *testing.T) {
	const messages = `{"model":"` + postBlockClaude + `","max_tokens":9,"messages":[{"role":"user","content":"TEXT"}]}`
	const reason = `{"model":"gpt-4o","input":[{"role":"user","content":"TEXT"},{"type":"mcp_approval_response","approval_request_id":"a","approve":false,"reason":"TEXT"}]}`
	for _, tc := range []struct{ name, path, body, word, text, sent string }{
		{"a field's name", "/v1/messages", messages, "token", "my token please", "my *** please"},
		{"the model", "/v1/messages", messages, "claude", "ask claude now", "ask *** now"},
		{"another word", "/v1/messages", messages, "apple", "pineapples and one apple", "and one ***"},
		{"twice", "/v1/messages", messages, "token", "token and token", "*** and ***"},
		{"a field's name, Responses", "/v1/responses", `{"model":"gpt-4o","input":"TEXT"}`, "input", "my input please", "my *** please"},
		{"a text that is not reached", "/v1/responses", reason,
			"token", "my token please", ""},
		{"not reached, escaped by the client", "/v1/responses", reason, "Müller", `my M\u00fcller please`, ""},
		{"not reached, two words and a line break", "/v1/responses", reason, "falcon condor", `falcon\ncondor`, ""},
		{"not reached, a short word", "/v1/responses", reason, "abcd", "my abcd please", ""},
		{"not reached, a symbol", "/v1/responses", reason, "🦅", "my 🦅 please", ""},
		{"not reached, a word of the mask", "/v1/responses", reason, "block", "please block it", ""},
		{"escaped by the client", "/v1/messages", messages, "Müller", `M\u00fcllers und M\u00fcller`, "Müllers und ***"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			words := []any{}
			for _, word := range strings.Fields(tc.word) {
				words = append(words, word)
			}
			cfg := map[string]any{"words": words, "whole_word": tc.word != "🦅"} // a symbol has no word boundary
			g := keyCheckGateway(t, "keyword-blocklist", "redact", cfg, blocklist.New(cfg))
			sf := otherAPISurface{path: tc.path, body: func(string) string { return strings.ReplaceAll(tc.body, "TEXT", tc.text) }}
			code, body := g.send(t, postBlockKey, sf, "", nil)
			if tc.sent == "" {
				if code != http.StatusForbidden || !strings.Contains(body, "remediation_unavailable") || g.providerCalls() != 0 {
					t.Fatalf("status %d, provider calls %d, want 403 remediation_unavailable: %s", code, g.providerCalls(), body)
				}
				return
			}
			if code != http.StatusOK || g.providerCalls() != 1 {
				t.Fatalf("status %d, provider calls %d, want 200: %s", code, g.providerCalls(), body)
			}
			masked := strings.ReplaceAll(g.calls.bodies[0], "[REDACTED:blocklist]", "***")
			if !strings.Contains(masked, tc.sent) {
				t.Errorf("sent %s, want %q in it", g.calls.bodies[0], tc.sent)
			}
		})
	}
}

// Several checks redact one request, in one policy or in two, and the mask of
// one holds the word that another takes out. The body is compared with what all
// of them did.
func TestKeyPolicyRedact_SeveralChecks(t *testing.T) {
	const messages = `{"model":"` + postBlockClaude + `","max_tokens":9,"messages":[{"role":"user","content":"TEXT"}]}`
	const reason = `{"model":"gpt-4o","input":[{"role":"user","content":"mail john@example.com"},{"type":"mcp_approval_response","approval_request_id":"a","approve":false,"reason":"TEXT"}]}`
	key := "AKIA" + "QZ7RT2MWX5VB3KNP" // synthetic
	const personal, words, secret = "pii-detection", "keyword-blocklist", "secret-detection"
	for _, tc := range []struct {
		name     string
		policies [][]string // the checks of each policy
		word     string     // of the blocklist
		path     string
		body     string
		text     string
		gone     string // what must not be sent, "" when the request is refused
	}{
		{"two policies, a part of the value is elsewhere", [][]string{{personal}, {personal}}, "x", "/v1/messages", messages, "see foo.com or mail john@example.com", "john"},
		{"two policies, a number", [][]string{{personal}, {personal}}, "x", "/v1/messages", messages, "45 people, ssn 123-45-6789", "6789"},
		{"two policies, a field's name", [][]string{{words}, {words}}, "content", "/v1/messages", messages, "my content here", "my content"},
		{"two policies, one check each", [][]string{{words}, {personal}}, "email", "/v1/messages", messages, "my email is john@example.com", "my email"},
		{"two policies, the other order", [][]string{{personal}, {words}}, "email", "/v1/messages", messages, "my email is john@example.com", "my email"},
		{"a mask with the word", [][]string{{words, personal}}, "email", "/v1/messages", messages, "my email is john@example.com", "my email"},
		{"a secret's mask with the word", [][]string{{words, secret}}, "aws", "/v1/messages", messages, "my aws key " + key, key},
		{"two policies, not reached", [][]string{{personal}, {personal}}, "x", "/v1/responses", reason, "mail jane@example.org", ""},
		{"two policies, the second one's word is not reached", [][]string{{personal}, {words}}, "falcon", "/v1/responses", reason, "the falcon", ""},
		{"two policies, the first one's word is not reached", [][]string{{words}, {personal}}, "falcon", "/v1/responses", reason, "the falcon", ""},
		{"a mask with the word, not reached", [][]string{{words, personal}}, "email", "/v1/responses", reason, "my email", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg := map[string]any{"words": []any{tc.word}, "whole_word": true}
			s := postBlockSetup{checks: map[string]guardrails.Guardrail{personal: pii.New(nil), words: blocklist.New(cfg), secret: secrets.New(nil)}}
			for i, names := range tc.policies {
				id := string(rune('a' + i))
				pol := &tenant.KeyGuardrailPolicy{ID: id, Name: id, Mode: "enforce", KeyIDs: []string{"cfg_1", "cfg_4"}, Checks: map[string]*tenant.GuardrailCheck{}}
				for _, name := range names {
					pol.Checks[name] = &tenant.GuardrailCheck{Enabled: true, Action: "redact", ConfidenceThreshold: 0.1}
					if name == words {
						pol.Checks[name].Config = cfg
					}
				}
				s.keyPolicies = append(s.keyPolicies, pol)
			}
			g := newRF17Gateway(t, s)
			code, body := g.send(t, postBlockKey, otherAPISurface{path: tc.path, body: func(string) string { return strings.ReplaceAll(tc.body, "TEXT", tc.text) }}, "", nil)
			if tc.gone == "" {
				if code != http.StatusForbidden || !strings.Contains(body, "remediation_unavailable") || g.providerCalls() != 0 {
					t.Fatalf("status %d, provider calls %d, want 403 remediation_unavailable: %s", code, g.providerCalls(), body)
				}
				return
			}
			if code != http.StatusOK || g.providerCalls() != 1 {
				t.Fatalf("status %d, provider calls %d, want 200: %s", code, g.providerCalls(), body)
			}
			if sent := g.calls.bodies[0]; strings.Contains(sent, tc.gone) || !strings.Contains(sent, "[REDACTED") {
				t.Errorf("sent %s, want no %q in it", sent, tc.gone)
			}
		})
	}
}

// secret-detection and keyword-blocklist rewrite the arguments of a tool call
// too, on chat and in a body passed through, and the arguments stay JSON.
func TestRedact_ToolCallArguments(t *testing.T) {
	key := "AKIA" + "QZ7RT2MWX5VB3KNP" // synthetic
	words := map[string]any{"words": []any{"falcon"}}
	for _, check := range []struct {
		name, text string
		cfg        map[string]any
		g          guardrails.Guardrail
	}{
		{"secret-detection", key, nil, secrets.New(nil)},
		{"keyword-blocklist", "falcon", words, blocklist.New(words)},
	} {
		for _, args := range []string{`{"a":"use TEXT now","n":1}`, `{"TEXT":true,"b":"c"}`, `{"l":["x","TEXT"]}`} {
			for path, body := range map[string]string{
				"/v1/chat/completions": `{"model":"gpt-4o","messages":[{"role":"user","content":"hi"},{"role":"assistant","tool_calls":[{"id":"c","type":"function","function":{"name":"f","arguments":` + mustJSON(args) + `}}]},{"role":"tool","tool_call_id":"c","content":"ok"}]}`,
				"/v1/messages":         `{"model":"` + postBlockClaude + `","max_tokens":9,"messages":[{"role":"user","content":"hi"},{"role":"assistant","content":[{"type":"tool_use","id":"c","name":"f","input":` + args + `}]},{"role":"user","content":[{"type":"tool_result","tool_use_id":"c","content":"ok"}]}]}`,
			} {
				for _, where := range []string{"key policy", "org check", "config rule"} {
					t.Run(check.name+" "+args+" "+path+" "+where, func(t *testing.T) {
						g := keyCheckGateway(t, check.name, "redact", check.cfg, check.g)
						if where != "key policy" {
							s := postBlockSetup{requestAction: "redact", requestConfig: check.cfg, checks: map[string]guardrails.Guardrail{check.name: check.g}}
							if where == "org check" {
								s.orgRequestCheck = check.name
							} else {
								s.requestRule = check.name
							}
							g = newRF17Gateway(t, s)
						}
						code, resp := g.send(t, postBlockKey, otherAPISurface{path: path, body: func(string) string { return strings.ReplaceAll(body, "TEXT", check.text) }}, "", nil)
						if code != http.StatusOK || g.providerCalls() != 1 {
							t.Fatalf("status %d, provider calls %d, want 200: %s", code, g.providerCalls(), resp)
						}
						if sent := g.calls.bodies[0]; strings.Contains(sent, check.text) || !strings.Contains(sent, "REDACTED") {
							t.Errorf("sent %s, want the text redacted", sent)
						}
					})
				}
			}
		}
	}
}

// A check with a remediation of its own and no action goes on with the rewrite.
func TestKeyPolicyRemediation_WithoutAnAction(t *testing.T) {
	cfg := map[string]any{"words": []any{"falcon"}, "remediation": "mask"}
	g := keyCheckGateway(t, "keyword-blocklist", "", cfg, blocklist.New(cfg))
	code, body := g.send(t, postBlockKey, otherAPISurface{path: "/v1/messages",
		body: jsonBody(`{"model":"` + postBlockClaude + `","max_tokens":9,"messages":[{"role":"user","content":%s}]}`)}, "the falcon flies", nil)
	if code != http.StatusOK || g.providerCalls() != 1 || strings.Contains(g.calls.bodies[0], "falcon") {
		t.Fatalf("status %d, sent %v, want 200 with the word masked: %s", code, g.calls.bodies, body)
	}
}

// A match that runs from a key of the arguments into its value takes the value.
func TestRedact_ToolCallArgumentsFromAKeyIntoItsValue(t *testing.T) {
	cfg := map[string]any{"words": []any{"pin: falcon"}}
	g := keyCheckGateway(t, "keyword-blocklist", "redact", cfg, blocklist.New(cfg))
	body := `{"model":"` + postBlockClaude + `","max_tokens":9,"messages":[{"role":"user","content":"hi"},{"role":"assistant","content":[{"type":"tool_use","id":"c","name":"f","input":{"pin":"falcon","n":1}}]},{"role":"user","content":[{"type":"tool_result","tool_use_id":"c","content":"ok"}]}]}`
	code, resp := g.send(t, postBlockKey, otherAPISurface{path: "/v1/messages", body: func(string) string { return body }}, "", nil)
	if code != http.StatusOK || g.providerCalls() != 1 {
		t.Fatalf("status %d, provider calls %d, want 200: %s", code, g.providerCalls(), resp)
	}
	if sent := g.calls.bodies[0]; strings.Contains(sent, "falcon") || !strings.Contains(sent, `"pin":"[REDACTED:blocklist]"`) {
		t.Errorf("sent %s, want the value redacted", sent)
	}
}
