package blocklist

import (
	"context"
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// The action redact rewrites every text of a message the check reads: its
// content, each text part, and the arguments of the tool calls it makes,
// which stay JSON.
func TestBlocklistRedact_RewritesEveryText(t *testing.T) {
	g := New(map[string]interface{}{
		"words":    []interface{}{"bluebird", "blue*heron"},
		"patterns": []interface{}{`CUST-[0-9]{6}`, `account: [0-9]+`},
	})
	for _, tc := range []struct{ name, content, arguments, wantContent, wantArguments string }{
		{"argument value", `"ok"`, `{"q":"the Bluebird","n":2}`, `"ok"`, `{"q":"the [REDACTED:blocklist]","n":2}`},
		{"argument key", `"ok"`, `{"bluebird":[1]}`, `"ok"`, `{"[REDACTED:blocklist]":[1]}`},
		{"over key and value", `"ok"`, `{"account":4711,"n":2}`, `"ok"`, `{"account":"[REDACTED:blocklist]","n":2}`},
		{"escaped argument", `"ok"`, `{"q":"CUST\u002d482910"}`, `"ok"`, `{"q":"[REDACTED:blocklist]"}`},
		{"free text", `"ok"`, `find bluebird`, `"ok"`, `find [REDACTED:blocklist]`},
		{"over two parts", `[{"type":"text","text":"a blue"},{"type":"text","text":"heron flew"}]`, `{}`,
			`[{"text":"a [REDACTED:blocklist]","type":"text"},{"text":" flew","type":"text"}]`, `{}`},
		{"keys in another case", `[{"Type":"text","Text":"bluebird"}]`, `{}`, `[{"Type":"text","text":"[REDACTED:blocklist]"}]`, `{}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			input := &guardrails.CheckInput{Action: guardrails.ActionRedact, Request: &models.ChatCompletionRequest{Messages: []models.Message{
				{Role: "assistant", Content: json.RawMessage(tc.content), ToolCalls: []models.ToolCall{{ID: "c", Type: "function", Function: models.FunctionCall{Name: "f", Arguments: tc.arguments}}}},
			}}}
			r := g.Check(context.Background(), input)
			m := input.Request.Messages[0]
			if r.Pass || string(m.Content) != tc.wantContent || m.ToolCalls[0].Function.Arguments != tc.wantArguments {
				t.Fatalf("result %+v, content %s, arguments %s; want %s and %s", r, m.Content, m.ToolCalls[0].Function.Arguments, tc.wantContent, tc.wantArguments)
			}
		})
	}

	for _, action := range []guardrails.Action{guardrails.ActionBlock, guardrails.ActionWarn, guardrails.ActionLog} {
		input := &guardrails.CheckInput{Action: action, Request: &models.ChatCompletionRequest{Messages: []models.Message{
			{Role: "assistant", ToolCalls: []models.ToolCall{{ID: "c", Type: "function", Function: models.FunctionCall{Name: "f", Arguments: `{"q":"bluebird"}`}}}},
		}}}
		if r := g.Check(context.Background(), input); r.Pass || input.Request.Messages[0].ToolCalls[0].Function.Arguments != `{"q":"bluebird"}` {
			t.Errorf("action %v: result %+v, arguments %s", action, r, input.Request.Messages[0].ToolCalls[0].Function.Arguments)
		}
	}
}
