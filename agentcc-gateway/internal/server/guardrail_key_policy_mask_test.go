package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/blocklist"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pii"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/secrets"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// maskRoute is a route with a request that carries the text MSG, and what else
// a request can hold beside its text: PART goes after the last field, and image
// is the text with an image beside it.
type maskRoute struct {
	name, path, stream string // stream is the path or the field that streams
	body, text, image  string
	tool, schema       string
}

const maskRouteImage = "iVBORw0KGgo="

var maskRoutes = []maskRoute{
	{
		name: "chat", path: "/v1/chat/completions", stream: `,"stream":true`,
		body:   `{"model":"gpt-4o","messages":[{"role":"user","content":TEXT}]PART}`,
		text:   `"MSG"`,
		image:  `[{"type":"text","text":"MSG"},{"type":"image_url","image_url":{"url":"data:image/png;base64,` + maskRouteImage + `"}}]`,
		tool:   `,"tools":[{"type":"function","function":{"name":"lookup","description":"look up the weather","parameters":{"type":"object"}}}]`,
		schema: `,"response_format":{"type":"json_schema","json_schema":{"name":"lookup","schema":{"type":"object"}}}`,
	},
	{
		name: "messages", path: "/v1/messages", stream: `,"stream":true`,
		body:   `{"model":"` + postBlockClaude + `","max_tokens":9,"messages":[{"role":"user","content":TEXT}]PART}`,
		text:   `"MSG"`,
		image:  `[{"type":"text","text":"MSG"},{"type":"image","source":{"type":"base64","media_type":"image/png","data":"` + maskRouteImage + `"}}]`,
		tool:   `,"tools":[{"name":"lookup","description":"look up the weather","input_schema":{"type":"object"}}]`,
		schema: `,"output_config":{"format":{"type":"json_schema","schema":{"type":"object","title":"lookup"}}}`,
	},
	{
		name: "responses", path: "/v1/responses", stream: `,"stream":true`,
		body:   `{"model":"gpt-4o","input":[{"role":"user","content":TEXT}]PART}`,
		text:   `"MSG"`,
		image:  `[{"type":"input_text","text":"MSG"},{"type":"input_image","image_url":"data:image/png;base64,` + maskRouteImage + `"}]`,
		tool:   `,"tools":[{"type":"function","name":"lookup","description":"look up the weather","parameters":{"type":"object"}}]`,
		schema: `,"text":{"format":{"type":"json_schema","name":"lookup","schema":{"type":"object"}}}`,
	},
	{
		name: "gemini", path: "/v1beta/models/" + postBlockGemini + ":generateContent",
		stream: "/v1beta/models/" + postBlockGemini + ":streamGenerateContent?alt=sse",
		body:   `{"contents":[{"role":"user","parts":[TEXT]}]PART}`,
		text:   `{"text":"MSG"}`,
		image:  `{"text":"MSG"},{"inlineData":{"mimeType":"image/png","data":"` + maskRouteImage + `"}}`,
		tool:   `,"tools":[{"functionDeclarations":[{"name":"lookup","description":"look up the weather"}]}]`,
		schema: `,"generationConfig":{"responseMimeType":"application/json","responseSchema":{"type":"OBJECT","title":"lookup"}}`,
	},
}

// request is the route's request with part beside msg, and keeps, a value of
// that part.
func (r maskRoute) request(part, msg string, stream bool) (sf otherAPISurface, keeps string) {
	text, rest := r.text, ""
	switch part {
	case "a tool":
		rest, keeps = r.tool, "lookup"
	case "a response schema":
		rest, keeps = r.schema, "lookup"
	case "an image":
		text, keeps = r.image, maskRouteImage
	}
	path := r.path
	if stream && strings.HasPrefix(r.stream, "/") {
		path = r.stream
	} else if stream {
		rest += r.stream
	}
	body := strings.NewReplacer("TEXT", strings.ReplaceAll(text, "MSG", msg), "PART", rest).Replace(r.body)
	return otherAPISurface{path: path, body: func(string) string { return body }}, keeps
}

