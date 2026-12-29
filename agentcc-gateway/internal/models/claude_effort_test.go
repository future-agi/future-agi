package models

import (
	"encoding/json"
	"slices"
	"strings"
	"testing"
)

func TestClaudeEffort(t *testing.T) {
	defer func(was func(string) bool) { BedrockConverse = was }(BedrockConverse)
	BedrockConverse = func(model string) bool { return strings.Contains(model, "us.") }
	for _, tc := range []struct{ model, asked, direct, bedrock string }{
		{"claude-opus-5-6", "low", "low", "low"},
		{"claude-opus-5-6", "minimal", "low", "low"},
		{"claude-opus-5-6", "xhigh", "xhigh", "xhigh"},
		{"claude-opus-4.7", "max", "max", "max"},
		{"claude-opus-4-6", "max", "max", "max"},
		{"claude-opus-4-6", "xhigh", "", ""},
		{"claude-opus-4-5-20251101", "medium", "medium", ""},
		{"claude-opus-4-5", "max", "", ""},
		{"claude-opus-4-1", "low", "", ""},
		{"claude-opus-4-20250514", "low", "", ""},
		{"claude-sonnet-4-6", "high", "high", "high"},
		{"claude-sonnet-4-6", "xhigh", "", ""},
		{"claude-sonnet-5", "xhigh", "xhigh", "xhigh"},
		{"claude-sonnet-4-5", "low", "", ""},
		{"claude-haiku-5-5", "low", "low", "low"},
		{"claude-haiku-4-5-20251001", "low", "", ""},
		{"claude-fable-5-2", "max", "max", "max"},
		{"claude-mythos-preview", "max", "max", "max"},
		{"claude-mythos-preview", "xhigh", "", ""},
		{"claude-3-5-sonnet-20241022", "low", "", ""},
		{"anthropic/claude-sonnet-5-5", " LOW ", "low", "low"},
		{"us.anthropic.claude-sonnet-5-5-v1:0", "low", "low", "low"},
		{"anthropic.claude-opus-4-5-20251101-v1:0", "low", "low", ""},
		{"arn:aws:bedrock:us-east-1:1:application-inference-profile/abc", "low", "", ""},
		{"amazon.nova-pro-v1:0", "low", "", ""},
		{"claude-opus-5-6", "none", "", ""},
		{"claude-opus-5-6", "made-up", "", ""},
	} {
		asked, _ := json.Marshal(tc.asked)
		req := &ChatCompletionRequest{Model: tc.model, Extra: map[string]json.RawMessage{"reasoning_effort": asked}}
		if got := ClaudeEffort(req); got != tc.direct {
			t.Errorf("%s, %s: %q, want %q", tc.model, tc.asked, got, tc.direct)
		}
		if got := BedrockClaudeEffort(req); got != tc.bedrock {
			t.Errorf("%s, %s on Bedrock: %q, want %q", tc.model, tc.asked, got, tc.bedrock)
		}
		// The second form of an attempt has none, as before.
		if before := WithoutAddedParts(req); ClaudeEffort(before) != "" || BedrockClaudeEffort(before) != "" || (AddsParts(RouteMessages, req) != AddsNothing) != (tc.direct != "") || (AddsParts(RouteBedrock, req) != AddsNothing) != (tc.bedrock != "") {
			t.Errorf("%s, %s: the two forms of an attempt do not differ by the effort", tc.model, tc.asked)
		}
		// What is not sent is named.
		for route, sent := range map[ChatRoute]string{RouteMessages: tc.direct, RouteBedrock: tc.bedrock} {
			if named := slices.Contains(OmittedParams(route, req), "reasoning_effort"); named == (sent != "") {
				t.Errorf("%s, %s on %s: named %v, sent %q", tc.model, tc.asked, route, named, sent)
			}
		}
	}
	schema := &ResponseFormat{Type: "json_schema", JSONSchema: json.RawMessage(`{"schema":{"type":"object"}}`)}
	for model, want := range map[string]string{"bedrock/anthropic.claude-opus-5-6": "low", "bedrock/us.anthropic.claude-opus-5-6": ""} {
		if got := BedrockClaudeEffort(&ChatCompletionRequest{Model: model, ResponseFormat: schema, Extra: map[string]json.RawMessage{"reasoning_effort": json.RawMessage(`"low"`)}}); got != want {
			t.Errorf("%s with a schema: %q, want %q", model, got, want)
		}
	}
	for _, raw := range []string{"", "null", "5", `{"a":1}`} {
		if got := ClaudeEffort(&ChatCompletionRequest{Model: "claude-opus-5-6", Extra: map[string]json.RawMessage{"reasoning_effort": json.RawMessage(raw)}}); got != "" {
			t.Errorf("%q gives %q", raw, got)
		}
	}
}

// Only an effort above the model's own level can make an answer come later.
func TestAnEffortAboveTheModelsOwnTakesLonger(t *testing.T) {
	const longer = AddsEffort | AddsWork
	for _, tc := range []struct {
		model, effort string
		want          Added
	}{
		{"claude-opus-5-5", "medium", AddsEffort}, {"claude-opus-5-5", "high", longer}, {"claude-haiku-5-5", "high", longer},
		{"claude-opus-5-6", "medium", AddsEffort}, {"claude-opus-5-6", "high", longer}, {"us.anthropic.claude-sonnet-5-6", "high", longer},
		{"claude-sonnet-5-6", "medium", AddsEffort}, {"claude-sonnet-5-5", "high", AddsEffort}, {"claude-opus-5", "high", AddsEffort},
		{"claude-fable-5-2", "high", AddsEffort}, {"claude-fable-5-2", "xhigh", longer},
		// Nobody has read yet at which level these work.
		{"claude-opus-5-7", "high", longer}, {"claude-haiku-6", "high", longer}, {"claude-mythos-6", "high", longer}, {"claude-opus-5-7", "medium", AddsEffort},
		{"claude-sonnet-5", "high", AddsEffort}, {"claude-sonnet-5", "max", longer}, {"claude-opus-4-6", "minimal", AddsEffort},
		{"claude-opus-4-6", "xhigh", AddsNothing}, {"claude-haiku-4-5", "max", AddsNothing},
	} {
		req := &ChatCompletionRequest{Model: tc.model, Extra: map[string]json.RawMessage{"reasoning_effort": json.RawMessage(`"` + tc.effort + `"`)}}
		if got := AddsParts(RouteMessages, req); got != tc.want {
			t.Errorf("%s at %s: %d, want %d", tc.model, tc.effort, got, tc.want)
		}
	}
}
