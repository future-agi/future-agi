package anthropic

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestMiniMaxTranslateRequest_PlainTextAndEmptyAssistantThinking(t *testing.T) {
	p := &Provider{minimax: true}

	t.Run("plain text assistant turn with thinking_blocks and no tool_calls", func(t *testing.T) {
		var req models.ChatCompletionRequest
		raw := `{
			"model": "MiniMax-M3.1-Flash",
			"messages": [
				{"role": "user", "content": "Solve 2+2"},
				{
					"role": "assistant",
					"content": "The answer is 4.",
					"thinking_blocks": [{"type": "thinking", "thinking": "Add 2 and 2", "signature": "sig-1"}]
				},
				{"role": "user", "content": "And 3+3?"}
			]
		}`
		if err := json.Unmarshal([]byte(raw), &req); err != nil {
			t.Fatal(err)
		}
		ar, err := p.translateRequest(&req)
		if err != nil {
			t.Fatalf("translateRequest failed: %v", err)
		}
		if len(ar.Messages) != 3 {
			t.Fatalf("len(ar.Messages) = %d, want 3", len(ar.Messages))
		}
		var blocks []map[string]any
		if err := json.Unmarshal(ar.Messages[1].Content, &blocks); err != nil {
			t.Fatalf("assistant content is not JSON array: %v (%s)", err, string(ar.Messages[1].Content))
		}
		if len(blocks) != 2 {
			t.Fatalf("len(blocks) = %d, want 2: %v", len(blocks), blocks)
		}
		if blocks[0]["type"] != "thinking" || blocks[0]["thinking"] != "Add 2 and 2" || blocks[0]["signature"] != "sig-1" {
			t.Errorf("unexpected thinking block: %v", blocks[0])
		}
		if blocks[1]["type"] != "text" || blocks[1]["text"] != "The answer is 4." {
			t.Errorf("unexpected text block: %v", blocks[1])
		}
	})

	t.Run("plain text assistant turn with reasoning_content and no tool_calls", func(t *testing.T) {
		var req models.ChatCompletionRequest
		raw := `{
			"model": "MiniMax-M3.1-Flash",
			"messages": [
				{"role": "user", "content": "Hello"},
				{"role": "assistant", "content": "Hi there!", "reasoning_content": "Greet the user"},
				{"role": "user", "content": "Next"}
			]
		}`
		if err := json.Unmarshal([]byte(raw), &req); err != nil {
			t.Fatal(err)
		}
		ar, err := p.translateRequest(&req)
		if err != nil {
			t.Fatalf("translateRequest failed: %v", err)
		}
		var blocks []map[string]any
		if err := json.Unmarshal(ar.Messages[1].Content, &blocks); err != nil {
			t.Fatalf("assistant content is not JSON array: %v (%s)", err, string(ar.Messages[1].Content))
		}
		if len(blocks) != 2 {
			t.Fatalf("len(blocks) = %d, want 2: %v", len(blocks), blocks)
		}
		if blocks[0]["type"] != "thinking" || blocks[0]["thinking"] != "Greet the user" {
			t.Errorf("unexpected thinking block: %v", blocks[0])
		}
		if blocks[1]["type"] != "text" || blocks[1]["text"] != "Hi there!" {
			t.Errorf("unexpected text block: %v", blocks[1])
		}
	})

	t.Run("null or empty assistant content with reasoning_content", func(t *testing.T) {
		for _, contentLiteral := range []string{`null`, `""`} {
			var req models.ChatCompletionRequest
			raw := `{
				"model": "MiniMax-M3.1-Flash",
				"messages": [
					{"role": "user", "content": "Check"},
					{"role": "assistant", "content": ` + contentLiteral + `, "reasoning_content": "Silent step"},
					{"role": "user", "content": "Continue"}
				]
			}`
			if err := json.Unmarshal([]byte(raw), &req); err != nil {
				t.Fatal(err)
			}
			ar, err := p.translateRequest(&req)
			if err != nil {
				t.Fatalf("content=%s: translateRequest failed: %v", contentLiteral, err)
			}
			var blocks []map[string]any
			if err := json.Unmarshal(ar.Messages[1].Content, &blocks); err != nil {
				t.Fatalf("content=%s: assistant content is not JSON array: %v (%s)", contentLiteral, err, string(ar.Messages[1].Content))
			}
			if len(blocks) != 1 || blocks[0]["type"] != "thinking" || blocks[0]["thinking"] != "Silent step" {
				t.Errorf("content=%s: unexpected blocks: %v", contentLiteral, blocks)
			}
		}
	})
}
