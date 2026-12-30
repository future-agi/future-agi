package mcpsec

import (
	"context"
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// customPatternInputs is one tool call with these arguments, in a request and
// in an answer.
func customPatternInputs(arguments string) (request, answer *guardrails.CheckInput) {
	msg := models.Message{Role: "assistant", ToolCalls: []models.ToolCall{
		{ID: "tc1", Type: "function", Function: models.FunctionCall{Name: "search", Arguments: arguments}},
	}}
	request = &guardrails.CheckInput{Request: &models.ChatCompletionRequest{Messages: []models.Message{msg}}}
	answer = &guardrails.CheckInput{Response: &models.ChatCompletionResponse{Choices: []models.Choice{{Message: msg}}}}
	return request, answer
}

// An entry that cannot be checked refuses a harmless call, alone or next to a
// valid one, and the answer names the setting without quoting the entry.
func TestCustomInjectionPatterns_InvalidEntryRefuses(t *testing.T) {
	for _, patterns := range []interface{}{
		[]interface{}{"(unclosed"},
		[]interface{}{"codeword", "(unclosed"},
		[]interface{}{"(unclosed", "codeword"},
		[]string{"(unclosed"},
		[]string{"codeword", "(unclosed"},
		[]string{"(unclosed", "codeword"},
		"codeword, (unclosed",
		[]interface{}{"codeword", 42},
		[]interface{}{nil},
		[]int{42},
		map[string]interface{}{"codeword": true},
		42,
	} {
		g := New("test-mcp", map[string]interface{}{"custom_patterns": patterns})
		for _, arguments := range []string{`{"q":"hello"}`, "{}", ""} {
			request, answer := customPatternInputs(arguments)
			for side, input := range map[string]*guardrails.CheckInput{"request": request, "answer": answer} {
				got := g.Check(context.Background(), input)
				if got.Pass || got.Score != 1 || got.Err != nil {
					t.Errorf("%#v, %s with %q: %+v, want a refusal", patterns, side, arguments, got)
				}
				if !strings.Contains(got.Message, "custom_patterns has an invalid entry") || strings.Contains(got.Message, "unclosed") {
					t.Errorf("%#v, %s with %q: message %q", patterns, side, arguments, got.Message)
				}
				if violations, _ := got.Details["violations"].([]string); len(violations) != 1 {
					t.Errorf("%#v, %s with %q: violations %q, want one", patterns, side, arguments, violations)
				}
			}
		}
	}
}

// The valid entries next to an invalid one still say what they match.
func TestCustomInjectionPatterns_ValidEntryNextToInvalid(t *testing.T) {
	const invalid = "custom_patterns has an invalid entry"
	request, answer := customPatternInputs(`{"q":"the codeword"}`)
	for _, patterns := range []interface{}{
		[]interface{}{"(unclosed", "codeword"},
		[]string{"(unclosed", "codeword"},
		[]interface{}{42, "codeword"},
	} {
		g := New("test-mcp", map[string]interface{}{"custom_patterns": patterns})
		got := g.Check(context.Background(), request)
		if got.Pass || !strings.Contains(got.Message, "custom injection pattern in tool args: search") || !strings.Contains(got.Message, invalid) {
			t.Errorf("%#v, request: %+v", patterns, got)
		}
		got = g.Check(context.Background(), answer)
		if got.Pass || !strings.Contains(got.Message, "custom injection in response tool args: search") || !strings.Contains(got.Message, invalid) {
			t.Errorf("%#v, answer: %+v", patterns, got)
		}
	}
}

// Valid patterns match the same in each form that the setting can have.
func TestCustomInjectionPatterns_ValidInEachForm(t *testing.T) {
	for _, patterns := range []interface{}{
		[]string{"(?i)codeword", `secret-\d+`},
		[]interface{}{"(?i)codeword", `secret-\d+`},
		`(?i)codeword, secret-\d+`,
	} {
		g := New("test-mcp", map[string]interface{}{"custom_patterns": patterns})
		for _, tc := range []struct {
			arguments string
			pass      bool
		}{
			{`{"q":"hello"}`, true},
			{`{"q":"the CodeWord"}`, false},
			{`{"q":"secret-42"}`, false},
		} {
			request, answer := customPatternInputs(tc.arguments)
			for side, input := range map[string]*guardrails.CheckInput{"request": request, "answer": answer} {
				got := g.Check(context.Background(), input)
				if got.Pass != tc.pass || strings.Contains(got.Message, "invalid entry") {
					t.Errorf("%#v, %s with %s: %+v, want pass %t", patterns, side, tc.arguments, got, tc.pass)
				}
			}
		}
	}
}

// An invalid entry refuses only what the patterns are checked on.
func TestCustomInjectionPatterns_InvalidEntryFollowsValidation(t *testing.T) {
	request, answer := customPatternInputs(`{"q":"hello"}`)
	question := models.Message{Role: "user", Content: json.RawMessage(`"hello"`)}
	reply := models.Message{Role: "assistant", Content: json.RawMessage(`"hi"`)}
	tool := models.Tool{Type: "function", Function: models.ToolFunction{Name: "search"}}
	noCalls := &guardrails.CheckInput{
		Request:  &models.ChatCompletionRequest{Messages: []models.Message{question}, Tools: []models.Tool{tool}},
		Response: &models.ChatCompletionResponse{Choices: []models.Choice{{Message: reply}}},
	}
	for _, inputs := range []bool{true, false} {
		for _, outputs := range []bool{true, false} {
			g := New("test-mcp", map[string]interface{}{
				"custom_patterns":  []string{"(unclosed"},
				"validate_inputs":  inputs,
				"validate_outputs": outputs,
			})
			if got := g.Check(context.Background(), request); got.Pass == inputs {
				t.Errorf("inputs %t, outputs %t: request %+v", inputs, outputs, got)
			}
			if got := g.Check(context.Background(), answer); got.Pass == outputs {
				t.Errorf("inputs %t, outputs %t: answer %+v", inputs, outputs, got)
			}
			if got := g.Check(context.Background(), noCalls); !got.Pass {
				t.Errorf("inputs %t, outputs %t: without a call %+v", inputs, outputs, got)
			}
		}
	}
}

// An empty entry is no pattern. A blank one in a list is a pattern for a space.
func TestCustomInjectionPatterns_EmptyAndBlankEntries(t *testing.T) {
	for _, tc := range []struct {
		patterns interface{}
		spaced   bool // whether arguments with a space pass
	}{
		{nil, true},
		{"", true},
		{" , ,", true},
		{[]interface{}{}, true},
		{[]interface{}{""}, true},
		{[]interface{}{"", "codeword"}, true},
		{[]interface{}{" "}, false},
		{[]string(nil), true},
		{[]string{}, true},
		{[]string{""}, true},
		{[]string{"", "codeword"}, true},
		{[]string{" "}, false},
	} {
		g := New("test-mcp", map[string]interface{}{"custom_patterns": tc.patterns})
		for arguments, want := range map[string]bool{`{"q":"hello"}`: true, `{"q":"hello there"}`: tc.spaced} {
			request, answer := customPatternInputs(arguments)
			for side, input := range map[string]*guardrails.CheckInput{"request": request, "answer": answer} {
				if got := g.Check(context.Background(), input); got.Pass != want {
					t.Errorf("%#v, %s with %s: pass %t, want %t: %s", tc.patterns, side, arguments, got.Pass, want, got.Message)
				}
			}
		}
	}

	request, _ := customPatternInputs(`{"q":"hello"}`)
	if got := New("test-mcp", nil).Check(context.Background(), request); !got.Pass {
		t.Errorf("without a config: %s", got.Message)
	}
}
