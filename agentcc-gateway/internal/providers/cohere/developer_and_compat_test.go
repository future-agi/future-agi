package cohere

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestTranslateRequest_DeveloperRoleMapsToSystem(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "command-a-03-2025",
		Messages: []models.Message{
			{Role: "developer", Content: rawJSON(`"Follow strict JSON rules."`)},
			{Role: "user", Content: rawJSON(`"Hi"`)},
		},
	}

	cr := translateRequest(req)
	if len(cr.Messages) != 2 {
		t.Fatalf("Messages length = %d, want 2", len(cr.Messages))
	}
	if cr.Messages[0].Role != "system" {
		t.Fatalf("Messages[0].Role = %q, want %q", cr.Messages[0].Role, "system")
	}
	if cr.Messages[0].Content != "Follow strict JSON rules." {
		t.Fatalf("Messages[0].Content = %q, want %q", cr.Messages[0].Content, "Follow strict JSON rules.")
	}
}

func TestTranslateRequest_ToolPlanEmptyToolAndJSONSchema(t *testing.T) {
	schema := json.RawMessage(`{"type":"object","properties":{"ok":{"type":"boolean"}},"required":["ok"]}`)
	req := &models.ChatCompletionRequest{
		Model: "command-a-03-2025",
		Messages: []models.Message{
			{Role: "user", Content: rawJSON(`"Check weather"`)},
			{
				Role:    "assistant",
				Content: rawJSON(`"I will check the weather tool."`),
				ToolCalls: []models.ToolCall{{
					ID:   "call_1",
					Type: "function",
					Function: models.FunctionCall{
						Name:      "get_weather",
						Arguments: `{"city":"NYC"}`,
					},
				}},
			},
			{
				Role:       "tool",
				ToolCallID: "call_1",
				Content:    rawJSON(`""`),
			},
		},
		ResponseFormat: &models.ResponseFormat{
			Type:       "json_schema",
			JSONSchema: json.RawMessage(`{"name":"weather_reply","schema":` + string(schema) + `}`),
		},
	}

	cr := translateRequest(req)
	if len(cr.Messages) != 3 {
		t.Fatalf("Messages length = %d, want 3", len(cr.Messages))
	}
	if cr.Messages[1].ToolPlan != "I will check the weather tool." {
		t.Fatalf("Messages[1].ToolPlan = %q, want assistant text in tool_plan", cr.Messages[1].ToolPlan)
	}
	if cr.Messages[1].Content != "" {
		t.Fatalf("Messages[1].Content = %q, want empty content when tool_calls present", cr.Messages[1].Content)
	}
	if len(cr.Messages[2].Parts) == 0 {
		t.Fatalf("Messages[2].Parts empty, want non-empty emptyToolResult payload")
	}
	if cr.ResponseFormat == nil || cr.ResponseFormat.Type != "json_object" || len(cr.ResponseFormat.JSONSchema) == 0 {
		t.Fatalf("ResponseFormat = %+v, want json_object with json_schema", cr.ResponseFormat)
	}
}

func TestPrepareToolRequest_NamedToolChoiceNarrowsToolsAndSetsRequired(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "command-a-03-2025",
		Messages: []models.Message{
			{Role: "user", Content: rawJSON(`"Lookup status"`)},
		},
		Tools: []models.Tool{
			{Type: "function", Function: models.ToolFunction{Name: "get_weather"}},
			{Type: "function", Function: models.ToolFunction{Name: "get_status"}},
		},
		ToolChoice: json.RawMessage(`{"type":"function","function":{"name":"get_status"}}`),
	}

	prepared, err := prepareToolPolicy(req)
	if err != nil {
		t.Fatalf("prepareToolPolicy: %v", err)
	}
	if len(prepared.Tools) != 1 || prepared.Tools[0].Function.Name != "get_status" {
		t.Fatalf("prepared.Tools = %+v, want only get_status", prepared.Tools)
	}
	cr := translateRequest(prepared)
	if cr.ToolChoice != "REQUIRED" {
		t.Fatalf("cr.ToolChoice = %q, want REQUIRED", cr.ToolChoice)
	}
}