var maskRouteParts = []string{"text only", "a tool", "a response schema", "an image"}

// maskPolicyGateway is s with one key policy in Enforce mode with check, whose
// implementation is g unless the policy's config makes one.
func maskPolicyGateway(t *testing.T, name string, check tenant.GuardrailCheck, g guardrails.Guardrail, s postBlockSetup) *rf17Gateway {
	check.Enabled, check.ConfidenceThreshold = true, 0.1
	s.checks = map[string]guardrails.Guardrail{name: g}
	s.keyPolicies = []*tenant.KeyGuardrailPolicy{{ID: "p", Name: "P", Mode: "enforce", KeyIDs: []string{"cfg_1", "cfg_4"},
		Checks: map[string]*tenant.GuardrailCheck{name: &check}}}
	return newRF17Gateway(t, s)
}

// A key policy's check with a remediation of its own rewrites the texts of a
// request on every route, whatever else the request holds, and leaves the rest.
func TestKeyPolicyRemediation_MasksWhateverTheRequestHolds(t *testing.T) {
	const ssn, key = "123-45-6789", "AKIA" + "QZ7RT2MWX5VB3KNP"
	checks := []struct{ name, match, remediation, mask string }{
		{"pii-detection", ssn, "mask", "***"}, {"pii-detection", ssn, "redact", "[REDACTED:ssn]"}, {"pii-detection", ssn, "hash", "[SHA:"},
		{"keyword-blocklist", ssn, "mask", ""}, {"secret-detection", key, "mask", "***"},
	}
	for _, r := range maskRoutes {
		for _, c := range checks {
			for _, action := range []string{"log", "warn", "redact", "mask"} {
				for _, part := range maskRouteParts {
					for _, stream := range []bool{false, true} {
						name := strings.Join([]string{r.name, c.name, c.remediation, action, part, map[bool]string{true: "streamed", false: "whole"}[stream]}, " / ")
						t.Run(name, func(t *testing.T) {
							cfg := map[string]any{"remediation": c.remediation, "keep_non_text_parts": true, "words": []any{ssn}}
							var check guardrails.Guardrail = pii.New(cfg)
							switch c.name {
							case "keyword-blocklist":
								check = blocklist.New(cfg)
							case "secret-detection":
								check = secrets.New(cfg)
							}
							g := maskPolicyGateway(t, c.name, tenant.GuardrailCheck{Action: action, Config: cfg}, check, postBlockSetup{})
							sf, keeps := r.request(part, "my number is "+c.match, stream)
							code, body := g.send(t, postBlockKey, sf, "", nil)
							if code != http.StatusOK || g.providerCalls() != 1 {
								t.Fatalf("status %d, provider calls %d, want 200 and 1: %s", code, g.providerCalls(), body)
							}
							sent := g.calls.bodies[0]
							if strings.Contains(sent, c.match) || !strings.Contains(sent, "my number is "+c.mask) || !strings.Contains(sent, keeps) {
								t.Errorf("sent %s, want the match as %s and %q kept", sent, c.mask, keeps)
							}
						})
					}
				}
			}
		}
	}
}

