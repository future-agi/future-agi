package server

import (
	"encoding/json"
	"fmt"
	"math/rand"
	"net/http"
	"regexp"
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/blocklist"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pii"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/secrets"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// policyMix is a gateway whose key has two or three random Enforce policies.
type policyMix struct {
	g        *rf17Gateway
	desc     string
	rewrites []string // the values that a check rewrites
	blocks   []string // the values that a check blocks
}

func newPolicyMix(t *testing.T, rng *rand.Rand, values map[string][]string) policyMix {
	word := values["keyword-blocklist"][rng.Intn(len(values["keyword-blocklist"]))]
	own := rng.Intn(4) == 0 // the blocklist and the secrets check rewrite by their remediation
	cfg := map[string]any{"words": []any{word}, "whole_word": true}
	secretCfg := map[string]any{}
	if own {
		cfg["remediation"], secretCfg["remediation"] = "mask", "mask"
	}
	s := postBlockSetup{checks: map[string]guardrails.Guardrail{"pii-detection": pii.New(nil), "secret-detection": secrets.New(secretCfg), "keyword-blocklist": blocklist.New(cfg)}}
	m := policyMix{desc: fmt.Sprintf("word %s, own %v", word, own)}
	for i := range 2 + rng.Intn(2) {
		id := string(rune('a' + i))
		pol := &tenant.KeyGuardrailPolicy{ID: id, Name: id, Mode: "enforce", KeyIDs: []string{"cfg_1", "cfg_4"}, Checks: map[string]*tenant.GuardrailCheck{}}
		names := []string{"keyword-blocklist", "pii-detection", "secret-detection"}
		rng.Shuffle(len(names), func(a, b int) { names[a], names[b] = names[b], names[a] })
		for _, name := range names[:1+rng.Intn(3)] {
			found := values[name]
			if name == "keyword-blocklist" {
				found = []string{word}
			}
			check := &tenant.GuardrailCheck{Enabled: true, Action: "redact", ConfidenceThreshold: 0.1}
			mode := "redact"
			switch n := rng.Intn(10); {
			case n == 0 && !own:
				check.Action, mode = "block", "block"
				m.blocks = append(m.blocks, found...)
			case n < 4 && name == "pii-detection":
				mode = []string{"mask", "hash", "redact"}[rng.Intn(3)]
				check.Action, check.Config = "log", map[string]any{"remediation": mode}
				mode = "own " + mode
				fallthrough
			default:
				m.rewrites = append(m.rewrites, found...)
			}
			pol.Checks[name] = check
			m.desc += fmt.Sprintf("; %s %s %s", id, name, mode)
		}
		s.keyPolicies = append(s.keyPolicies, pol)
	}
	m.g = newRF17Gateway(t, s)
	return m
}

var masks = regexp.MustCompile(`\[REDACTED[^\]]*\]`)

// holds says whether text has one of values, not in a mask.
func holds(text string, values []string) bool {
	words := strings.FieldsFunc(masks.ReplaceAllString(text, " "), func(r rune) bool { return strings.ContainsRune(" \n\"{}:,", r) })
	return slices.ContainsFunc(values, func(value string) bool { return slices.Contains(words, value) })
}

// stringValues is the string values of a JSON document, one in a line.
func stringValues(v any) string {
	switch v := v.(type) {
	case string:
		return v + "\n"
	case []any:
		var b strings.Builder
		for _, item := range v {
			b.WriteString(stringValues(item))
		}
		return b.String()
	case map[string]any:
		var b strings.Builder
		for _, item := range v {
			b.WriteString(stringValues(item))
		}
		return b.String()
	}
	return ""
}

// Whatever the policies of a key are, a request that goes on holds no value
// that one of them redacts, and one is refused only for a value in a text that
// the gateway cannot rewrite: the reason of an MCP approval.
func TestKeyPolicyRedact_RandomPolicies(t *testing.T) {
	const mixes, requests = 60, 12
	key := "AKIA" + "QZ7RT2MWX5VB3KNP" // synthetic, and one of pii-detection's too
	values := map[string][]string{
		"pii-detection":     {"john@example.com", "jane@example.org", "123-45-6789", key},
		"secret-detection":  {key},
		"keyword-blocklist": {"email", "content", "token", "falcon", "aws", "key", "input"},
	}
	pool := []string{"see", "foo.com", "example.com", "45", "6789", "people", "john", "REDACTED", "contents", "my", "the", "\n"}
	for _, name := range []string{"pii-detection", "secret-detection", "keyword-blocklist"} {
		pool = append(pool, values[name]...)
	}
	rng := rand.New(rand.NewSource(3))
	text := func() string {
		words := []string{"please"}
		for range rng.Intn(7) {
			words = append(words, pool[rng.Intn(len(pool))])
		}
		return strings.Join(words, " ")
	}
	sent, refused, blocked, leaks, wrong := 0, 0, 0, 0, 0
	for range mixes {
		m := newPolicyMix(t, rng, values)
		for range requests {
			unread := ""
			path, req := "/v1/messages", map[string]any{"model": postBlockClaude, "max_tokens": 9}
			args := map[string]any{"q": text(), "n": 1}
			if rng.Intn(2) == 0 {
				msgs := []any{map[string]any{"role": "user", "content": text()}}
				if rng.Intn(2) == 0 {
					msgs = append(msgs, map[string]any{"role": "assistant", "content": []any{map[string]any{"type": "tool_use", "id": "c", "name": "f", "input": args}}},
						map[string]any{"role": "user", "content": []any{map[string]any{"type": "tool_result", "tool_use_id": "c", "content": text()}, map[string]any{"type": "text", "text": text()}}})
				}
				req["messages"] = msgs
			} else {
				path, req = "/v1/responses", map[string]any{"model": "gpt-4o", "instructions": text()}
				items := []any{map[string]any{"role": "user", "content": text()}}
				if rng.Intn(2) == 0 {
					raw, _ := json.Marshal(args)
					items = append(items, map[string]any{"type": "function_call", "call_id": "c", "name": "f", "arguments": string(raw)},
						map[string]any{"type": "function_call_output", "call_id": "c", "output": text()})
				}
				if rng.Intn(3) == 0 {
					unread = text()
					items = append(items, map[string]any{"type": "mcp_approval_response", "approval_request_id": "a", "approve": false, "reason": unread})
				}
				req["input"] = items
			}
			raw, err := json.Marshal(req)
			if err != nil {
				t.Fatal(err)
			}
			m.g.calls.mu.Lock()
			m.g.calls.bodies = nil
			m.g.calls.mu.Unlock()
			code, resp := m.g.send(t, postBlockKey, otherAPISurface{path: path, body: func(string) string { return string(raw) }}, "", nil)
			switch {
			case len(m.blocks) > 0 && code == http.StatusForbidden && !strings.Contains(resp, "remediation_unavailable"):
				blocked++ // also for a match that is none of values, or a body it cannot read
			case holds(stringValues(any(req)), m.blocks):
				t.Errorf("%s: a value that a check blocks went on: status %d: %s", m.desc, code, raw)
			case code == http.StatusOK:
				sent++
				var body any
				if len(m.g.calls.bodies) != 1 || json.Unmarshal([]byte(m.g.calls.bodies[0]), &body) != nil {
					t.Fatalf("%s: sent %q", m.desc, m.g.calls.bodies)
				}
				if holds(stringValues(body), m.rewrites) {
					if leaks++; leaks < 5 {
						t.Errorf("%s: a value is left\nrequest %s\nsent    %s", m.desc, raw, m.g.calls.bodies[0])
					}
				}
			case strings.Contains(resp, "remediation_unavailable"):
				refused++
				if !holds(unread, m.rewrites) {
					if wrong++; wrong < 5 {
						t.Errorf("%s: refused without a value left\nrequest %s", m.desc, raw)
					}
				}
			default:
				t.Fatalf("%s: status %d: %s\nrequest %s", m.desc, code, resp, raw)
			}
		}
	}
	t.Logf("sent %d, refused %d, blocked %d; values left %d, refused without one %d", sent, refused, blocked, leaks, wrong)
	if sent < mixes || refused < 5 || blocked < 5 {
		t.Errorf("sent %d, refused %d, blocked %d: want many of each", sent, refused, blocked)
	}
}
