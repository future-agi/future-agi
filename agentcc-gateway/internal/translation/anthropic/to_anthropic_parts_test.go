package anthropic_test

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	anthropictrans "github.com/futureagi/agentcc-gateway/internal/translation/anthropic"
)

func TestResponseFromCanonicalWithMapping_ArrayContentPreservesTextAndThinking(t *testing.T) {
	tr := anthropictrans.New()
	resp := &models.ChatCompletionResponse{
		ID:    "resp-arr-1",
		Model: "mistral-large-4-0",
		Choices: []models.Choice{{
			Index: 0,
			Message: models.Message{
				Role: "assistant",
				Content: json.RawMessage(`[
					{"type":"thinking","thinking":[{"type":"text","text":"Plan tool call."}]},
					{"type":"text","text":"Calling lookup now."},
					{"type":"reference","reference_ids":[1]}
				]`),
				ToolCalls: []models.ToolCall{{
					ID:   "call_1",
					Type: "function",
					Function: models.FunctionCall{
						Name:      "short_name",
						Arguments: `{"q":"test"}`,
					},
				}},
			},
			FinishReason: "tool_calls",
		}},
	}

	b, err := tr.ResponseFromCanonicalWithMapping(resp, map[string]string{
		"short_name": "very_long_original_tool_name_exceeding_sixty_four_characters_total",
	})
	if err != nil {
		t.Fatalf("ResponseFromCanonicalWithMapping: %v", err)
	}

	var out struct {
		Content []struct {
			Type     string `json:"type"`
			Text     string `json:"text"`
			Thinking string `json:"thinking"`
			Name     string `json:"name"`
		} `json:"content"`
	}
	if err := json.Unmarshal(b, &out); err != nil {
		t.Fatalf("unmarshal: %v", err)
	}
	if len(out.Content) != 3 {
		t.Fatalf("expected 3 content blocks (thinking, text, tool_use), got %s", string(b))
	}
	if out.Content[0].Type != "thinking" || out.Content[0].Thinking != "Plan tool call." {
		t.Fatalf("block 0 = %+v, want thinking", out.Content[0])
	}
	if out.Content[1].Type != "text" || out.Content[1].Text != "Calling lookup now." {
		t.Fatalf("block 1 = %+v, want text", out.Content[1])
	}
	if out.Content[2].Type != "tool_use" || out.Content[2].Name != "very_long_original_tool_name_exceeding_sixty_four_characters_total" {
		t.Fatalf("block 2 = %+v, want restored tool name", out.Content[2])
	}
}