func TestKeyPolicyRemediation_ChatMaskBelowThresholdAcrossPolicies(t *testing.T) {
	chat := slices.IndexFunc(maskRoutes, func(r maskRoute) bool { return r.name == "chat" })
	if chat < 0 {
		t.Fatal("missing chat route")
	}
	const address = "alice@example.com"
	const email = "write to " + address
	for _, tc := range []struct {
		name, mode, text, want string
		blocked                bool
	}{
		{name: "masked", mode: "enforce", text: email, want: "write to ***"},
		{name: "unchanged", mode: "enforce", text: "write to Alice", want: "write to Alice"},
		{name: "monitor", mode: "monitor", text: email, want: email},
		{name: "blocked", mode: "enforce", text: email + " zzforbidden", blocked: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			mask := map[string]any{"remediation": "mask", "max_entities": 5.0}
			block := map[string]any{"words": []any{"zzforbidden"}}
			keys := []string{"cfg_1", "cfg_4"}
			g := newRF17Gateway(t, postBlockSetup{
				keyPolicies: []*tenant.KeyGuardrailPolicy{
					{ID: "mask", Name: "Mask", Priority: 1, Mode: tc.mode, KeyIDs: keys, Checks: map[string]*tenant.GuardrailCheck{
						"pii-detection": {Enabled: true, Action: "log", ConfidenceThreshold: 0.99, Config: mask},
					}},
					{ID: "block", Name: "Block", Priority: 2, Mode: "enforce", KeyIDs: keys, Checks: map[string]*tenant.GuardrailCheck{
						"keyword-blocklist": {Enabled: true, Action: "block", ConfidenceThreshold: 0.1, Config: block},
					}},
				},
				checks: map[string]guardrails.Guardrail{
					"pii-detection":     pii.New(mask),
					"keyword-blocklist": blocklist.New(block),
				},
			})
			sf, _ := maskRoutes[chat].request("text only", tc.text, false)
			code, body := g.send(t, postBlockKey, sf, "", nil)
			if tc.blocked {
				assertBlockAnswered(t, code, body, "request refused by guardrail policy")
				if n := g.providerCalls(); n != 0 {
					t.Errorf("provider calls %d, want 0", n)
				}
				return
			}
			if code != http.StatusOK || g.providerCalls() != 1 {
				t.Fatalf("status %d, provider calls %d, want 200 and 1: %s", code, g.providerCalls(), body)
			}
			var sent struct {
				Messages []struct{ Content string }
			}
			if err := json.Unmarshal([]byte(g.calls.bodies[0]), &sent); err != nil {
				t.Fatal(err)
			}
			if len(sent.Messages) != 1 || sent.Messages[0].Content != tc.want {
				t.Errorf("provider messages %+v, want one message with %q", sent.Messages, tc.want)
			}
			if tc.mode == "enforce" && strings.Contains(decodedJSON(t, g.calls.bodies[0]), address) {
				t.Error("provider body still contains the email address")
			}
		})
	}
}

// brokenMask is a check that rewrites requests by its own remediation, and
// fails, or does not end before its time limit.
type brokenMask struct{ hangs bool }

func (brokenMask) Name() string            { return "broken-mask" }
func (brokenMask) Stage() guardrails.Stage { return guardrails.StagePre }
func (brokenMask) MutatesInput() bool      { return true }
func (brokenMask) RewritesRequest() bool   { return true }
func (b brokenMask) Check(ctx context.Context, _ *guardrails.CheckInput) *guardrails.CheckResult {
	if b.hangs {
		<-ctx.Done()
	}
	return &guardrails.CheckResult{Err: errors.New("synthetic")}
}

// When such a check fails or runs out of time, a chat request gets the same
// answer whatever it holds beside its text, and a body passed through to a
// provider is refused.
func TestKeyPolicyRemediation_FailureIsTheSameWhateverTheRequestHolds(t *testing.T) {
	for _, r := range maskRoutes {
		for _, hangs := range []bool{false, true} {
			for _, failOpen := range []bool{false, true} {
				send := func(t *testing.T, part string) (int, string, int) {
					g := maskPolicyGateway(t, "broken-mask", tenant.GuardrailCheck{Action: "log"}, brokenMask{hangs: hangs},
						postBlockSetup{failOpen: failOpen, checkTimeout: 50 * time.Millisecond})
					sf, _ := r.request(part, "hello", false)
					code, body := g.send(t, postBlockKey, sf, "", nil)
					return code, body, g.providerCalls()
				}
				for _, part := range maskRouteParts {
					t.Run(fmt.Sprintf("%s / %s / hangs %v / fail_open %v", r.name, part, hangs, failOpen), func(t *testing.T) {
						code, body, calls := send(t, part)
						if r.name == "chat" {
							if want, _, _ := send(t, "text only"); code != want {
								t.Errorf("status %d, want %d as for text only: %s", code, want, body)
							}
						}
						if refused := r.name != "chat" || !failOpen; refused && (code < 400 || calls != 0) {
							t.Errorf("status %d, provider calls %d, want a refusal: %s", code, calls, body)
						}
					})
				}
			}
		}
	}
}

