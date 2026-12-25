package anthropic

import (
	"encoding/json"
	"testing"
)

// The blocks beside tool results stay complete and in order, and each tool
// result is a message of its own before them.
func TestUserTurnWithToolResultsBetweenBlocks(t *testing.T) {
	const content = `[{"type":"text","text":"a"},{"type":"tool_result","tool_use_id":"t2","content":"two"},{"type":"text","text":"b"},` +
		`{"type":"tool_result","tool_use_id":"t1","content":"one"},{"type":"tool_result","tool_use_id":"t2","content":"more"},{"type":"image","source":{"type":"base64","media_type":"image/png","data":"AA=="}}]`
	msgs, err := convertMessage(AnthropicMsg{Role: "user", Content: json.RawMessage(content)}, nil)
	if err != nil {
		t.Fatal(err)
	}
	got, _ := json.Marshal(msgs)
	const want = `[{"role":"tool","content":"two\nmore","tool_call_id":"t2"},{"role":"tool","content":"one","tool_call_id":"t1"},` +
		`{"role":"user","content":[{"type":"text","text":"a"},{"type":"text","text":"b"},{"type":"image_url","image_url":{"url":"data:image/png;base64,AA=="}}]}]`
	if string(got) != want {
		t.Fatalf("\n got %s\nwant %s", got, want)
	}
}
