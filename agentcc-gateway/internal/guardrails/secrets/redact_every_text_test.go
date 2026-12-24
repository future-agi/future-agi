package secrets

import (
	"context"
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// The action redact rewrites every text of a message the check reads: its
// content, each text part, and the arguments of the tool calls it makes.
// What the check reads but cannot rewrite is reported as Unwritten. All
// values are synthetic.

var (
	redactAWS = "AKIA" + strings.Repeat("0A1B", 4)
	redactDSN = "postgres://app:synthetic@db.example.com/x"
)

func toolCallInput(arguments ...string) *guardrails.CheckInput {
	m := models.Message{Role: "assistant"}
	for _, a := range arguments {
		m.ToolCalls = append(m.ToolCalls, models.ToolCall{ID: "c", Type: "function", Function: models.FunctionCall{Name: "deploy", Arguments: a}})
	}
	return &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{Model: "gpt-4o", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"deploy it"`)}, m}},
		Action:  guardrails.ActionRedact,
	}
}

func TestSecretsRedact_RewritesToolCallArguments(t *testing.T) {
	pem := `-----BEGIN PRIVATE KEY-----\nMIIsynthetic\n-----END PRIVATE KEY-----`
	for _, tc := range []struct{ name, arguments, want string }{
		{"string", `{"dsn":"` + redactDSN + `","n":2}`, `{"dsn":"[REDACTED:connection_string]","n":2}`},
		{"escaped", `{"dsn":"` + strings.ReplaceAll(redactDSN, "/", `\/`) + `"}`, `{"dsn":"[REDACTED:connection_string]"}`},
		{"nested, white space kept", `{ "env": [ {"id": "` + redactAWS + `"} ] }`, `{ "env": [ {"id": "[REDACTED:aws_access_key]"} ] }`},
		{"in the key", `{"` + redactAWS + `":true}`, `{"[REDACTED:aws_access_key]":true}`},
		{"keyword key, value after it", `{"password":"synthetic-value","user":"app"}`, `{"password":"[REDACTED:password_assign]","user":"app"}`},
		{"keyword key, number", `{"password":1234567890}`, `{"password":"[REDACTED:password_assign]"}`},
		{"two in one value", `{"note":"` + redactAWS + ` and ` + redactDSN + `"}`, `{"note":"[REDACTED:aws_access_key] and [REDACTED:connection_string]"}`},
		{"a whole private key", `{"key":"` + pem + `","n":1}`, `{"key":"[REDACTED:private_key]","n":1}`},
		{"free text", `use ` + redactAWS, `use [REDACTED:aws_access_key]`},
		{"nothing to redact", `{ "a" : "b" }`, `{ "a" : "b" }`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			input := toolCallInput(`{"first":1}`, tc.arguments)
			r := New(nil).Check(context.Background(), input)
			calls := input.Request.Messages[1].ToolCalls
			if got := calls[1].Function.Arguments; got != tc.want {
				t.Fatalf("arguments %s, want %s", got, tc.want)
			}
			if calls[0].Function.Arguments != `{"first":1}` {
				t.Errorf("another call's arguments changed: %s", calls[0].Function.Arguments)
			}
			if strings.HasPrefix(tc.arguments, "{") && !json.Valid([]byte(calls[1].Function.Arguments)) {
				t.Errorf("the arguments are no longer JSON: %s", calls[1].Function.Arguments)
			}
			if r.Pass != (tc.arguments == tc.want) || r.Unwritten {
				t.Errorf("result %+v", r)
			}
			report, _ := json.Marshal(r)
			for _, raw := range []string{redactAWS, redactDSN, "synthetic"} {
				if strings.Contains(string(report), raw) {
					t.Errorf("the report holds %q: %s", raw, report)
				}
			}
		})
	}
}

func TestSecretsRedact_RewritesEveryTextPart(t *testing.T) {
	pem := "-----BEGIN RSA PRIVATE KEY-----\nMIIsynthetic\n"
	for _, tc := range []struct{ name, content, want string }{
		{"keys in another case", `[{"Type":"text","Text":"use ` + redactAWS + `"}]`, `[{"Type":"text","text":"use [REDACTED:aws_access_key]"}]`},
		{"over two parts", `[{"type":"text","text":"the password:"},{"type":"image_url","image_url":{"url":"https://example.invalid/a.png"}},{"type":"text","text":"synthetic-value now"}]`,
			`[{"text":"the [REDACTED:password_assign]","type":"text"},{"type":"image_url","image_url":{"url":"https://example.invalid/a.png"}},{"text":" now","type":"text"}]`},
		{"other fields kept", `[{"type":"text","text":"use ` + redactAWS + `","cache_control":{"type":"ephemeral"}},{"type":"text","text":"now"}]`,
			`[{"cache_control":{"type":"ephemeral"},"text":"use [REDACTED:aws_access_key]","type":"text"},{"type":"text","text":"now"}]`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			input := &guardrails.CheckInput{Action: guardrails.ActionRedact, Request: &models.ChatCompletionRequest{
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(tc.content)}}}}
			New(nil).Check(context.Background(), input)
			if got := string(input.Request.Messages[0].Content); got != tc.want {
				t.Fatalf("content %s, want %s", got, tc.want)
			}
		})
	}

	for _, tc := range []struct{ name, text, want string }{
		{"a whole private key", "key:\n" + pem + "-----END RSA PRIVATE KEY-----\nthanks", "key:\n[REDACTED:private_key]\nthanks"},
		{"a private key cut short", "key:\n" + pem + "MIImore", "key:\n[REDACTED:private_key]"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			input := makeInput(tc.text)
			input.Action = guardrails.ActionRedact
			New(nil).Check(context.Background(), input)
			var got string
			if err := json.Unmarshal(input.Request.Messages[0].Content, &got); err != nil || got != tc.want {
				t.Fatalf("content %q (%v), want %q", got, err, tc.want)
			}
		})
	}
}

// Where a rewrite does not reach, the check says so, and the request's
// redacted texts do not count as such a place.
func TestSecretsRedact_ReportsWhatItCannotRewrite(t *testing.T) {
	message := func(content string) []models.Message {
		return []models.Message{{Role: "user", Content: json.RawMessage(content)}}
	}
	for _, tc := range []struct {
		name    string
		request models.ChatCompletionRequest
		want    bool
	}{
		{"a tool definition", models.ChatCompletionRequest{Messages: message(`"hi"`), Tools: []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "f", Description: "uses " + redactDSN}}}}, true},
		{"a field passed on", models.ChatCompletionRequest{Messages: message(`"hi"`), Extra: map[string]json.RawMessage{"metadata": json.RawMessage(`{"k":"` + redactAWS + `"}`)}}, true},
		{"an image's URL", models.ChatCompletionRequest{Messages: message(`[{"type":"image_url","image_url":{"url":"https://example.invalid/` + redactAWS + `"}}]`)}, true},
		{"escaped JSON in a message", models.ChatCompletionRequest{Messages: message(`"{\"dsn\":\"postgres:\\/\\/app:synthetic@db.example.com\"}"`)}, true},
		{"a text it rewrote", models.ChatCompletionRequest{Messages: message(`"password: ` + redactAWS + `"`), Tools: []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "f"}}}}, false},
		{"JSON it rewrote", models.ChatCompletionRequest{Messages: message(`"{\"dsn\":\"` + redactDSN + `\"}"`)}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := New(nil).Check(context.Background(), &guardrails.CheckInput{Request: &tc.request, Action: guardrails.ActionRedact})
			if r.Pass || r.Unwritten != tc.want {
				t.Fatalf("result %+v, want a match with Unwritten %v", r, tc.want)
			}
		})
	}
}

func TestSecretsBlockWarnLog_ReadArgumentsWithoutRewriting(t *testing.T) {
	for _, action := range []guardrails.Action{guardrails.ActionBlock, guardrails.ActionWarn, guardrails.ActionLog} {
		arguments := `{"dsn":"` + redactDSN + `"}`
		input := toolCallInput(arguments)
		input.Action = action
		r := New(nil).Check(context.Background(), input)
		if r.Pass || r.Unwritten || input.Request.Messages[1].ToolCalls[0].Function.Arguments != arguments {
			t.Errorf("action %v: result %+v, arguments %s", action, r, input.Request.Messages[1].ToolCalls[0].Function.Arguments)
		}
	}
}