// With the action block, a request with a match is refused, and so is one that
// holds more than text, before the provider is called.
func TestKeyPolicyRemediation_BlockRefuses(t *testing.T) {
	const ssn, key = "123-45-6789", "AKIA" + "QZ7RT2MWX5VB3KNP"
	cfg := map[string]any{"remediation": "mask", "words": []any{ssn}}
	for _, c := range []struct {
		name, match string
		g           guardrails.Guardrail
	}{{"pii-detection", ssn, pii.New(cfg)}, {"keyword-blocklist", ssn, blocklist.New(cfg)}, {"secret-detection", key, secrets.New(cfg)}} {
		for _, r := range maskRoutes {
			for _, part := range maskRouteParts {
				for _, text := range []string{"my number is " + c.match, "hello"} {
					if part == "text only" && text == "hello" {
						continue // nothing to refuse
					}
					t.Run(strings.Join([]string{c.name, r.name, part, text}, " / "), func(t *testing.T) {
						gw := maskPolicyGateway(t, c.name, tenant.GuardrailCheck{Action: "block", Config: cfg}, c.g, postBlockSetup{})
						sf, _ := r.request(part, text, false)
						if code, body := gw.send(t, postBlockKey, sf, "", nil); code != http.StatusForbidden || gw.providerCalls() != 0 {
							t.Errorf("status %d, provider calls %d, want 403 and 0: %s", code, gw.providerCalls(), body)
						}
					})
				}
			}
		}
	}
}

// A tool call's arguments nested deeper than the checks read them are refused
// under a check that masks, as under an organization's check, and are masked at
// the deepest level the checks read.
func TestKeyPolicyRemediation_DeeplyNestedArgumentsAreRefused(t *testing.T) {
	cfg := map[string]any{"remediation": "mask"}
	for _, sf := range append(slices.Clone(deepArgumentSurfaces), r7iDeepArgumentSurfaces...) {
		for _, failOpen := range []bool{false, true} {
			for _, depth := range []int{64, deepArgDepth(sf.format)} {
				t.Run(fmt.Sprintf("%s / %d levels / fail_open %v", sf.name, depth, failOpen), func(t *testing.T) {
					g := maskPolicyGateway(t, "pii-detection", tenant.GuardrailCheck{Action: "log", Config: cfg}, pii.New(cfg), postBlockSetup{failOpen: failOpen})
					code, body := g.send(t, postBlockKey, otherAPISurface{path: sf.path, body: func(string) string { return sf.body(depth) }}, "", nil)
					if depth > 64 {
						if code != http.StatusForbidden || g.providerCalls() != 0 || !strings.Contains(body, "nested more than 64 levels") {
							t.Errorf("status %d, provider calls %d, want 403 and 0: %s", code, g.providerCalls(), body)
						}
						if results := fmt.Sprint(g.entry(t)["guardrail_results"]); !strings.Contains(results, "policy_id:p") {
							t.Errorf("results %s do not name the policy", results)
						}
					} else if code != http.StatusOK || g.providerCalls() != 1 || strings.Contains(g.calls.bodies[0], requestCheckSSN) {
						t.Errorf("status %d, provider calls %d, want 200 and the number masked: %s", code, g.providerCalls(), body)
					}
				})
			}
		}
	}
}
