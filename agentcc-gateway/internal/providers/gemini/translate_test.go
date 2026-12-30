package gemini

import (
	"encoding/json"
	"fmt"
	"log/slog"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	anthropicwire "github.com/futureagi/agentcc-gateway/internal/translation/anthropic"
)

// ---------------------------------------------------------------------------
// helpers
// ---------------------------------------------------------------------------

func ptrFloat64(v float64) *float64 { return &v }
func ptrInt(v int) *int             { return &v }

func mustJSON(v interface{}) json.RawMessage {
	b, err := json.Marshal(v)
	if err != nil {
		panic(err)
	}
	return b
}

// ---------------------------------------------------------------------------
// translateRequest tests
// ---------------------------------------------------------------------------

func TestTranslateRequest_BasicChat(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "gemini-1.5-pro",
		Messages: []models.Message{
			{Role: "user", Content: mustJSON("Hello")},
		},
	}

	gr, model := translateRequest(req)

	if model != "gemini-1.5-pro" {
		t.Errorf("model = %q, want %q", model, "gemini-1.5-pro")
	}
	if len(gr.Contents) != 1 {
		t.Fatalf("contents length = %d, want 1", len(gr.Contents))
	}
	if gr.Contents[0].Role != "user" {
		t.Errorf("role = %q, want %q", gr.Contents[0].Role, "user")
	}
	if len(gr.Contents[0].Parts) != 1 {
		t.Fatalf("parts length = %d, want 1", len(gr.Contents[0].Parts))
	}
	if gr.Contents[0].Parts[0].Text != "Hello" {
		t.Errorf("text = %q, want %q", gr.Contents[0].Parts[0].Text, "Hello")
	}
	if gr.SystemInstruction != nil {
		t.Error("SystemInstruction should be nil for a non-system message")
	}
}

func TestTranslateRequest_SystemInstruction(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "gemini-1.5-pro",
		Messages: []models.Message{
			{Role: "system", Content: mustJSON("You are a helpful assistant.")},
			{Role: "user", Content: mustJSON("Hello")},
		},
	}

	gr, _ := translateRequest(req)

	if gr.SystemInstruction == nil {
		t.Fatal("SystemInstruction should not be nil")
	}
	if len(gr.SystemInstruction.Parts) != 1 {
		t.Fatalf("system parts = %d, want 1", len(gr.SystemInstruction.Parts))
	}
	if gr.SystemInstruction.Parts[0].Text != "You are a helpful assistant." {
		t.Errorf("system text = %q, want %q", gr.SystemInstruction.Parts[0].Text, "You are a helpful assistant.")
	}
	// System messages should be excluded from contents.
	if len(gr.Contents) != 1 {
		t.Fatalf("contents length = %d, want 1 (system excluded)", len(gr.Contents))
	}
	if gr.Contents[0].Role != "user" {
		t.Errorf("contents[0].Role = %q, want %q", gr.Contents[0].Role, "user")
	}
}

func TestTranslateRequest_MultipleSystemMessages(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "gemini-1.5-pro",
		Messages: []models.Message{
			{Role: "system", Content: mustJSON("First instruction.")},
			{Role: "system", Content: mustJSON("Second instruction.")},
			{Role: "user", Content: mustJSON("Hello")},
		},
	}

	gr, _ := translateRequest(req)

	if gr.SystemInstruction == nil {
		t.Fatal("SystemInstruction should not be nil")
	}
	if len(gr.SystemInstruction.Parts) != 2 {
		t.Fatalf("system parts = %d, want 2", len(gr.SystemInstruction.Parts))
	}
	if gr.SystemInstruction.Parts[0].Text != "First instruction." {
		t.Errorf("system text[0] = %q, want %q", gr.SystemInstruction.Parts[0].Text, "First instruction.")
	}
	if gr.SystemInstruction.Parts[1].Text != "Second instruction." {
		t.Errorf("system text[1] = %q, want %q", gr.SystemInstruction.Parts[1].Text, "Second instruction.")
	}
	if len(gr.Contents) != 1 {
		t.Errorf("contents length = %d, want 1", len(gr.Contents))
	}
}

func TestTranslateRequest_MidConversationSystemPreservesSystemPrefix(t *testing.T) {
	turn1 := &models.ChatCompletionRequest{
		Model: "gemini-2.5-flash",
		Messages: []models.Message{
			{Role: "system", Content: mustJSON("Static system prompt.")},
			{Role: "user", Content: mustJSON("Inspect the repository.")},
		},
	}
	turn2 := &models.ChatCompletionRequest{
		Model: "gemini-2.5-flash",
		Messages: []models.Message{
			{Role: "system", Content: mustJSON("Static system prompt.")},
			{Role: "user", Content: mustJSON("Inspect the repository.")},
			{
				Role: "assistant",
				ToolCalls: []models.ToolCall{
					{
						ID:   "call_1",
						Type: "function",
						Function: models.FunctionCall{
							Name:      "read_file",
							Arguments: `{"path":"main.py"}`,
						},
					},
				},
			},
			{Role: "tool", ToolCallID: "call_1", Content: mustJSON("print('ok')")},
			{Role: "system", Content: mustJSON("<budget:token_budget>180000</budget:token_budget>")},
		},
	}

	gr1, _ := translateRequest(turn1)
	gr2, _ := translateRequest(turn2)

	// SystemInstruction must stay byte-identical across turns so Gemini/Vertex
	// implicit prefix caching is not invalidated by mid-conversation reminders.
	sys1, err := json.Marshal(gr1.SystemInstruction)
	if err != nil {
		t.Fatalf("marshal turn1 SystemInstruction: %v", err)
	}
	sys2, err := json.Marshal(gr2.SystemInstruction)
	if err != nil {
		t.Fatalf("marshal turn2 SystemInstruction: %v", err)
	}
	if string(sys1) != string(sys2) {
		t.Fatalf("SystemInstruction mutated across turns:\nturn1: %s\nturn2: %s", sys1, sys2)
	}
	if len(gr2.SystemInstruction.Parts) != 1 || gr2.SystemInstruction.Parts[0].Text != "Static system prompt." {
		t.Fatalf("unexpected SystemInstruction parts: %+v", gr2.SystemInstruction.Parts)
	}

	// The mid-conversation reminder follows the tool result in its own user turn.
	if len(gr2.Contents) != 4 {
		t.Fatalf("contents length = %d, want 4", len(gr2.Contents))
	}
	result, reminder := gr2.Contents[2], gr2.Contents[3]
	if result.Role != "user" || len(result.Parts) != 1 || result.Parts[0].FunctionResponse == nil || result.Parts[0].FunctionResponse.Name != "read_file" {
		t.Errorf("contents[2] = %+v, want only the functionResponse for read_file", result)
	}
	if reminder.Role != "user" || len(reminder.Parts) != 1 || reminder.Parts[0].Text != "<budget:token_budget>180000</budget:token_budget>" {
		t.Errorf("contents[3] = %+v, want only the reminder text", reminder)
	}
}

func TestTranslateRequest_MidConversationSystemAfterAssistantAndBeforeUser(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "gemini-2.5-flash",
		Messages: []models.Message{
			{Role: "system", Content: mustJSON("")},
			{Role: "system", Content: mustJSON("Leading instruction.")},
			{Role: "user", Content: mustJSON("First user turn.")},
			{Role: "assistant", Content: mustJSON("First reply.")},
			{Role: "system", Content: mustJSON("Mid-conversation reminder 1.")},
			{Role: "system", Content: mustJSON("")},
			{Role: "system", Content: mustJSON("Mid-conversation reminder 2.")},
			{Role: "user", Content: mustJSON("Second user turn.")},
			{Role: "assistant", Content: mustJSON("Second reply.")},
			{Role: "system", Content: mustJSON("Trailing reminder.")},
		},
	}

	gr, _ := translateRequest(req)

	if gr.SystemInstruction == nil || len(gr.SystemInstruction.Parts) != 1 {
		t.Fatalf("SystemInstruction = %+v, want 1 leading part", gr.SystemInstruction)
	}
	if gr.SystemInstruction.Parts[0].Text != "Leading instruction." {
		t.Errorf("SystemInstruction.Parts[0].Text = %q, want %q", gr.SystemInstruction.Parts[0].Text, "Leading instruction.")
	}

	// Expected alternating turns:
	// 0: user ("First user turn.")
	// 1: model ("First reply.")
	// 2: user ("Mid-conversation reminder 1.", "Mid-conversation reminder 2.", "Second user turn.")
	// 3: model ("Second reply.")
	// 4: user ("Trailing reminder.")
	if len(gr.Contents) != 5 {
		t.Fatalf("contents length = %d, want 5", len(gr.Contents))
	}
	wantRoles := []string{"user", "model", "user", "model", "user"}
	for i, wantRole := range wantRoles {
		if gr.Contents[i].Role != wantRole {
			t.Errorf("contents[%d].Role = %q, want %q", i, gr.Contents[i].Role, wantRole)
		}
	}
	if len(gr.Contents[2].Parts) != 3 {
		t.Fatalf("contents[2].Parts length = %d, want 3", len(gr.Contents[2].Parts))
	}
	wantTexts := []string{
		"Mid-conversation reminder 1.",
		"Mid-conversation reminder 2.",
		"Second user turn.",
	}
	for i, wantText := range wantTexts {
		if gr.Contents[2].Parts[i].Text != wantText {
			t.Errorf("contents[2].Parts[%d].Text = %q, want %q", i, gr.Contents[2].Parts[i].Text, wantText)
		}
	}
	if len(gr.Contents[4].Parts) != 1 || gr.Contents[4].Parts[0].Text != "Trailing reminder." {
		t.Errorf("contents[4].Parts = %+v, want single trailing reminder text", gr.Contents[4].Parts)
	}
}

func TestTranslateRequest_MidConversationSystemImmediatelyAfterUserCoalesces(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "gemini-2.5-flash",
		Messages: []models.Message{
			{Role: "user", Content: mustJSON("Hello")},
			{Role: "system", Content: mustJSON("Inline constraint.")},
			{Role: "assistant", Content: mustJSON("Understood.")},
		},
	}

	gr, _ := translateRequest(req)

	if gr.SystemInstruction != nil {
		t.Fatalf("SystemInstruction = %+v, want nil when no leading system message", gr.SystemInstruction)
	}
	if len(gr.Contents) != 3 {
		t.Fatalf("contents length = %d, want 3", len(gr.Contents))
	}
	if gr.Contents[0].Role != "user" || len(gr.Contents[0].Parts) != 2 {
		t.Fatalf("contents[0] = %+v, want user with 2 coalesced parts", gr.Contents[0])
	}
	if gr.Contents[0].Parts[0].Text != "Hello" || gr.Contents[0].Parts[1].Text != "Inline constraint." {
		t.Errorf("contents[0].Parts = %+v, want [Hello, Inline constraint.]", gr.Contents[0].Parts)
	}
	if gr.Contents[1].Role != "model" {
		t.Errorf("contents[1].Role = %q, want %q", gr.Contents[1].Role, "model")
	}
	if gr.Contents[2].Role != "user" || len(gr.Contents[2].Parts) != 1 || gr.Contents[2].Parts[0].Text != emptyContentsFallbackText {
		t.Errorf("contents[2] = %+v, want trailing fallback user turn", gr.Contents[2])
	}
}

func TestTranslateRequest_ParallelToolResultsShareOneTurnBeforeMidConversationSystem(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "gemini-2.5-flash",
		Messages: []models.Message{
			{Role: "system", Content: mustJSON("Base system prompt.")},
			{Role: "user", Content: mustJSON("Read two files.")},
			{
				Role: "assistant",
				ToolCalls: []models.ToolCall{
					{
						ID:   "call_a",
						Type: "function",
						Function: models.FunctionCall{
							Name:      "read_file",
							Arguments: `{"path":"a.py"}`,
						},
					},
					{
						ID:   "call_b",
						Type: "function",
						Function: models.FunctionCall{
							Name:      "read_file",
							Arguments: `{"path":"b.py"}`,
						},
					},
				},
			},
			{Role: "tool", ToolCallID: "call_a", Content: mustJSON("a")},
			{Role: "tool", ToolCallID: "call_b", Content: mustJSON("b")},
			{Role: "system", Content: mustJSON("<total_tokens>4200</total_tokens>")},
		},
	}

	gr, _ := translateRequest(req)

	if gr.SystemInstruction == nil || len(gr.SystemInstruction.Parts) != 1 || gr.SystemInstruction.Parts[0].Text != "Base system prompt." {
		t.Fatalf("SystemInstruction = %+v, want only leading system prompt", gr.SystemInstruction)
	}
	if len(gr.Contents) != 4 {
		t.Fatalf("contents length = %d, want 4", len(gr.Contents))
	}
	results, text := gr.Contents[2], gr.Contents[3]
	if results.Role != "user" || len(results.Parts) != 2 || results.Parts[0].FunctionResponse == nil || results.Parts[1].FunctionResponse == nil {
		t.Fatalf("contents[2] = %+v, want one user turn with only the 2 functionResponses", results)
	}
	if text.Role != "user" || len(text.Parts) != 1 || text.Parts[0].Text != "<total_tokens>4200</total_tokens>" {
		t.Errorf("contents[3] = %+v, want only the token reminder", text)
	}
}

func TestTranslateRequest_MidConversationSystemBetweenToolCallAndToolResult(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "gemini-2.5-flash",
		Messages: []models.Message{
			{Role: "system", Content: mustJSON("Base system prompt.")},
			{Role: "user", Content: mustJSON("Inspect both files.")},
			{
				Role: "assistant",
				ToolCalls: []models.ToolCall{
					{
						ID:   "call_1",
						Type: "function",
						Function: models.FunctionCall{
							Name:      "read_file",
							Arguments: `{"path":"a.py"}`,
						},
					},
					{
						ID:   "call_2",
						Type: "function",
						Function: models.FunctionCall{
							Name:      "read_file",
							Arguments: `{"path":"b.py"}`,
						},
					},
				},
			},
			{Role: "system", Content: mustJSON("Inline reminder.")},
			{Role: "tool", ToolCallID: "call_1", Content: mustJSON("a")},
			{Role: "tool", ToolCallID: "call_2", Content: mustJSON("b")},
		},
	}

	gr, _ := translateRequest(req)

	if gr.SystemInstruction == nil || len(gr.SystemInstruction.Parts) != 1 || gr.SystemInstruction.Parts[0].Text != "Base system prompt." {
		t.Fatalf("SystemInstruction = %+v, want leading system prompt only", gr.SystemInstruction)
	}
	if len(gr.Contents) != 4 {
		t.Fatalf("contents length = %d, want 4", len(gr.Contents))
	}
	results, text := gr.Contents[2], gr.Contents[3]
	if results.Role != "user" || len(results.Parts) != 2 || results.Parts[0].FunctionResponse == nil || results.Parts[1].FunctionResponse == nil {
		t.Fatalf("contents[2] = %+v, want one user turn with only the 2 functionResponses", results)
	}
	if text.Role != "user" || len(text.Parts) != 1 || text.Parts[0].Text != "Inline reminder." {
		t.Errorf("contents[3] = %+v, want only the inline reminder", text)
	}
}

func TestTranslateRequest_RoleMapping_AssistantToModel(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "gemini-1.5-pro",
		Messages: []models.Message{
			{Role: "user", Content: mustJSON("Hi")},
			{Role: "assistant", Content: mustJSON("Hello! How can I help?")},
			{Role: "user", Content: mustJSON("Tell me a joke")},
		},
	}

	gr, _ := translateRequest(req)

	if len(gr.Contents) != 3 {
		t.Fatalf("contents length = %d, want 3", len(gr.Contents))
	}
	if gr.Contents[0].Role != "user" {
		t.Errorf("contents[0].Role = %q, want %q", gr.Contents[0].Role, "user")
	}
	if gr.Contents[1].Role != "model" {
		t.Errorf("contents[1].Role = %q, want %q (assistant->model)", gr.Contents[1].Role, "model")
	}
	if gr.Contents[2].Role != "user" {
		t.Errorf("contents[2].Role = %q, want %q", gr.Contents[2].Role, "user")
	}
}

func TestTranslateRequest_GenerationConfig(t *testing.T) {
	temp := 0.7
	topP := 0.9
	maxTokens := 1024

	req := &models.ChatCompletionRequest{
		Model:       "gemini-1.5-pro",
		Messages:    []models.Message{{Role: "user", Content: mustJSON("Hello")}},
		Temperature: &temp,
		TopP:        &topP,
		MaxTokens:   &maxTokens,
		Stop:        mustJSON([]string{"STOP", "END"}),
	}

	gr, _ := translateRequest(req)

	if gr.GenerationConfig == nil {
		t.Fatal("GenerationConfig should not be nil")
	}
	gc := gr.GenerationConfig
	if gc.Temperature == nil || *gc.Temperature != 0.7 {
		t.Errorf("Temperature = %v, want 0.7", gc.Temperature)
	}
	if gc.TopP == nil || *gc.TopP != 0.9 {
		t.Errorf("TopP = %v, want 0.9", gc.TopP)
	}
	if gc.MaxOutputTokens == nil || *gc.MaxOutputTokens != 1024 {
		t.Errorf("MaxOutputTokens = %v, want 1024", gc.MaxOutputTokens)
	}
	if len(gc.StopSequences) != 2 {
		t.Fatalf("StopSequences length = %d, want 2", len(gc.StopSequences))
	}
	if gc.StopSequences[0] != "STOP" || gc.StopSequences[1] != "END" {
		t.Errorf("StopSequences = %v, want [STOP END]", gc.StopSequences)
	}
}

func TestTranslateRequest_MaxCompletionTokensFallback(t *testing.T) {
	maxCompTokens := 2048
	req := &models.ChatCompletionRequest{
		Model:               "gemini-1.5-pro",
		Messages:            []models.Message{{Role: "user", Content: mustJSON("Hi")}},
		MaxCompletionTokens: &maxCompTokens,
	}

	gr, _ := translateRequest(req)

	if gr.GenerationConfig.MaxOutputTokens == nil || *gr.GenerationConfig.MaxOutputTokens != 2048 {
		t.Errorf("MaxOutputTokens = %v, want 2048 (from MaxCompletionTokens)",
			gr.GenerationConfig.MaxOutputTokens)
	}
}

func TestTranslateRequest_MaxTokensTakesPrecedence(t *testing.T) {
	maxTokens := 512
	maxCompTokens := 2048
	req := &models.ChatCompletionRequest{
		Model:               "gemini-1.5-pro",
		Messages:            []models.Message{{Role: "user", Content: mustJSON("Hi")}},
		MaxTokens:           &maxTokens,
		MaxCompletionTokens: &maxCompTokens,
	}

	gr, _ := translateRequest(req)

	if gr.GenerationConfig.MaxOutputTokens == nil || *gr.GenerationConfig.MaxOutputTokens != 512 {
		t.Errorf("MaxOutputTokens = %v, want 512 (MaxTokens takes precedence)",
			gr.GenerationConfig.MaxOutputTokens)
	}
}

func TestTranslateRequest_StopSingleString(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model:    "gemini-1.5-pro",
		Messages: []models.Message{{Role: "user", Content: mustJSON("Hi")}},
		Stop:     mustJSON("HALT"),
	}

	gr, _ := translateRequest(req)

	if len(gr.GenerationConfig.StopSequences) != 1 {
		t.Fatalf("StopSequences length = %d, want 1", len(gr.GenerationConfig.StopSequences))
	}
	if gr.GenerationConfig.StopSequences[0] != "HALT" {
		t.Errorf("StopSequences[0] = %q, want %q", gr.GenerationConfig.StopSequences[0], "HALT")
	}
}

func TestTranslateRequest_Tools(t *testing.T) {
	params := json.RawMessage(`{"type":"object","properties":{"location":{"type":"string"}}}`)
	req := &models.ChatCompletionRequest{
		Model:    "gemini-1.5-pro",
		Messages: []models.Message{{Role: "user", Content: mustJSON("What is the weather?")}},
		Tools: []models.Tool{
			{
				Type: "function",
				Function: models.ToolFunction{
					Name:        "get_weather",
					Description: "Get current weather",
					Parameters:  params,
				},
			},
		},
	}

	gr, _ := translateRequest(req)

	if len(gr.Tools) != 1 {
		t.Fatalf("Tools length = %d, want 1", len(gr.Tools))
	}
	if len(gr.Tools[0].FunctionDeclarations) != 1 {
		t.Fatalf("FunctionDeclarations length = %d, want 1", len(gr.Tools[0].FunctionDeclarations))
	}
	decl := gr.Tools[0].FunctionDeclarations[0]
	if decl.Name != "get_weather" {
		t.Errorf("Name = %q, want %q", decl.Name, "get_weather")
	}
	if decl.Description != "Get current weather" {
		t.Errorf("Description = %q, want %q", decl.Description, "Get current weather")
	}
	if string(decl.ParametersJSONSchema) != string(params) {
		t.Errorf("ParametersJSONSchema = %s, want %s", decl.ParametersJSONSchema, params)
	}
}

func TestTranslateRequest_NormalizesJSONToolSchemaForGemini(t *testing.T) {
	params := json.RawMessage(`{
		"$schema": "https://json-schema.org/draft/2020-12/schema",
		"type": "object",
		"properties": {
			"name": {"type": ["string", "null"]},
			"options": {
				"type": ["object", "null"],
				"propertyNames": {"pattern": "^[a-z]+$"},
				"properties": {
					"limit": {"type": ["integer", "null"], "exclusiveMinimum": 0},
					"labels": {
						"type": ["array", "null"],
						"items": {"type": ["string", "null"]}
					}
				}
			}
		}
	}`)
	req := &models.ChatCompletionRequest{
		Model:    "gemini-3.7-flash",
		Messages: []models.Message{{Role: "user", Content: mustJSON("Inspect the agent")}},
		Tools: []models.Tool{{
			Type: "function",
			Function: models.ToolFunction{
				Name:       "inspect_agent",
				Parameters: params,
			},
		}},
	}

	gr, _ := translateRequest(req)

	got := string(gr.Tools[0].FunctionDeclarations[0].ParametersJSONSchema)
	sent, _ := models.GeminiToolSchema(params, false)
	want := string(sent)
	if got != want {
		t.Errorf("ParametersJSONSchema = %s, want %s", got, want)
	}
}

func TestTranslateRequest_ToolsSkipNonFunction(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model:    "gemini-1.5-pro",
		Messages: []models.Message{{Role: "user", Content: mustJSON("Hi")}},
		Tools: []models.Tool{
			{
				Type: "retrieval",
				Function: models.ToolFunction{
					Name: "some_retrieval",
				},
			},
			{
				Type: "function",
				Function: models.ToolFunction{
					Name:        "real_func",
					Description: "A real function",
				},
			},
		},
	}

	gr, _ := translateRequest(req)

	if len(gr.Tools) != 1 {
		t.Fatalf("Tools length = %d, want 1", len(gr.Tools))
	}
	if len(gr.Tools[0].FunctionDeclarations) != 1 {
		t.Fatalf("FunctionDeclarations length = %d, want 1", len(gr.Tools[0].FunctionDeclarations))
	}
	if gr.Tools[0].FunctionDeclarations[0].Name != "real_func" {
		t.Errorf("Name = %q, want %q", gr.Tools[0].FunctionDeclarations[0].Name, "real_func")
	}
}

func TestTranslateRequest_ToolsRemoveUnsupportedVertexSchemaKeywords(t *testing.T) {
	params := json.RawMessage(`{"$schema":"https://json-schema.org/draft/2020-12/schema","type":"object","properties":{"count":{"type":"integer","exclusiveMinimum":0},"labels":{"type":"object","propertyNames":{"type":"string"}}}}`)
	req := &models.ChatCompletionRequest{
		Model:    "gemini-3.7-flash",
		Messages: []models.Message{{Role: "user", Content: mustJSON("Use a tool")}},
		Tools: []models.Tool{{
			Type:     "function",
			Function: models.ToolFunction{Name: "claude_builtin", Parameters: params},
		}},
	}

	gr, _ := translateRequest(req)
	got := string(gr.Tools[0].FunctionDeclarations[0].ParametersJSONSchema)
	for _, unsupported := range []string{"$schema", "exclusiveMinimum", "propertyNames"} {
		if strings.Contains(got, unsupported) {
			t.Errorf("Parameters still contain unsupported keyword %q: %s", unsupported, got)
		}
	}
	if !strings.Contains(got, `"count"`) || !strings.Contains(got, `"labels"`) {
		t.Errorf("Parameters lost supported properties: %s", got)
	}
}

func TestTranslateRequest_ResponseFormatJSON(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model:          "gemini-1.5-pro",
		Messages:       []models.Message{{Role: "user", Content: mustJSON("Give me JSON")}},
		ResponseFormat: &models.ResponseFormat{Type: "json_object"},
	}

	gr, _ := translateRequest(req)

	if gr.GenerationConfig.ResponseMimeType != "application/json" {
		t.Errorf("ResponseMimeType = %q, want %q", gr.GenerationConfig.ResponseMimeType, "application/json")
	}
}

func TestTranslateRequest_JSONSchema(t *testing.T) {
	// json_schema with a schema wrapper object -> should extract inner schema and set ResponseMimeType.
	schema := json.RawMessage(`{"name":"person","schema":{"type":"object","properties":{"name":{"type":"string"},"age":{"type":"integer"}},"required":["name","age"]}}`)
	req := &models.ChatCompletionRequest{
		Model:    "gemini-1.5-pro",
		Messages: []models.Message{{Role: "user", Content: mustJSON("Give me structured data")}},
		ResponseFormat: &models.ResponseFormat{
			Type:       "json_schema",
			JSONSchema: schema,
		},
	}

	gr, _ := translateRequest(req)

	if gr.GenerationConfig.ResponseMimeType != "application/json" {
		t.Errorf("ResponseMimeType = %q, want %q", gr.GenerationConfig.ResponseMimeType, "application/json")
	}
	if gr.GenerationConfig.ResponseSchema == nil {
		t.Fatal("ResponseSchema should not be nil")
	}

	// The inner schema should be extracted from the wrapper.
	var parsedSchema map[string]interface{}
	if err := json.Unmarshal(gr.GenerationConfig.ResponseSchema, &parsedSchema); err != nil {
		t.Fatalf("failed to unmarshal ResponseSchema: %v", err)
	}
	if parsedSchema["type"] != "object" {
		t.Errorf("ResponseSchema type = %v, want %q", parsedSchema["type"], "object")
	}
	props, ok := parsedSchema["properties"].(map[string]interface{})
	if !ok {
		t.Fatal("ResponseSchema should have properties")
	}
	if _, hasName := props["name"]; !hasName {
		t.Error("ResponseSchema properties should include 'name'")
	}
	if _, hasAge := props["age"]; !hasAge {
		t.Error("ResponseSchema properties should include 'age'")
	}
}

func TestTranslateRequest_JSONSchema_WithoutSchemaWrapper(t *testing.T) {
	// json_schema where the JSONSchema itself IS the schema (no nested "schema" key).
	// Should fall through and use the entire JSONSchema as ResponseSchema.
	rawSchema := json.RawMessage(`{"type":"object","properties":{"color":{"type":"string"}}}`)
	req := &models.ChatCompletionRequest{
		Model:    "gemini-1.5-pro",
		Messages: []models.Message{{Role: "user", Content: mustJSON("Give me data")}},
		ResponseFormat: &models.ResponseFormat{
			Type:       "json_schema",
			JSONSchema: rawSchema,
		},
	}

	gr, _ := translateRequest(req)

	if gr.GenerationConfig.ResponseMimeType != "application/json" {
		t.Errorf("ResponseMimeType = %q, want %q", gr.GenerationConfig.ResponseMimeType, "application/json")
	}
	if gr.GenerationConfig.ResponseSchema == nil {
		t.Fatal("ResponseSchema should not be nil")
	}

	var parsedSchema map[string]interface{}
	if err := json.Unmarshal(gr.GenerationConfig.ResponseSchema, &parsedSchema); err != nil {
		t.Fatalf("failed to unmarshal ResponseSchema: %v", err)
	}
	if parsedSchema["type"] != "object" {
		t.Errorf("ResponseSchema type = %v, want %q", parsedSchema["type"], "object")
	}
}

func TestTranslateRequest_JSONSchema_EmptySchema(t *testing.T) {
	// json_schema with empty JSONSchema field -> ResponseMimeType set but no ResponseSchema.
	req := &models.ChatCompletionRequest{
		Model:    "gemini-1.5-pro",
		Messages: []models.Message{{Role: "user", Content: mustJSON("Give me JSON")}},
		ResponseFormat: &models.ResponseFormat{
			Type: "json_schema",
		},
	}

	gr, _ := translateRequest(req)

	if gr.GenerationConfig.ResponseMimeType != "application/json" {
		t.Errorf("ResponseMimeType = %q, want %q", gr.GenerationConfig.ResponseMimeType, "application/json")
	}
	if gr.GenerationConfig.ResponseSchema != nil {
		t.Errorf("ResponseSchema should be nil when JSONSchema is empty, got %s", string(gr.GenerationConfig.ResponseSchema))
	}
}

func TestTranslateRequest_JSONObject_PreservedBehavior(t *testing.T) {
	// Existing json_object behavior should be preserved (no ResponseSchema).
	req := &models.ChatCompletionRequest{
		Model:          "gemini-1.5-pro",
		Messages:       []models.Message{{Role: "user", Content: mustJSON("Give me JSON")}},
		ResponseFormat: &models.ResponseFormat{Type: "json_object"},
	}

	gr, _ := translateRequest(req)

	if gr.GenerationConfig.ResponseMimeType != "application/json" {
		t.Errorf("ResponseMimeType = %q, want %q", gr.GenerationConfig.ResponseMimeType, "application/json")
	}
	if gr.GenerationConfig.ResponseSchema != nil {
		t.Errorf("ResponseSchema should be nil for json_object, got %s", string(gr.GenerationConfig.ResponseSchema))
	}
}

func TestTranslateRequest_ResponseFormatText(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model:          "gemini-1.5-pro",
		Messages:       []models.Message{{Role: "user", Content: mustJSON("Hello")}},
		ResponseFormat: &models.ResponseFormat{Type: "text"},
	}

	gr, _ := translateRequest(req)

	if gr.GenerationConfig.ResponseMimeType != "" {
		t.Errorf("ResponseMimeType = %q, want empty for type=text", gr.GenerationConfig.ResponseMimeType)
	}
}

func TestTranslateRequest_ModelNameWithPrefix(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model:    "google/gemini-1.5-pro",
		Messages: []models.Message{{Role: "user", Content: mustJSON("Hello")}},
	}

	_, model := translateRequest(req)

	if model != "gemini-1.5-pro" {
		t.Errorf("model = %q, want %q (prefix stripped)", model, "gemini-1.5-pro")
	}
}

func TestTranslateRequest_BlankUserTurns(t *testing.T) {
	for _, tc := range []struct {
		name     string
		messages []models.Message
		want     string
	}{
		{"trailing", []models.Message{
			{Role: "user", Content: mustJSON("hi")},
			{Role: "assistant", Content: mustJSON("hello")},
			{Role: "user", Content: mustJSON("")},
		}, `[{"role":"user","parts":[{"text":"hi"}]},{"role":"model","parts":[{"text":"hello"}]},{"role":"user","parts":[{"text":"."}]}]`},
		{"after system", []models.Message{
			{Role: "system", Content: mustJSON("Be helpful")},
			{Role: "user", Content: mustJSON("")},
			{Role: "assistant", Content: mustJSON("Hi, how can I help?")},
			{Role: "user", Content: mustJSON("Help me")},
		}, `[{"role":"model","parts":[{"text":"Hi, how can I help?"}]},{"role":"user","parts":[{"text":"Help me"}]}]`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			gr, _ := translateRequest(&models.ChatCompletionRequest{Messages: tc.messages})
			if got := string(mustJSON(gr.Contents)); got != tc.want {
				t.Errorf("contents = %s, want %s", got, tc.want)
			}
		})
	}
}

func TestTranslateRequest_EmptyMessages(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model:    "gemini-1.5-pro",
		Messages: []models.Message{},
	}

	gr, model := translateRequest(req)

	if model != "gemini-1.5-pro" {
		t.Errorf("model = %q, want %q", model, "gemini-1.5-pro")
	}
	if len(gr.Contents) != 1 || gr.Contents[0].Role != "user" || len(gr.Contents[0].Parts) != 1 || gr.Contents[0].Parts[0].Text != emptyContentsFallbackText {
		t.Errorf("contents = %+v, want single minimal user turn %q", gr.Contents, emptyContentsFallbackText)
	}
	if gr.SystemInstruction != nil {
		t.Error("SystemInstruction should be nil for empty messages")
	}
	assertNoEmptyMarshalledParts(t, gr)
}

func TestTranslateRequest_NilGenerationFields(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model:    "gemini-1.5-pro",
		Messages: []models.Message{{Role: "user", Content: mustJSON("Hi")}},
	}

	gr, _ := translateRequest(req)

	if gr.GenerationConfig == nil {
		t.Fatal("GenerationConfig should not be nil even with no config fields")
	}
	if gr.GenerationConfig.Temperature != nil {
		t.Errorf("Temperature = %v, want nil", gr.GenerationConfig.Temperature)
	}
	if gr.GenerationConfig.TopP != nil {
		t.Errorf("TopP = %v, want nil", gr.GenerationConfig.TopP)
	}
	if gr.GenerationConfig.MaxOutputTokens != nil {
		t.Errorf("MaxOutputTokens = %v, want nil", gr.GenerationConfig.MaxOutputTokens)
	}
}

// ---------------------------------------------------------------------------
// translateMessage tests
// ---------------------------------------------------------------------------

func TestTranslateMessage_UserMessage(t *testing.T) {
	msg := models.Message{
		Role:    "user",
		Content: mustJSON("Hello there"),
	}

	gc := translateMessage(msg, nil)

	if gc.Role != "user" {
		t.Errorf("Role = %q, want %q", gc.Role, "user")
	}
	if len(gc.Parts) != 1 {
		t.Fatalf("Parts length = %d, want 1", len(gc.Parts))
	}
	if gc.Parts[0].Text != "Hello there" {
		t.Errorf("Text = %q, want %q", gc.Parts[0].Text, "Hello there")
	}
}

func TestTranslateMessage_AssistantToModel(t *testing.T) {
	msg := models.Message{
		Role:    "assistant",
		Content: mustJSON("I can help with that."),
	}

	gc := translateMessage(msg, nil)

	if gc.Role != "model" {
		t.Errorf("Role = %q, want %q (assistant->model)", gc.Role, "model")
	}
	if len(gc.Parts) != 1 {
		t.Fatalf("Parts length = %d, want 1", len(gc.Parts))
	}
	if gc.Parts[0].Text != "I can help with that." {
		t.Errorf("Text = %q, want %q", gc.Parts[0].Text, "I can help with that.")
	}
}

func TestTranslateMessage_ToolResult(t *testing.T) {
	msg := models.Message{
		Role:    "tool",
		Name:    "get_weather",
		Content: mustJSON("72°F and sunny"),
	}

	gc := translateMessage(msg, nil)

	if gc.Role != "user" {
		t.Errorf("Role = %q, want %q (tool -> user for function responses)", gc.Role, "user")
	}
	if len(gc.Parts) != 1 {
		t.Fatalf("Parts length = %d, want 1", len(gc.Parts))
	}
	if gc.Parts[0].FunctionResponse == nil {
		t.Fatal("FunctionResponse should not be nil")
	}
	if gc.Parts[0].FunctionResponse.Name != "get_weather" {
		t.Errorf("FunctionResponse.Name = %q, want %q", gc.Parts[0].FunctionResponse.Name, "get_weather")
	}
	// Verify the response wraps the result.
	var resp map[string]interface{}
	if err := json.Unmarshal(gc.Parts[0].FunctionResponse.Response, &resp); err != nil {
		t.Fatalf("failed to unmarshal FunctionResponse.Response: %v", err)
	}
	if result, ok := resp["result"]; !ok {
		t.Error("FunctionResponse.Response missing 'result' key")
	} else if result != "72°F and sunny" {
		t.Errorf("result = %v, want %q", result, "72°F and sunny")
	}
}

func TestTranslateMessage_ToolResult_ResolvesNameFromIDMap(t *testing.T) {
	// A spec-compliant OpenAI tool message may omit Name and carry only the
	// tool_call_id. functionResponse.Name must still resolve to the real
	// function name via the id->name map built from the assistant turn.
	msg := models.Message{
		Role:       "tool",
		ToolCallID: "call_0::sig::abc123",
		Content:    mustJSON("72°F and sunny"),
	}
	names := map[string]string{"call_0::sig::abc123": "get_weather"}

	gc := translateMessage(msg, names)

	if gc.Parts[0].FunctionResponse == nil {
		t.Fatal("FunctionResponse should not be nil")
	}
	if got := gc.Parts[0].FunctionResponse.Name; got != "get_weather" {
		t.Errorf("FunctionResponse.Name = %q, want %q (resolved via id->name map)", got, "get_weather")
	}
}

func TestTranslateMessage_ToolResult_StemFallbackStripsSignature(t *testing.T) {
	// With no Name and no map entry, the name falls back to the id stem with
	// the smuggled thoughtSignature stripped — never the raw "call_0::sig::..".
	msg := models.Message{
		Role:       "tool",
		ToolCallID: "call_0::sig::abc123",
		Content:    mustJSON("ok"),
	}

	gc := translateMessage(msg, nil)

	if got := gc.Parts[0].FunctionResponse.Name; got != "call_0" {
		t.Errorf("FunctionResponse.Name = %q, want %q (stem, signature stripped)", got, "call_0")
	}
}

func TestTranslateMessage_AssistantWithToolCalls(t *testing.T) {
	msg := models.Message{
		Role:    "assistant",
		Content: mustJSON("Let me check the weather."),
		ToolCalls: []models.ToolCall{
			{
				ID:   "call_123",
				Type: "function",
				Function: models.FunctionCall{
					Name:      "get_weather",
					Arguments: `{"location":"NYC"}`,
				},
			},
		},
	}

	gc := translateMessage(msg, nil)

	if gc.Role != "model" {
		t.Errorf("Role = %q, want %q", gc.Role, "model")
	}
	// Should have text part first, then function call part.
	if len(gc.Parts) != 2 {
		t.Fatalf("Parts length = %d, want 2 (text + function call)", len(gc.Parts))
	}
	// First part should be text.
	if gc.Parts[0].Text != "Let me check the weather." {
		t.Errorf("Parts[0].Text = %q, want %q", gc.Parts[0].Text, "Let me check the weather.")
	}
	// Second part should be function call.
	if gc.Parts[1].FunctionCall == nil {
		t.Fatal("Parts[1].FunctionCall should not be nil")
	}
	if gc.Parts[1].FunctionCall.Name != "get_weather" {
		t.Errorf("FunctionCall.Name = %q, want %q", gc.Parts[1].FunctionCall.Name, "get_weather")
	}
	var args map[string]string
	if err := json.Unmarshal(gc.Parts[1].FunctionCall.Args, &args); err != nil {
		t.Fatalf("failed to unmarshal FunctionCall.Args: %v", err)
	}
	if args["location"] != "NYC" {
		t.Errorf("args[location] = %q, want %q", args["location"], "NYC")
	}
}

func TestTranslateMessage_AssistantWithMultipleToolCalls(t *testing.T) {
	msg := models.Message{
		Role: "assistant",
		ToolCalls: []models.ToolCall{
			{
				ID:   "call_1",
				Type: "function",
				Function: models.FunctionCall{
					Name:      "search",
					Arguments: `{"query":"golang"}`,
				},
			},
			{
				ID:   "call_2",
				Type: "function",
				Function: models.FunctionCall{
					Name:      "translate",
					Arguments: `{"text":"hello","lang":"es"}`,
				},
			},
		},
	}

	gc := translateMessage(msg, nil)

	if gc.Role != "model" {
		t.Errorf("Role = %q, want %q", gc.Role, "model")
	}
	// No text content, just two function calls.
	if len(gc.Parts) != 2 {
		t.Fatalf("Parts length = %d, want 2", len(gc.Parts))
	}
	if gc.Parts[0].FunctionCall == nil || gc.Parts[0].FunctionCall.Name != "search" {
		t.Errorf("Parts[0] should be search function call")
	}
	if gc.Parts[1].FunctionCall == nil || gc.Parts[1].FunctionCall.Name != "translate" {
		t.Errorf("Parts[1] should be translate function call")
	}
}

func TestTranslateMessage_EmptyContent(t *testing.T) {
	tests := []struct {
		name     string
		role     string
		wantRole string
		content  json.RawMessage
	}{
		{name: "nil content", role: "user", wantRole: "user", content: nil},
		{name: "empty string", role: "user", wantRole: "user", content: json.RawMessage(`""`)},
		{name: "null content", role: "user", wantRole: "user", content: json.RawMessage(`null`)},
		{name: "empty array", role: "user", wantRole: "user", content: json.RawMessage(`[]`)},
		{name: "array with empty text", role: "user", wantRole: "user", content: json.RawMessage(`[{"type":"text","text":""}]`)},
		{name: "array with only unusable media", role: "user", wantRole: "user", content: json.RawMessage(`[{"type":"image_url","image_url":{"url":""}}]`)},
		{name: "empty assistant reply", role: "assistant", wantRole: "model", content: json.RawMessage(`""`)},
	}

	for _, testCase := range tests {
		t.Run(testCase.name, func(t *testing.T) {
			gc := translateMessage(models.Message{Role: testCase.role, Content: testCase.content}, nil)
			if gc.Role != testCase.wantRole {
				t.Errorf("Role = %q, want %q", gc.Role, testCase.wantRole)
			}
			if len(gc.Parts) != 0 {
				t.Fatalf("Parts = %+v, want empty slice", gc.Parts)
			}
			encoded, err := json.Marshal(gc)
			if err != nil {
				t.Fatalf("json.Marshal(gc) error = %v", err)
			}
			if strings.Contains(string(encoded), `"parts":[{}]`) || strings.Contains(string(encoded), `{}`) {
				t.Errorf("marshalled message contains empty part object: %s", encoded)
			}
		})
	}
}

func TestGeminiPart_MarshalRejectsEmptyPart(t *testing.T) {
	invalidParts := []struct {
		name string
		part geminiPart
	}{
		{name: "zero value", part: geminiPart{}},
		{name: "empty text", part: geminiPart{Text: ""}},
		{name: "thought without text", part: geminiPart{Thought: true}},
		{name: "signature without data", part: geminiPart{ThoughtSignature: "sig"}},
	}
	for _, testCase := range invalidParts {
		t.Run(testCase.name, func(t *testing.T) {
			encoded, err := json.Marshal(testCase.part)
			if err == nil {
				t.Fatalf("json.Marshal(%+v) succeeded with %s, want error", testCase.part, encoded)
			}
		})
	}

	valid := geminiPart{Text: "hello"}
	encoded, err := json.Marshal(valid)
	if err != nil {
		t.Fatalf("json.Marshal(valid) error = %v", err)
	}
	if string(encoded) != `{"text":"hello"}` {
		t.Errorf("json.Marshal(valid) = %s, want %s", encoded, `{"text":"hello"}`)
	}
}

func holdsFunctionResponse(parts []json.RawMessage) bool {
	return slices.ContainsFunc(parts, func(raw json.RawMessage) bool {
		var part struct {
			FunctionResponse json.RawMessage `json:"functionResponse"`
		}
		return json.Unmarshal(raw, &part) == nil && part.FunctionResponse != nil
	})
}

func assertNoEmptyMarshalledParts(t *testing.T, gr *geminiRequest) {
	t.Helper()
	encoded, err := json.Marshal(gr)
	if err != nil {
		t.Fatalf("json.Marshal(geminiRequest) error = %v", err)
	}
	raw := string(encoded)
	if strings.Contains(raw, `"parts":[{}]`) {
		t.Fatalf("marshalled request contains empty parts object: %s", raw)
	}
	if strings.Contains(raw, `"parts":[]`) {
		t.Fatalf("marshalled request contains empty parts array: %s", raw)
	}
	var decoded struct {
		Contents []struct {
			Role  string            `json:"role"`
			Parts []json.RawMessage `json:"parts"`
		} `json:"contents"`
	}
	if err := json.Unmarshal(encoded, &decoded); err != nil {
		t.Fatalf("json.Unmarshal(encoded) error = %v", err)
	}
	if len(decoded.Contents) == 0 {
		t.Fatalf("decoded contents is empty: %s", raw)
	}
	for contentIdx, content := range decoded.Contents {
		if len(content.Parts) == 0 {
			t.Errorf("contents[%d] has no parts: %s", contentIdx, raw)
		}
		// Text after a functionResponse turn is the one place a role repeats.
		if contentIdx > 0 && decoded.Contents[contentIdx-1].Role == content.Role &&
			!(content.Role == "user" && holdsFunctionResponse(decoded.Contents[contentIdx-1].Parts) && !holdsFunctionResponse(content.Parts)) {
			t.Errorf("contents[%d] and contents[%d] share role %q: %s", contentIdx-1, contentIdx, content.Role, raw)
		}
		for partIdx, part := range content.Parts {
			if strings.TrimSpace(string(part)) == "{}" {
				t.Errorf("contents[%d].parts[%d] is empty {}: %s", contentIdx, partIdx, raw)
			}
		}
	}
}

func TestTranslateRequest_EmptyContentAndMerging(t *testing.T) {
	type expectedTurn struct {
		role  string
		parts []string
	}
	toolCall := []models.ToolCall{{
		ID:   "call_1",
		Type: "function",
		Function: models.FunctionCall{
			Name:      "lookup",
			Arguments: `{"id":"1"}`,
		},
	}}

	describeParts := func(parts []geminiPart) []string {
		out := make([]string, 0, len(parts))
		for _, part := range parts {
			switch {
			case part.FunctionCall != nil:
				out = append(out, "fc:"+part.FunctionCall.Name)
			case part.FunctionResponse != nil:
				out = append(out, "fr:"+part.FunctionResponse.Name)
			case part.InlineData != nil:
				out = append(out, "inline:"+part.InlineData.MimeType)
			case part.FileData != nil:
				out = append(out, "file:"+part.FileData.FileURI)
			default:
				out = append(out, "text:"+part.Text)
			}
		}
		return out
	}

	tests := []struct {
		name       string
		messages   []models.Message
		wantSystem []string
		wantTurns  []expectedTurn
	}{
		{
			name:      "empty user string at contents[0] falls back to dot",
			messages:  []models.Message{{Role: "user", Content: json.RawMessage(`""`)}},
			wantTurns: []expectedTurn{{role: "user", parts: []string{"text:."}}},
		},
		{
			name:      "null user content falls back to dot",
			messages:  []models.Message{{Role: "user", Content: json.RawMessage(`null`)}},
			wantTurns: []expectedTurn{{role: "user", parts: []string{"text:."}}},
		},
		{
			name:      "empty array user content falls back to dot",
			messages:  []models.Message{{Role: "user", Content: json.RawMessage(`[]`)}},
			wantTurns: []expectedTurn{{role: "user", parts: []string{"text:."}}},
		},
		{
			name:      "array with only empty text falls back to dot",
			messages:  []models.Message{{Role: "user", Content: json.RawMessage(`[{"type":"text","text":""},{"type":"text","text":""}]`)}},
			wantTurns: []expectedTurn{{role: "user", parts: []string{"text:."}}},
		},
		{
			name:      "array with only unusable media falls back to dot",
			messages:  []models.Message{{Role: "user", Content: json.RawMessage(`[{"type":"image_url","image_url":{"url":""}},{"type":"input_audio","input_audio":{"data":"","format":"wav"}}]`)}},
			wantTurns: []expectedTurn{{role: "user", parts: []string{"text:."}}},
		},
		{
			name: "leading system and empty user at contents[0] keeps system and adds dot",
			messages: []models.Message{
				{Role: "system", Content: mustJSON("You are a voice agent.")},
				{Role: "user", Content: json.RawMessage(`""`)},
			},
			wantSystem: []string{"text:You are a voice agent."},
			wantTurns:  []expectedTurn{{role: "user", parts: []string{"text:."}}},
		},
		{
			name:       "system-only request adds minimal user turn",
			messages:   []models.Message{{Role: "system", Content: mustJSON("Only system.")}},
			wantSystem: []string{"text:Only system."},
			wantTurns:  []expectedTurn{{role: "user", parts: []string{"text:."}}},
		},
		{
			name: "all empty user and assistant turns fall back to dot",
			messages: []models.Message{
				{Role: "user", Content: json.RawMessage(`""`)},
				{Role: "assistant", Content: json.RawMessage(`null`)},
				{Role: "user", Content: json.RawMessage(`[]`)},
			},
			wantTurns: []expectedTurn{{role: "user", parts: []string{"text:."}}},
		},
		{
			name: "empty user at contents[0] before real user is dropped without dot",
			messages: []models.Message{
				{Role: "user", Content: json.RawMessage(`""`)},
				{Role: "user", Content: mustJSON("Hello")},
			},
			wantTurns: []expectedTurn{{role: "user", parts: []string{"text:Hello"}}},
		},
		{
			name: "empty assistant reply at contents[4] trailing is dropped",
			messages: []models.Message{
				{Role: "user", Content: mustJSON("u0")},
				{Role: "assistant", Content: mustJSON("a1")},
				{Role: "user", Content: mustJSON("u2")},
				{Role: "assistant", Content: mustJSON("a3")},
				{Role: "assistant", Content: json.RawMessage(`""`)},
			},
			wantTurns: []expectedTurn{
				{role: "user", parts: []string{"text:u0"}},
				{role: "model", parts: []string{"text:a1"}},
				{role: "user", parts: []string{"text:u2"}},
				{role: "model", parts: []string{"text:a3"}},
				{role: "user", parts: []string{"text:."}},
			},
		},
		{
			name: "empty assistant reply at contents[4] merges surrounding users",
			messages: []models.Message{
				{Role: "user", Content: mustJSON("u0")},
				{Role: "assistant", ToolCalls: toolCall},
				{Role: "tool", ToolCallID: "call_1", Content: mustJSON("found")},
				{Role: "user", Content: mustJSON("u3")},
				{Role: "assistant", Content: json.RawMessage(`null`)},
				{Role: "user", Content: mustJSON("u5")},
			},
			wantTurns: []expectedTurn{
				{role: "user", parts: []string{"text:u0"}},
				{role: "model", parts: []string{"fc:lookup"}},
				{role: "user", parts: []string{"fr:lookup"}},
				{role: "user", parts: []string{"text:u3", "text:u5"}},
			},
		},
		{
			name: "empty user between assistant turns merges models",
			messages: []models.Message{
				{Role: "user", Content: mustJSON("u0")},
				{Role: "assistant", Content: mustJSON("a1")},
				{Role: "user", Content: json.RawMessage(`[{"type":"text","text":""}]`)},
				{Role: "assistant", Content: mustJSON("a2")},
			},
			wantTurns: []expectedTurn{
				{role: "user", parts: []string{"text:u0"}},
				{role: "model", parts: []string{"text:a1", "text:a2"}},
				{role: "user", parts: []string{"text:."}},
			},
		},
		{
			name: "empty assistant with tool calls and empty tool result are kept",
			messages: []models.Message{
				{Role: "user", Content: mustJSON("call tool")},
				{Role: "assistant", Content: json.RawMessage(`""`), ToolCalls: toolCall},
				{Role: "tool", ToolCallID: "call_1", Content: json.RawMessage(`""`)},
			},
			wantTurns: []expectedTurn{
				{role: "user", parts: []string{"text:call tool"}},
				{role: "model", parts: []string{"fc:lookup"}},
				{role: "user", parts: []string{"fr:lookup"}},
			},
		},
		{
			name: "mid-conversation system message before empty user turn has no empty part",
			messages: []models.Message{
				{Role: "user", Content: mustJSON("hi")},
				{Role: "assistant", Content: mustJSON("hello")},
				{Role: "system", Content: mustJSON("reminder")},
				{Role: "user", Content: json.RawMessage(`""`)},
			},
			wantTurns: []expectedTurn{
				{role: "user", parts: []string{"text:hi"}},
				{role: "model", parts: []string{"text:hello"}},
				{role: "user", parts: []string{"text:reminder"}},
			},
		},
		{
			name: "mid-conversation system message between empty user turns has no empty part",
			messages: []models.Message{
				{Role: "user", Content: mustJSON("hi")},
				{Role: "assistant", Content: mustJSON("hello")},
				{Role: "user", Content: json.RawMessage(`null`)},
				{Role: "system", Content: mustJSON("reminder")},
				{Role: "user", Content: json.RawMessage(`[]`)},
			},
			wantTurns: []expectedTurn{
				{role: "user", parts: []string{"text:hi"}},
				{role: "model", parts: []string{"text:hello"}},
				{role: "user", parts: []string{"text:reminder"}},
			},
		},
		{
			name: "mid-conversation system with empty user before tool result keeps tool response first",
			messages: []models.Message{
				{Role: "user", Content: mustJSON("hi")},
				{Role: "assistant", ToolCalls: toolCall},
				{Role: "system", Content: mustJSON("reminder")},
				{Role: "user", Content: json.RawMessage(`""`)},
				{Role: "tool", ToolCallID: "call_1", Content: mustJSON("ok")},
			},
			wantTurns: []expectedTurn{
				{role: "user", parts: []string{"text:hi"}},
				{role: "model", parts: []string{"fc:lookup"}},
				{role: "user", parts: []string{"fr:lookup"}},
				{role: "user", parts: []string{"text:reminder"}},
			},
		},
		{
			name: "leading system prefix stays intact when empty user precedes mid-conversation system",
			messages: []models.Message{
				{Role: "system", Content: mustJSON("Static prefix")},
				{Role: "user", Content: json.RawMessage(`""`)},
				{Role: "system", Content: mustJSON("Dynamic note")},
				{Role: "user", Content: mustJSON("Actual question")},
			},
			wantSystem: []string{"text:Static prefix"},
			wantTurns:  []expectedTurn{{role: "user", parts: []string{"text:Dynamic note", "text:Actual question"}}},
		},
		{
			name: "mixed empty text and valid image keeps only image",
			messages: []models.Message{
				{Role: "user", Content: json.RawMessage(`[{"type":"text","text":""},{"type":"image_url","image_url":{"url":"data:image/png;base64,iVBORw0KGgo="}}]`)},
			},
			wantTurns: []expectedTurn{{role: "user", parts: []string{"inline:image/png"}}},
		},
	}

	for _, testCase := range tests {
		t.Run(testCase.name, func(t *testing.T) {
			gr, _ := translateRequest(&models.ChatCompletionRequest{
				Model:    "gemini-3-flash-preview",
				Messages: testCase.messages,
			})
			assertNoEmptyMarshalledParts(t, gr)

			if len(testCase.wantSystem) == 0 {
				if gr.SystemInstruction != nil {
					t.Errorf("SystemInstruction = %+v, want nil", gr.SystemInstruction)
				}
			} else if gr.SystemInstruction == nil || !slices.Equal(describeParts(gr.SystemInstruction.Parts), testCase.wantSystem) {
				t.Errorf("SystemInstruction = %+v, want %v", gr.SystemInstruction, testCase.wantSystem)
			}

			if len(gr.Contents) != len(testCase.wantTurns) {
				t.Fatalf("contents length = %d, want %d (%+v)", len(gr.Contents), len(testCase.wantTurns), gr.Contents)
			}
			for i, wantTurn := range testCase.wantTurns {
				gotTurn := gr.Contents[i]
				if gotTurn.Role != wantTurn.role {
					t.Errorf("contents[%d].Role = %q, want %q", i, gotTurn.Role, wantTurn.role)
				}
				if gotParts := describeParts(gotTurn.Parts); !slices.Equal(gotParts, wantTurn.parts) {
					t.Errorf("contents[%d].Parts = %v, want %v", i, gotParts, wantTurn.parts)
				}
			}
		})
	}
}

// Gemini refuses a request that ends in one user turn holding both a
// functionResponse and text, and accepts the two as separate turns.
func TestTranslateRequest_FunctionResponseTurnTakesNoText(t *testing.T) {
	call := func(ids ...string) models.Message {
		msg := models.Message{Role: "assistant", Content: mustJSON("Looking it up.")}
		for _, id := range ids {
			msg.ToolCalls = append(msg.ToolCalls, models.ToolCall{
				ID:       id,
				Type:     "function",
				Function: models.FunctionCall{Name: id, Arguments: `{}`},
			})
		}
		return msg
	}
	result := func(id string) models.Message {
		return models.Message{Role: "tool", ToolCallID: id, Content: mustJSON("ok")}
	}
	text := func(role, content string) models.Message {
		return models.Message{Role: role, Content: mustJSON(content)}
	}
	ask := text("user", "ask")

	for _, tc := range []struct {
		name     string
		messages []models.Message
		want     []string
		// badHistory marks a history with a result that answers no call, where
		// two user turns can follow each other in any order.
		badHistory bool
	}{
		{
			name:     "user message after a tool result",
			messages: []models.Message{ask, call("a"), result("a"), text("user", "next")},
			want:     []string{"user: ask", "model: Looking it up. fc:a", "user: fr:a", "user: next"},
		},
		{
			name:     "user message that is the name of the part kind",
			messages: []models.Message{ask, call("a"), result("a"), text("user", "functionResponse")},
			want:     []string{"user: ask", "model: Looking it up. fc:a", "user: fr:a", "user: functionResponse"},
		},
		{
			name:     "user message after parallel tool results",
			messages: []models.Message{ask, call("a", "b"), result("a"), result("b"), text("user", "next")},
			want:     []string{"user: ask", "model: Looking it up. fc:a fc:b", "user: fr:a fr:b", "user: next"},
		},
		{
			name:     "the same turns when more history follows",
			messages: []models.Message{ask, call("a"), result("a"), text("user", "next"), text("assistant", "done"), text("user", "thanks")},
			want:     []string{"user: ask", "model: Looking it up. fc:a", "user: fr:a", "user: next", "model: done", "user: thanks"},
		},
		{
			name:     "system reminder after a tool result",
			messages: []models.Message{ask, call("a"), result("a"), text("system", "reminder")},
			want:     []string{"user: ask", "model: Looking it up. fc:a", "user: fr:a", "user: reminder"},
		},
		{
			name:     "system reminder between a call and its result",
			messages: []models.Message{ask, call("a"), text("system", "reminder"), result("a")},
			want:     []string{"user: ask", "model: Looking it up. fc:a", "user: fr:a", "user: reminder"},
		},
		{
			name:     "system reminder between parallel results",
			messages: []models.Message{ask, call("a", "b"), result("a"), text("system", "reminder"), result("b")},
			want:     []string{"user: ask", "model: Looking it up. fc:a fc:b", "user: fr:a fr:b", "user: reminder"},
		},
		{
			name:     "system reminder and user message after a tool result",
			messages: []models.Message{ask, call("a"), result("a"), text("system", "reminder"), text("user", "next")},
			want:     []string{"user: ask", "model: Looking it up. fc:a", "user: fr:a", "user: reminder next"},
		},
		{
			name: "two rounds with system reminders inside them",
			messages: []models.Message{
				ask,
				call("a"), text("system", "one"), result("a"),
				call("b", "c"), result("b"), text("system", "two"), result("c"),
				text("user", "next"),
			},
			want: []string{
				"user: ask",
				"model: Looking it up. fc:a", "user: fr:a", "user: one",
				"model: Looking it up. fc:b fc:c", "user: fr:b fr:c", "user: two next",
			},
		},
		// A history cut off above the assistant's call: there is no call to
		// put the result after, so it keeps the caller's order.
		{
			name:       "tool result with only user text before it",
			messages:   []models.Message{ask, result("a")},
			want:       []string{"user: ask", "user: fr:a"},
			badHistory: true,
		},
		{
			name:       "tool result after a reply that made no call",
			messages:   []models.Message{ask, text("assistant", "hi"), text("user", "more"), result("a")},
			want:       []string{"user: ask", "model: hi", "user: more", "user: fr:a"},
			badHistory: true,
		},
		{
			name:       "extra result straight after the call was answered",
			messages:   []models.Message{ask, call("a"), result("a"), result("b")},
			want:       []string{"user: ask", "model: Looking it up. fc:a", "user: fr:a fr:b"},
			badHistory: true,
		},
		{
			name:       "extra result after the call was answered and the user spoke",
			messages:   []models.Message{ask, call("a"), result("a"), text("user", "next"), result("b")},
			want:       []string{"user: ask", "model: Looking it up. fc:a", "user: fr:a", "user: next", "user: fr:b"},
			badHistory: true,
		},
		{
			name:       "the same with an empty assistant reply in between",
			messages:   []models.Message{ask, call("a"), result("a"), text("user", "next"), text("assistant", ""), result("b")},
			want:       []string{"user: ask", "model: Looking it up. fc:a", "user: fr:a", "user: next", "user: fr:b"},
			badHistory: true,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			gr, _ := translateRequest(&models.ChatCompletionRequest{Messages: tc.messages})
			if !tc.badHistory {
				assertNoEmptyMarshalledParts(t, gr)
			}

			got := make([]string, 0, len(gr.Contents))
			for _, turn := range gr.Contents {
				line := turn.Role + ":"
				for _, part := range turn.Parts {
					switch {
					case part.FunctionCall != nil:
						line += " fc:" + part.FunctionCall.Name
					case part.FunctionResponse != nil:
						line += " fr:" + part.FunctionResponse.Name
					default:
						line += " " + part.Text
					}
				}
				got = append(got, line)
			}
			if !slices.Equal(got, tc.want) {
				t.Errorf("turns =\n%q\nwant\n%q", got, tc.want)
			}
		})
	}
}

// The call keeps its thought signature, and its result its name, when the text
// after the result takes a turn of its own.
func TestTranslateRequest_SignedCallBeforeSeparateText(t *testing.T) {
	const signature = "c2lnbmF0dXJl"
	id := packToolCallID("call_a", signature)

	gr, _ := translateRequest(&models.ChatCompletionRequest{Messages: []models.Message{
		{Role: "user", Content: mustJSON("ask")},
		{Role: "assistant", ToolCalls: []models.ToolCall{{ID: id, Type: "function", Function: models.FunctionCall{Name: "lookup", Arguments: `{}`}}}},
		{Role: "tool", ToolCallID: id, Content: mustJSON("ok")},
		{Role: "user", Content: mustJSON("next")},
	}})

	assertNoEmptyMarshalledParts(t, gr)
	if len(gr.Contents) != 4 {
		t.Fatalf("contents length = %d, want 4", len(gr.Contents))
	}
	if got := gr.Contents[1].Parts[0].ThoughtSignature; got != signature {
		t.Errorf("thoughtSignature = %q, want %q", got, signature)
	}
	if got := gr.Contents[2].Parts[0].FunctionResponse; got == nil || got.Name != "lookup" {
		t.Errorf("contents[2].parts[0] = %+v, want the functionResponse for lookup", gr.Contents[2].Parts[0])
	}
}

// ---------------------------------------------------------------------------
// translateVisionContent tests
// ---------------------------------------------------------------------------

func TestTranslateVisionContent_Gemini_WithImages(t *testing.T) {
	content := json.RawMessage(`[
		{"type":"text","text":"What is in this image?"},
		{"type":"image_url","image_url":{"url":"data:image/png;base64,iVBORw0KGgo="}}
	]`)

	parts := translateVisionContent(content)
	if parts == nil {
		t.Fatal("expected non-nil parts for content with images")
	}
	if len(parts) != 2 {
		t.Fatalf("parts length = %d, want 2", len(parts))
	}

	// First part: text.
	if parts[0].Text != "What is in this image?" {
		t.Errorf("parts[0].Text = %q, want %q", parts[0].Text, "What is in this image?")
	}
	if parts[0].InlineData != nil {
		t.Error("parts[0].InlineData should be nil for text part")
	}

	// Second part: inline data.
	if parts[1].InlineData == nil {
		t.Fatal("parts[1].InlineData should not be nil")
	}
	if parts[1].InlineData.MimeType != "image/png" {
		t.Errorf("InlineData.MimeType = %q, want %q", parts[1].InlineData.MimeType, "image/png")
	}
	if parts[1].InlineData.Data != "iVBORw0KGgo=" {
		t.Errorf("InlineData.Data = %q, want %q", parts[1].InlineData.Data, "iVBORw0KGgo=")
	}
}

func TestTranslateVisionContent_Gemini_MultipleImages(t *testing.T) {
	content := json.RawMessage(`[
		{"type":"text","text":"Compare these images"},
		{"type":"image_url","image_url":{"url":"data:image/png;base64,abc="}},
		{"type":"image_url","image_url":{"url":"data:image/jpeg;base64,xyz="}}
	]`)

	parts := translateVisionContent(content)
	if parts == nil {
		t.Fatal("expected non-nil parts")
	}
	if len(parts) != 3 {
		t.Fatalf("parts length = %d, want 3", len(parts))
	}
	if parts[0].Text != "Compare these images" {
		t.Errorf("parts[0].Text = %q, want %q", parts[0].Text, "Compare these images")
	}
	if parts[1].InlineData == nil || parts[1].InlineData.MimeType != "image/png" {
		t.Errorf("parts[1] should be image/png inline data")
	}
	if parts[2].InlineData == nil || parts[2].InlineData.MimeType != "image/jpeg" {
		t.Errorf("parts[2] should be image/jpeg inline data")
	}
}

func TestTranslateVisionContent_Gemini_HTTPUrl(t *testing.T) {
	// Gemini supports fileUri for remote images, so HTTP URLs are forwarded
	// as a fileData part with the inferred MIME type.
	content := json.RawMessage(`[
		{"type":"text","text":"What is this?"},
		{"type":"image_url","image_url":{"url":"https://example.com/image.png"}}
	]`)

	parts := translateVisionContent(content)
	if parts == nil {
		t.Fatal("expected non-nil parts (has image_url)")
	}
	if len(parts) != 2 {
		t.Fatalf("parts length = %d, want 2 (text + fileData)", len(parts))
	}
	if parts[0].Text != "What is this?" {
		t.Errorf("parts[0].Text = %q, want %q", parts[0].Text, "What is this?")
	}
	if parts[1].FileData == nil {
		t.Fatal("expected parts[1].FileData to be set for HTTP URL")
	}
	if parts[1].FileData.FileURI != "https://example.com/image.png" {
		t.Errorf("FileURI = %q, want the source URL", parts[1].FileData.FileURI)
	}
	if parts[1].FileData.MimeType == "" {
		t.Errorf("MimeType should be inferred from the .png extension")
	}
}

// The “file“ content block used to only accept “file_id“ (a URL).
// Callers (OpenAI-format chat completion with inline PDFs) send a
// “file_data“ data URI instead, which must be translated into a Gemini
// inlineData part rather than silently dropped.
func TestTranslateVisionContent_Gemini_FileDataInlinePdf(t *testing.T) {
	content := json.RawMessage(`[
		{"type":"text","text":"Summarise this doc"},
		{"type":"file","file":{"file_data":"data:application/pdf;base64,JVBERi0x","filename":"doc.pdf"}}
	]`)

	parts := translateVisionContent(content)
	if parts == nil {
		t.Fatal("expected non-nil parts (has file block)")
	}
	if len(parts) != 2 {
		t.Fatalf("parts length = %d, want 2 (text + inlineData)", len(parts))
	}
	if parts[1].InlineData == nil {
		t.Fatal("expected parts[1].InlineData to be set for inline file_data")
	}
	if parts[1].InlineData.MimeType != "application/pdf" {
		t.Errorf("InlineData.MimeType = %q, want application/pdf", parts[1].InlineData.MimeType)
	}
	if parts[1].InlineData.Data != "JVBERi0x" {
		t.Errorf("InlineData.Data = %q, want the base64 payload", parts[1].InlineData.Data)
	}
}

// Remote files via “file_id“ should still be forwarded as a fileData
// part (with default MIME type fallback when “format“ is absent).
func TestTranslateVisionContent_Gemini_FileIDWithDefaultMime(t *testing.T) {
	content := json.RawMessage(`[
		{"type":"file","file":{"file_id":"https://example.com/doc.pdf"}}
	]`)
	parts := translateVisionContent(content)
	if len(parts) != 1 || parts[0].FileData == nil {
		t.Fatalf("expected 1 fileData part, got %+v", parts)
	}
	if parts[0].FileData.FileURI != "https://example.com/doc.pdf" {
		t.Errorf("FileURI = %q, want the source URL", parts[0].FileData.FileURI)
	}
	// Missing ``format`` → permissive fallback so Gemini still sees the file.
	if parts[0].FileData.MimeType != "application/octet-stream" {
		t.Errorf("MimeType = %q, want application/octet-stream fallback", parts[0].FileData.MimeType)
	}
}

func TestTranslateVisionContent_Gemini_NoImages(t *testing.T) {
	content := json.RawMessage(`[{"type":"text","text":"Just text"}]`)

	parts := translateVisionContent(content)
	if parts != nil {
		t.Errorf("expected nil for text-only content array, got %d parts", len(parts))
	}
}

func TestTranslateVisionContent_Gemini_EmptyContent(t *testing.T) {
	parts := translateVisionContent(nil)
	if parts != nil {
		t.Errorf("expected nil for nil content, got %d parts", len(parts))
	}
}

func TestTranslateVisionContent_Gemini_InvalidJSON(t *testing.T) {
	parts := translateVisionContent(json.RawMessage(`{not valid`))
	if parts != nil {
		t.Errorf("expected nil for invalid JSON, got %d parts", len(parts))
	}
}

// ---------------------------------------------------------------------------
// parseImageURLToPart tests
// ---------------------------------------------------------------------------

func TestParseImageURLToPart_DataURI(t *testing.T) {
	part := parseImageURLToPart("data:image/png;base64,iVBORw0KGgo=")
	if part == nil {
		t.Fatal("expected non-nil part")
	}
	if part.InlineData == nil {
		t.Fatal("expected InlineData to be set")
	}
	if part.InlineData.MimeType != "image/png" {
		t.Errorf("MimeType = %q, want %q", part.InlineData.MimeType, "image/png")
	}
	if part.InlineData.Data != "iVBORw0KGgo=" {
		t.Errorf("Data = %q, want %q", part.InlineData.Data, "iVBORw0KGgo=")
	}
}

func TestParseImageURLToPart_DataURI_JPEG(t *testing.T) {
	part := parseImageURLToPart("data:image/jpeg;base64,/9j/4AAQ")
	if part == nil {
		t.Fatal("expected non-nil part")
	}
	if part.InlineData == nil {
		t.Fatal("expected InlineData to be set")
	}
	if part.InlineData.MimeType != "image/jpeg" {
		t.Errorf("MimeType = %q, want %q", part.InlineData.MimeType, "image/jpeg")
	}
	if part.InlineData.Data != "/9j/4AAQ" {
		t.Errorf("Data = %q, want %q", part.InlineData.Data, "/9j/4AAQ")
	}
}

func TestParseImageURLToPart_HTTPUrl_ReturnsFileData(t *testing.T) {
	part := parseImageURLToPart("https://example.com/image.png")
	if part == nil {
		t.Fatal("expected non-nil part for HTTP URL")
	}
	if part.FileData == nil {
		t.Fatal("expected FileData to be set for HTTP URL")
	}
	if part.FileData.FileURI != "https://example.com/image.png" {
		t.Errorf("FileURI = %q, want %q", part.FileData.FileURI, "https://example.com/image.png")
	}
	if part.FileData.MimeType != "image/png" {
		t.Errorf("MimeType = %q, want %q", part.FileData.MimeType, "image/png")
	}
}

func TestParseImageURLToPart_HTTPUrl_JPEG(t *testing.T) {
	part := parseImageURLToPart("https://example.com/photo.jpg")
	if part == nil {
		t.Fatal("expected non-nil part")
	}
	if part.FileData == nil {
		t.Fatal("expected FileData to be set")
	}
	if part.FileData.MimeType != "image/jpeg" {
		t.Errorf("MimeType = %q, want %q", part.FileData.MimeType, "image/jpeg")
	}
}

func TestParseImageURLToPart_HTTPUrl_WithQueryParams(t *testing.T) {
	part := parseImageURLToPart("https://example.com/photo.webp?width=100&height=100")
	if part == nil {
		t.Fatal("expected non-nil part")
	}
	if part.FileData == nil {
		t.Fatal("expected FileData to be set")
	}
	if part.FileData.MimeType != "image/webp" {
		t.Errorf("MimeType = %q, want %q", part.FileData.MimeType, "image/webp")
	}
}

func TestParseImageURLToPart_HTTPUrl_NoExtension(t *testing.T) {
	part := parseImageURLToPart("https://example.com/image")
	if part == nil {
		t.Fatal("expected non-nil part")
	}
	if part.FileData == nil {
		t.Fatal("expected FileData to be set")
	}
	// Default MIME type for unknown extension.
	if part.FileData.MimeType != "image/jpeg" {
		t.Errorf("MimeType = %q, want %q (default)", part.FileData.MimeType, "image/jpeg")
	}
}

func TestParseImageURLToPart_InvalidDataURI(t *testing.T) {
	// No semicolon -> parseDataURI returns empty data -> nil.
	part := parseImageURLToPart("data:image/png")
	if part != nil {
		t.Errorf("expected nil for invalid data URI, got %+v", part)
	}
}

func TestParseImageURLToPart_EmptyData(t *testing.T) {
	// Data URI with empty base64 data -> nil.
	part := parseImageURLToPart("data:image/gif;base64,")
	if part != nil {
		t.Errorf("expected nil for empty data, got %+v", part)
	}
}

func TestParseImageURLToPart_UnknownScheme(t *testing.T) {
	part := parseImageURLToPart("ftp://example.com/image.png")
	if part != nil {
		t.Errorf("expected nil for ftp URL, got %+v", part)
	}
}

// ---------------------------------------------------------------------------
// parseDataURI tests (Gemini)
// ---------------------------------------------------------------------------

func TestParseDataURI_Gemini_PNG(t *testing.T) {
	mediaType, data := parseDataURI("data:image/png;base64,iVBORw0KGgo=")
	if mediaType != "image/png" {
		t.Errorf("mediaType = %q, want %q", mediaType, "image/png")
	}
	if data != "iVBORw0KGgo=" {
		t.Errorf("data = %q, want %q", data, "iVBORw0KGgo=")
	}
}

func TestParseDataURI_Gemini_JPEG(t *testing.T) {
	mediaType, data := parseDataURI("data:image/jpeg;base64,/9j/4AAQ")
	if mediaType != "image/jpeg" {
		t.Errorf("mediaType = %q, want %q", mediaType, "image/jpeg")
	}
	if data != "/9j/4AAQ" {
		t.Errorf("data = %q, want %q", data, "/9j/4AAQ")
	}
}

func TestParseDataURI_Gemini_NoSemicolon(t *testing.T) {
	mediaType, data := parseDataURI("data:image/png")
	if mediaType != "" {
		t.Errorf("mediaType = %q, want empty", mediaType)
	}
	if data != "" {
		t.Errorf("data = %q, want empty", data)
	}
}

// ---------------------------------------------------------------------------
// translateMessage with vision content tests (Gemini)
// ---------------------------------------------------------------------------

func TestTranslateMessage_Gemini_VisionContent_ImageOnly(t *testing.T) {
	// When content has only image_url parts (no text), extractTextContent returns ""
	// and the vision path is taken.
	msg := models.Message{
		Role: "user",
		Content: json.RawMessage(`[
			{"type":"image_url","image_url":{"url":"data:image/png;base64,iVBORw0KGgo="}}
		]`),
	}

	gc := translateMessage(msg, nil)

	if gc.Role != "user" {
		t.Errorf("Role = %q, want %q", gc.Role, "user")
	}
	if len(gc.Parts) != 1 {
		t.Fatalf("Parts length = %d, want 1", len(gc.Parts))
	}
	if gc.Parts[0].InlineData == nil {
		t.Fatal("Parts[0].InlineData should not be nil")
	}
	if gc.Parts[0].InlineData.MimeType != "image/png" {
		t.Errorf("InlineData.MimeType = %q, want %q", gc.Parts[0].InlineData.MimeType, "image/png")
	}
	if gc.Parts[0].InlineData.Data != "iVBORw0KGgo=" {
		t.Errorf("InlineData.Data = %q, want %q", gc.Parts[0].InlineData.Data, "iVBORw0KGgo=")
	}
}

func TestTranslateMessage_Gemini_VisionContent_WithText(t *testing.T) {
	// When content has both text and image_url parts, the vision path handles both.
	msg := models.Message{
		Role: "user",
		Content: json.RawMessage(`[
			{"type":"text","text":"Describe this image"},
			{"type":"image_url","image_url":{"url":"data:image/png;base64,iVBORw0KGgo="}}
		]`),
	}

	gc := translateMessage(msg, nil)

	if gc.Role != "user" {
		t.Errorf("Role = %q, want %q", gc.Role, "user")
	}
	// Vision path preserves both text and image parts.
	if len(gc.Parts) != 2 {
		t.Fatalf("Parts length = %d, want 2 (text + image)", len(gc.Parts))
	}
	if gc.Parts[0].Text != "Describe this image" {
		t.Errorf("Parts[0].Text = %q, want %q", gc.Parts[0].Text, "Describe this image")
	}
	if gc.Parts[1].InlineData == nil {
		t.Fatal("Parts[1].InlineData is nil, want non-nil")
	}
	if gc.Parts[1].InlineData.MimeType != "image/png" {
		t.Errorf("Parts[1].InlineData.MimeType = %q, want %q", gc.Parts[1].InlineData.MimeType, "image/png")
	}
}

func TestTranslateMessage_Gemini_VisionContent_TextOnlyFallback(t *testing.T) {
	// Content array with only text should use extractTextContent path, not vision.
	msg := models.Message{
		Role:    "user",
		Content: json.RawMessage(`[{"type":"text","text":"Just a text message"}]`),
	}

	gc := translateMessage(msg, nil)

	if gc.Role != "user" {
		t.Errorf("Role = %q, want %q", gc.Role, "user")
	}
	if len(gc.Parts) != 1 {
		t.Fatalf("Parts length = %d, want 1", len(gc.Parts))
	}
	if gc.Parts[0].Text != "Just a text message" {
		t.Errorf("Parts[0].Text = %q, want %q", gc.Parts[0].Text, "Just a text message")
	}
}

// ---------------------------------------------------------------------------
// translateResponse tests
// ---------------------------------------------------------------------------

func TestTranslateResponse_TextResponse(t *testing.T) {
	resp := &geminiResponse{
		Candidates: []geminiCandidate{
			{
				Content: geminiContent{
					Parts: []geminiPart{
						{Text: "Hello! I'm Gemini."},
					},
				},
				FinishReason: "STOP",
			},
		},
		UsageMetadata: &geminiUsageMetadata{
			PromptTokenCount:     usageCount(10),
			CandidatesTokenCount: usageCount(5),
			TotalTokenCount:      15,
		},
	}

	result := translateResponse(resp, "gemini-1.5-pro")

	if result.Object != "chat.completion" {
		t.Errorf("Object = %q, want %q", result.Object, "chat.completion")
	}
	if result.Model != "gemini-1.5-pro" {
		t.Errorf("Model = %q, want %q", result.Model, "gemini-1.5-pro")
	}
	if !strings.HasPrefix(result.ID, "gen-") {
		t.Errorf("ID = %q, want prefix %q", result.ID, "gen-")
	}
	if result.Created == 0 {
		t.Error("Created should be non-zero")
	}
	if len(result.Choices) != 1 {
		t.Fatalf("Choices length = %d, want 1", len(result.Choices))
	}
	choice := result.Choices[0]
	if choice.Index != 0 {
		t.Errorf("Index = %d, want 0", choice.Index)
	}
	if choice.FinishReason != "stop" {
		t.Errorf("FinishReason = %q, want %q", choice.FinishReason, "stop")
	}
	if choice.Message.Role != "assistant" {
		t.Errorf("Message.Role = %q, want %q", choice.Message.Role, "assistant")
	}

	var content string
	if err := json.Unmarshal(choice.Message.Content, &content); err != nil {
		t.Fatalf("failed to unmarshal content: %v", err)
	}
	if content != "Hello! I'm Gemini." {
		t.Errorf("content = %q, want %q", content, "Hello! I'm Gemini.")
	}

	if result.Usage == nil {
		t.Fatal("Usage should not be nil")
	}
	if result.Usage.PromptTokens != 10 {
		t.Errorf("PromptTokens = %d, want 10", result.Usage.PromptTokens)
	}
	if result.Usage.CompletionTokens != 5 {
		t.Errorf("CompletionTokens = %d, want 5", result.Usage.CompletionTokens)
	}
	if result.Usage.TotalTokens != 15 {
		t.Errorf("TotalTokens = %d, want 15", result.Usage.TotalTokens)
	}
}

func TestTranslateResponse_FunctionCallResponse(t *testing.T) {
	resp := &geminiResponse{
		Candidates: []geminiCandidate{
			{
				Content: geminiContent{
					Parts: []geminiPart{
						{
							FunctionCall: &geminiFunctionCall{
								Name: "get_weather",
								Args: json.RawMessage(`{"location":"NYC"}`),
							},
						},
					},
				},
				FinishReason: "STOP",
			},
		},
	}

	result := translateResponse(resp, "gemini-1.5-pro")

	if len(result.Choices) != 1 {
		t.Fatalf("Choices length = %d, want 1", len(result.Choices))
	}
	msg := result.Choices[0].Message
	if len(msg.ToolCalls) != 1 {
		t.Fatalf("ToolCalls length = %d, want 1", len(msg.ToolCalls))
	}
	tc := msg.ToolCalls[0]
	if !strings.HasPrefix(tc.ID, "call_") {
		t.Errorf("ToolCall.ID = %q, want call_ prefix", tc.ID)
	}
	if tc.Type != "function" {
		t.Errorf("ToolCall.Type = %q, want %q", tc.Type, "function")
	}
	if tc.Function.Name != "get_weather" {
		t.Errorf("Function.Name = %q, want %q", tc.Function.Name, "get_weather")
	}
	if tc.Function.Arguments != `{"location":"NYC"}` {
		t.Errorf("Function.Arguments = %q, want %q", tc.Function.Arguments, `{"location":"NYC"}`)
	}
}

func TestTranslateResponse_MultipleFunctionCalls(t *testing.T) {
	resp := &geminiResponse{
		Candidates: []geminiCandidate{
			{
				Content: geminiContent{
					Parts: []geminiPart{
						{
							FunctionCall: &geminiFunctionCall{
								Name: "func_a",
								Args: json.RawMessage(`{"a":1}`),
							},
						},
						{
							FunctionCall: &geminiFunctionCall{
								Name: "func_b",
								Args: json.RawMessage(`{"b":2}`),
							},
						},
					},
				},
				FinishReason: "STOP",
			},
		},
	}

	result := translateResponse(resp, "gemini-1.5-pro")

	if len(result.Choices[0].Message.ToolCalls) != 2 {
		t.Fatalf("ToolCalls length = %d, want 2", len(result.Choices[0].Message.ToolCalls))
	}
	if a, b := result.Choices[0].Message.ToolCalls[0].ID, result.Choices[0].Message.ToolCalls[1].ID; a == b {
		t.Errorf("ToolCall ids both %q, want distinct", a)
	}
	if result.Choices[0].Message.ToolCalls[0].Function.Name != "func_a" {
		t.Errorf("ToolCall[0].Function.Name = %q, want %q", result.Choices[0].Message.ToolCalls[0].Function.Name, "func_a")
	}
	if result.Choices[0].Message.ToolCalls[1].Function.Name != "func_b" {
		t.Errorf("ToolCall[1].Function.Name = %q, want %q", result.Choices[0].Message.ToolCalls[1].Function.Name, "func_b")
	}
}

// twoCallResponse is one Gemini turn with two parallel function calls. Only
// the first part carries a thoughtSignature, the way Gemini 3 returns them.
func twoCallResponse(sig, nameA, nameB string) *geminiResponse {
	return &geminiResponse{
		Candidates: []geminiCandidate{{
			Content: geminiContent{Parts: []geminiPart{
				{ThoughtSignature: sig, FunctionCall: &geminiFunctionCall{Name: nameA, Args: json.RawMessage(`{}`)}},
				{FunctionCall: &geminiFunctionCall{Name: nameB, Args: json.RawMessage(`{}`)}},
			}},
			FinishReason: "STOP",
		}},
	}
}

// Clients keep tool call ids across rounds, so an id must not repeat in a
// later response.
func TestTranslateResponse_ToolCallIDsUniqueAcrossResponses(t *testing.T) {
	seen := map[string]bool{}
	for _, sig := range []string{"sig-a", "sig-b"} {
		calls := translateResponse(twoCallResponse(sig, "f1", "f2"), "gemini-3").Choices[0].Message.ToolCalls
		if len(calls) != 2 {
			t.Fatalf("ToolCalls length = %d, want 2", len(calls))
		}
		if got := toolCallIDSignature(calls[0].ID); got != sig {
			t.Errorf("signature of %q = %q, want %q", calls[0].ID, got, sig)
		}
		if got := toolCallIDSignature(calls[1].ID); got != "" {
			t.Errorf("signature of %q = %q, want none", calls[1].ID, got)
		}
		for _, tc := range calls {
			if seen[tc.ID] {
				t.Errorf("tool call id %q repeats across responses", tc.ID)
			}
			seen[tc.ID] = true
		}
	}
}

// Ids from two rounds, echoed back as tool_call_id without a name, still
// restore each call's thoughtSignature and functionResponse name.
func TestTranslateRequest_ToolCallIDsRoundTripAcrossRounds(t *testing.T) {
	msgs := []models.Message{{Role: "user", Content: json.RawMessage(`"go"`)}}
	for _, resp := range []*geminiResponse{
		twoCallResponse("sig-1", "get_weather", "get_time"),
		twoCallResponse("sig-2", "get_stock", "get_news"),
	} {
		turn := translateResponse(resp, "gemini-3").Choices[0].Message
		msgs = append(msgs, turn)
		for _, tc := range turn.ToolCalls {
			msgs = append(msgs, models.Message{Role: "tool", ToolCallID: tc.ID, Content: json.RawMessage(`"ok"`)})
		}
	}

	gr, _ := translateRequest(&models.ChatCompletionRequest{Model: "gemini-3", Messages: msgs})

	var sigs, names []string
	for _, c := range gr.Contents {
		for _, p := range c.Parts {
			if p.FunctionCall != nil {
				sigs = append(sigs, p.ThoughtSignature)
			}
			if p.FunctionResponse != nil {
				names = append(names, p.FunctionResponse.Name)
			}
		}
	}
	if want := []string{"sig-1", "", "sig-2", ""}; !slices.Equal(sigs, want) {
		t.Errorf("functionCall signatures = %q, want %q", sigs, want)
	}
	if want := []string{"get_weather", "get_time", "get_stock", "get_news"}; !slices.Equal(names, want) {
		t.Errorf("functionResponse names = %q, want %q", names, want)
	}
}

func TestTranslateResponse_TextAndFunctionCall(t *testing.T) {
	resp := &geminiResponse{
		Candidates: []geminiCandidate{
			{
				Content: geminiContent{
					Parts: []geminiPart{
						{Text: "Let me check."},
						{
							FunctionCall: &geminiFunctionCall{
								Name: "lookup",
								Args: json.RawMessage(`{"id":"x"}`),
							},
						},
					},
				},
				FinishReason: "STOP",
			},
		},
	}

	result := translateResponse(resp, "gemini-1.5-pro")

	msg := result.Choices[0].Message
	var content string
	if err := json.Unmarshal(msg.Content, &content); err != nil {
		t.Fatalf("failed to unmarshal content: %v", err)
	}
	if content != "Let me check." {
		t.Errorf("content = %q, want %q", content, "Let me check.")
	}
	if len(msg.ToolCalls) != 1 {
		t.Fatalf("ToolCalls length = %d, want 1", len(msg.ToolCalls))
	}
	if msg.ToolCalls[0].Function.Name != "lookup" {
		t.Errorf("Function.Name = %q, want %q", msg.ToolCalls[0].Function.Name, "lookup")
	}
}

func TestTranslateResponse_FunctionCallUsesToolCallsFinishReason(t *testing.T) {
	resp := &geminiResponse{
		Candidates: []geminiCandidate{
			{
				Content: geminiContent{
					Parts: []geminiPart{{
						FunctionCall: &geminiFunctionCall{
							Name: "lookup",
							Args: json.RawMessage(`{"id":"x"}`),
						},
					}},
				},
				FinishReason: "STOP",
			},
		},
	}

	result := translateResponse(resp, "gemini-1.5-pro")

	if result.Choices[0].FinishReason != "tool_calls" {
		t.Errorf("finish reason = %q, want %q", result.Choices[0].FinishReason, "tool_calls")
	}
}

func TestTranslateResponse_FinishReasonMapping(t *testing.T) {
	tests := []struct {
		gemini string
		openai string
	}{
		{"STOP", "stop"},
		{"MAX_TOKENS", "length"},
		{"SAFETY", "content_filter"},
		{"RECITATION", "content_filter"},
		{"BLOCKLIST", "content_filter"},
		{"PROHIBITED_CONTENT", "content_filter"},
		{"SPII", "content_filter"},
		{"IMAGE_SAFETY", "content_filter"},
		{"IMAGE_PROHIBITED_CONTENT", "content_filter"},
		{"IMAGE_RECITATION", "content_filter"},
		{"MALFORMED_FUNCTION_CALL", "length"},
		{"UNEXPECTED_TOOL_CALL", "length"},
		{"TOO_MANY_TOOL_CALLS", "length"},
		{"MALFORMED_RESPONSE", "length"},
		{"CONTINUATION", "length"},
		{"MISSING_THOUGHT_SIGNATURE", "length"},
		{"NO_IMAGE", "length"},
		{"IMAGE_OTHER", "length"},
		{"OTHER", "length"},
		{"LANGUAGE", "content_filter"},
		{"MODEL_ARMOR", "content_filter"},
		{"ESCALATION", "content_filter"},
		{"PUP_LIMITED_DISABLED", "content_filter"},
		{"FINISH_REASON_UNSPECIFIED", "stop"},
		{"UNKNOWN_VALUE", "stop"},
		{"", "stop"},
	}

	for _, testCase := range tests {
		t.Run(testCase.gemini, func(t *testing.T) {
			resp := &geminiResponse{
				Candidates: []geminiCandidate{
					{
						Content:      geminiContent{Parts: []geminiPart{{Text: "test"}}},
						FinishReason: testCase.gemini,
					},
				},
			}
			result := translateResponse(resp, "test-model")
			choice := result.Choices[0]
			if choice.FinishReason != testCase.openai {
				t.Errorf("mapGeminiFinishReason(%q) = %q, want %q",
					testCase.gemini, choice.FinishReason, testCase.openai)
			}
			if choice.NativeFinishReason != testCase.gemini {
				t.Errorf("NativeFinishReason for %q = %q, want %q",
					testCase.gemini, choice.NativeFinishReason, testCase.gemini)
			}
		})
	}
}

func TestParseStreamData_FinishReasonMapping(t *testing.T) {
	tests := []struct {
		gemini string
		openai string
	}{
		{"STOP", "stop"},
		{"MAX_TOKENS", "length"},
		{"SAFETY", "content_filter"},
		{"RECITATION", "content_filter"},
		{"BLOCKLIST", "content_filter"},
		{"PROHIBITED_CONTENT", "content_filter"},
		{"SPII", "content_filter"},
		{"IMAGE_SAFETY", "content_filter"},
		{"IMAGE_PROHIBITED_CONTENT", "content_filter"},
		{"IMAGE_RECITATION", "content_filter"},
		{"MALFORMED_FUNCTION_CALL", "length"},
		{"UNEXPECTED_TOOL_CALL", "length"},
		{"TOO_MANY_TOOL_CALLS", "length"},
		{"MALFORMED_RESPONSE", "length"},
		{"CONTINUATION", "length"},
		{"MISSING_THOUGHT_SIGNATURE", "length"},
		{"NO_IMAGE", "length"},
		{"IMAGE_OTHER", "length"},
		{"OTHER", "length"},
		{"LANGUAGE", "content_filter"},
		{"MODEL_ARMOR", "content_filter"},
		{"ESCALATION", "content_filter"},
		{"PUP_LIMITED_DISABLED", "content_filter"},
		{"FINISH_REASON_UNSPECIFIED", "stop"},
		{"UNKNOWN_VALUE", "stop"},
	}

	for _, testCase := range tests {
		t.Run(testCase.gemini, func(t *testing.T) {
			state := newStreamState("test-model")
			data := `{"candidates":[{"content":{"role":"model","parts":[{"text":"test"}]},"finishReason":"` + testCase.gemini + `"}]}`
			chunk, err := state.parseStreamData(data)
			if err != nil {
				t.Fatalf("parseStreamData: %v", err)
			}
			choice := chunk.Choices[0]
			if choice.FinishReason == nil || *choice.FinishReason != testCase.openai {
				t.Errorf("stream finish reason for %q = %v, want %q", testCase.gemini, choice.FinishReason, testCase.openai)
			}
			if choice.NativeFinishReason == nil || *choice.NativeFinishReason != testCase.gemini {
				t.Errorf("stream native finish reason for %q = %v, want %q", testCase.gemini, choice.NativeFinishReason, testCase.gemini)
			}
		})
	}
}

// The token limit, or a further call that Gemini could not read, can end an answer after its
// first call. "tool_calls" would tell the client that these are all calls.
func TestFinishReason_TokenLimitAfterACall(t *testing.T) {
	for _, reason := range []string{"MAX_TOKENS", "MALFORMED_FUNCTION_CALL", "OTHER"} {
		resp := &geminiResponse{Candidates: []geminiCandidate{{
			Content:      geminiContent{Parts: []geminiPart{{FunctionCall: &geminiFunctionCall{Name: "f", Args: json.RawMessage(`{}`)}}}},
			FinishReason: reason,
		}}}
		if got := translateResponse(resp, "test-model").Choices[0].FinishReason; got != "length" {
			t.Errorf("%s: non-stream finish reason = %q, want length", reason, got)
		}
		chunk, err := newStreamState("test-model").parseStreamData(`{"candidates":[{"content":{"role":"model","parts":[{"functionCall":{"name":"f","args":{}}}]},"finishReason":"` + reason + `"}]}`)
		if err != nil {
			t.Fatal(err)
		}
		if got := chunk.Choices[0].FinishReason; got == nil || *got != "length" {
			t.Errorf("%s: stream finish reason = %v, want length", reason, got)
		}
	}
}

// A tool call still wins over a safety finish reason, in both paths, while
// retaining the raw Gemini finish reason in NativeFinishReason.
func TestFinishReason_ToolCallWinsOverSafety(t *testing.T) {
	resp := &geminiResponse{
		Candidates: []geminiCandidate{
			{
				Content: geminiContent{Parts: []geminiPart{
					{FunctionCall: &geminiFunctionCall{Name: "f", Args: json.RawMessage(`{}`)}},
				}},
				FinishReason: "SAFETY",
			},
		},
	}
	result := translateResponse(resp, "test-model")
	if got := result.Choices[0].FinishReason; got != "tool_calls" {
		t.Errorf("non-stream finish reason = %q, want tool_calls", got)
	}
	if got := result.Choices[0].NativeFinishReason; got != "SAFETY" {
		t.Errorf("non-stream native finish reason = %q, want SAFETY", got)
	}

	state := newStreamState("test-model")
	if _, err := state.parseStreamData(`{"candidates":[{"content":{"role":"model","parts":[{"functionCall":{"name":"f","args":{}}}]}}]}`); err != nil {
		t.Fatalf("parseStreamData: %v", err)
	}
	chunk, err := state.parseStreamData(`{"candidates":[{"content":{"role":"model","parts":[]},"finishReason":"SAFETY"}]}`)
	if err != nil {
		t.Fatalf("parseStreamData: %v", err)
	}
	if got := chunk.Choices[0].FinishReason; got == nil || *got != "tool_calls" {
		t.Errorf("stream finish reason = %v, want tool_calls", got)
	}
	if got := chunk.Choices[0].NativeFinishReason; got == nil || *got != "SAFETY" {
		t.Errorf("stream native finish reason = %v, want SAFETY", got)
	}
}

func captureGeminiJSONLogs(t *testing.T) func() []map[string]any {
	t.Helper()
	buffer := &lockedLogBuffer{}
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(buffer, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() { slog.SetDefault(previous) })
	return func() []map[string]any {
		t.Helper()
		raw := strings.TrimSpace(buffer.String())
		if raw == "" {
			return nil
		}
		lines := strings.Split(raw, "\n")
		records := make([]map[string]any, 0, len(lines))
		for _, line := range lines {
			var record map[string]any
			if err := json.Unmarshal([]byte(line), &record); err != nil {
				t.Fatalf("unmarshal log line %q: %v", line, err)
			}
			records = append(records, record)
		}
		return records
	}
}

func TestGemini_EmptyCandidateAndFinishReasonLogging(t *testing.T) {
	t.Run("non-stream empty candidate with zero output tokens logs warn", func(t *testing.T) {
		logs := captureGeminiJSONLogs(t)
		resp := &geminiResponse{
			Candidates: []geminiCandidate{{
				Content:      geminiContent{Role: "model", Parts: []geminiPart{}},
				FinishReason: "STOP",
			}},
			UsageMetadata: &geminiUsageMetadata{
				PromptTokenCount: usageCount(10),
				TotalTokenCount:  10,
			},
		}
		translateResponse(resp, "gemini-3-flash-preview")
		records := logs()
		if len(records) != 1 {
			t.Fatalf("log records = %d, want 1 (%+v)", len(records), records)
		}
		record := records[0]
		if record["level"] != "WARN" || record["model"] != "gemini-3-flash-preview" || record["finish_reason"] != "stop" || record["native_finish_reason"] != "STOP" || record["stream"] != false {
			t.Errorf("unexpected log record: %+v", record)
		}
	})

	t.Run("non-stream empty parts with thought tokens does not emit empty-candidate warn", func(t *testing.T) {
		logs := captureGeminiJSONLogs(t)
		resp := &geminiResponse{
			Candidates: []geminiCandidate{{
				Content:      geminiContent{Role: "model", Parts: []geminiPart{}},
				FinishReason: "MAX_TOKENS",
			}},
			UsageMetadata: &geminiUsageMetadata{
				PromptTokenCount:   usageCount(10),
				ThoughtsTokenCount: 250,
				TotalTokenCount:    260,
			},
		}
		translateResponse(resp, "gemini-3-flash-preview")
		records := logs()
		if len(records) != 1 || records[0]["level"] != "INFO" || records[0]["native_finish_reason"] != "MAX_TOKENS" {
			t.Errorf("unexpected log records: %+v", records)
		}
	})

	t.Run("non-stream malformed function call logs warn with raw finish reason", func(t *testing.T) {
		logs := captureGeminiJSONLogs(t)
		resp := &geminiResponse{
			Candidates: []geminiCandidate{{
				Content:      geminiContent{Role: "model", Parts: []geminiPart{{Text: "partial"}}},
				FinishReason: "MALFORMED_FUNCTION_CALL",
			}},
			UsageMetadata: &geminiUsageMetadata{
				PromptTokenCount:     usageCount(10),
				CandidatesTokenCount: usageCount(3),
				TotalTokenCount:      13,
			},
		}
		translateResponse(resp, "gemini-3-flash-preview")
		records := logs()
		if len(records) != 1 || records[0]["level"] != "WARN" || records[0]["finish_reason"] != "length" || records[0]["native_finish_reason"] != "MALFORMED_FUNCTION_CALL" {
			t.Errorf("unexpected log records: %+v", records)
		}
	})

	t.Run("stream empty candidate with zero output tokens logs warn", func(t *testing.T) {
		logs := captureGeminiJSONLogs(t)
		state := newStreamState("gemini-3-flash-preview")
		if _, err := state.parseStreamData(`{"candidates":[{"content":{},"finishReason":"OTHER"}],"usageMetadata":{"promptTokenCount":10,"totalTokenCount":10}}`); err != nil {
			t.Fatalf("parseStreamData: %v", err)
		}
		records := logs()
		if len(records) != 1 {
			t.Fatalf("log records = %d, want 1 (%+v)", len(records), records)
		}
		record := records[0]
		if record["level"] != "WARN" || record["model"] != "gemini-3-flash-preview" || record["finish_reason"] != "length" || record["native_finish_reason"] != "OTHER" || record["stream"] != true {
			t.Errorf("unexpected log record: %+v", record)
		}
	})

	t.Run("stream terminal chunk with empty parts after earlier text does not warn", func(t *testing.T) {
		logs := captureGeminiJSONLogs(t)
		state := newStreamState("gemini-3-flash-preview")
		if _, err := state.parseStreamData(`{"candidates":[{"content":{"role":"model","parts":[{"text":"hello"}]}}]}`); err != nil {
			t.Fatalf("parseStreamData chunk 1: %v", err)
		}
		if _, err := state.parseStreamData(`{"candidates":[{"content":{"role":"model","parts":[]},"finishReason":"STOP"}]}`); err != nil {
			t.Fatalf("parseStreamData chunk 2: %v", err)
		}
		records := logs()
		if len(records) != 1 || records[0]["level"] != "DEBUG" || records[0]["native_finish_reason"] != "STOP" {
			t.Errorf("unexpected log records: %+v", records)
		}
	})

	t.Run("prompt blocked preserves native block reason and logs warn in both paths", func(t *testing.T) {
		const payload = `{"promptFeedback":{"blockReason":"PROHIBITED_CONTENT"},"usageMetadata":{"promptTokenCount":8,"totalTokenCount":8}}`
		logs := captureGeminiJSONLogs(t)

		var resp geminiResponse
		if err := json.Unmarshal([]byte(payload), &resp); err != nil {
			t.Fatalf("unmarshal: %v", err)
		}
		out := translateResponse(&resp, "gemini-3-flash-preview")
		if len(out.Choices) != 1 || out.Choices[0].FinishReason != "content_filter" || out.Choices[0].NativeFinishReason != "PROHIBITED_CONTENT" {
			t.Errorf("non-stream choices = %+v, want content_filter/PROHIBITED_CONTENT", out.Choices)
		}

		chunk, err := newStreamState("gemini-3-flash-preview").parseStreamData(payload)
		if err != nil {
			t.Fatalf("parseStreamData: %v", err)
		}
		if len(chunk.Choices) != 1 || chunk.Choices[0].NativeFinishReason == nil || *chunk.Choices[0].NativeFinishReason != "PROHIBITED_CONTENT" {
			t.Errorf("stream choices = %+v, want native_finish_reason PROHIBITED_CONTENT", chunk.Choices)
		}

		records := logs()
		if len(records) != 2 || records[0]["level"] != "WARN" || records[1]["level"] != "WARN" {
			t.Errorf("expected two WARN logs for prompt blocks, got %+v", records)
		}
	})
}

func TestTranslateResponse_NoCandidates(t *testing.T) {
	resp := &geminiResponse{
		Candidates: nil,
		UsageMetadata: &geminiUsageMetadata{
			PromptTokenCount: usageCount(5),
			TotalTokenCount:  5,
		},
	}

	result := translateResponse(resp, "gemini-1.5-pro")

	if len(result.Choices) != 0 {
		t.Errorf("Choices length = %d, want 0", len(result.Choices))
	}
	if result.Usage == nil {
		t.Fatal("Usage should not be nil")
	}
	if result.Usage.PromptTokens != 5 {
		t.Errorf("PromptTokens = %d, want 5", result.Usage.PromptTokens)
	}
}

func TestTranslateResponse_NoUsage(t *testing.T) {
	resp := &geminiResponse{
		Candidates: []geminiCandidate{
			{
				Content:      geminiContent{Parts: []geminiPart{{Text: "Hi"}}},
				FinishReason: "STOP",
			},
		},
		UsageMetadata: nil,
	}

	result := translateResponse(resp, "gemini-1.5-pro")

	if result.Usage != nil {
		t.Errorf("Usage = %v, want nil", result.Usage)
	}
}

func TestTranslateResponse_GeneratedIDPrefix(t *testing.T) {
	resp := &geminiResponse{
		Candidates: []geminiCandidate{
			{
				Content:      geminiContent{Parts: []geminiPart{{Text: "test"}}},
				FinishReason: "STOP",
			},
		},
	}

	result := translateResponse(resp, "gemini-1.5-pro")

	if !strings.HasPrefix(result.ID, "gen-") {
		t.Errorf("ID = %q, should start with 'gen-'", result.ID)
	}
}

// ---------------------------------------------------------------------------
// buildURL tests
// ---------------------------------------------------------------------------

func TestBuildURL(t *testing.T) {
	tests := []struct {
		name    string
		baseURL string
		model   string
		stream  bool
		want    string
	}{
		{
			name:    "non-streaming",
			baseURL: "https://generativelanguage.googleapis.com",
			model:   "gemini-1.5-pro",
			stream:  false,
			want:    "https://generativelanguage.googleapis.com/v1beta/models/gemini-1.5-pro:generateContent",
		},
		{
			name:    "streaming",
			baseURL: "https://generativelanguage.googleapis.com",
			model:   "gemini-1.5-pro",
			stream:  true,
			want:    "https://generativelanguage.googleapis.com/v1beta/models/gemini-1.5-pro:streamGenerateContent?alt=sse",
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got := buildURL(tt.baseURL, tt.model, tt.stream)
			if got != tt.want {
				t.Errorf("buildURL() = %q, want %q", got, tt.want)
			}
		})
	}
}

func TestBuildURL_DifferentModels(t *testing.T) {
	got := buildURL("https://example.com", "gemini-2.0-flash", false)
	want := "https://example.com/v1beta/models/gemini-2.0-flash:generateContent"
	if got != want {
		t.Errorf("buildURL() = %q, want %q", got, want)
	}
}

// ---------------------------------------------------------------------------
// isVertexAI tests
// ---------------------------------------------------------------------------

func TestIsVertexAI(t *testing.T) {
	tests := []struct {
		name    string
		baseURL string
		want    bool
	}{
		{"AI Studio URL", "https://generativelanguage.googleapis.com", false},
		{"Vertex AI URL", "https://us-central1-aiplatform.googleapis.com", true},
		{"Vertex AI URL with path", "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/my-proj/locations/us-central1", true},
		{"Custom non-Vertex URL", "https://example.com", false},
		{"Vertex AI europe region", "https://europe-west4-aiplatform.googleapis.com", true},
		{"Vertex AI global", "https://aiplatform.googleapis.com/v1beta1/projects/my-proj/locations/global", true},
		{"Vertex AI eu multi-region", "https://aiplatform.eu.rep.googleapis.com", true},
		{"Vertex AI us multi-region with path", "https://aiplatform.us.rep.googleapis.com/v1beta1/projects/my-proj/locations/us", true},
		{"Multi-region look-alike host", "https://aiplatform.eu.rep.googleapis.com.example.invalid", false},
		{"Multi-region host only in path", "https://example.com/aiplatform.eu.rep.googleapis.com", false},
		{"Other rep.googleapis.com service", "https://storage.eu.rep.googleapis.com", false},
		{"Multi-region host with extra label", "https://aiplatform.eu.x.rep.googleapis.com", false},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got := isVertexAI(tt.baseURL)
			if got != tt.want {
				t.Errorf("isVertexAI(%q) = %v, want %v", tt.baseURL, got, tt.want)
			}
		})
	}
}

// ---------------------------------------------------------------------------
// buildVertexURL tests
// ---------------------------------------------------------------------------

func TestBuildVertexURL_WithProjectPath(t *testing.T) {
	baseURL := "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/my-project/locations/us-central1"
	model := "gemini-1.5-pro"

	got := buildVertexURL(baseURL, model, false)
	want := "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/my-project/locations/us-central1/publishers/google/models/gemini-1.5-pro:generateContent"
	if got != want {
		t.Errorf("buildVertexURL() =\n  %q\nwant:\n  %q", got, want)
	}
}

func TestBuildVertexURL_WithProjectPath_Streaming(t *testing.T) {
	baseURL := "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/my-project/locations/us-central1"
	model := "gemini-1.5-pro"

	got := buildVertexURL(baseURL, model, true)
	want := "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/my-project/locations/us-central1/publishers/google/models/gemini-1.5-pro:streamGenerateContent?alt=sse"
	if got != want {
		t.Errorf("buildVertexURL() =\n  %q\nwant:\n  %q", got, want)
	}
}

func TestBuildVertexURL_WithoutProjectPath(t *testing.T) {
	baseURL := "https://us-central1-aiplatform.googleapis.com"
	model := "gemini-2.0-flash"

	got := buildVertexURL(baseURL, model, false)
	want := "https://us-central1-aiplatform.googleapis.com/v1beta1/models/gemini-2.0-flash:generateContent"
	if got != want {
		t.Errorf("buildVertexURL() =\n  %q\nwant:\n  %q", got, want)
	}
}

func TestBuildVertexURL_WithoutProjectPath_Streaming(t *testing.T) {
	baseURL := "https://us-central1-aiplatform.googleapis.com"
	model := "gemini-2.0-flash"

	got := buildVertexURL(baseURL, model, true)
	want := "https://us-central1-aiplatform.googleapis.com/v1beta1/models/gemini-2.0-flash:streamGenerateContent?alt=sse"
	if got != want {
		t.Errorf("buildVertexURL() =\n  %q\nwant:\n  %q", got, want)
	}
}

// ---------------------------------------------------------------------------
// buildURL with Vertex AI detection tests
// ---------------------------------------------------------------------------

func TestBuildURL_VertexAI_NonStreaming(t *testing.T) {
	// When baseURL is a Vertex AI URL with project path, buildURL should delegate to buildVertexURL.
	baseURL := "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/my-project/locations/us-central1"
	got := buildURL(baseURL, "gemini-1.5-pro", false)
	want := "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/my-project/locations/us-central1/publishers/google/models/gemini-1.5-pro:generateContent"
	if got != want {
		t.Errorf("buildURL() =\n  %q\nwant:\n  %q", got, want)
	}
}

func TestBuildURL_VertexAI_Streaming(t *testing.T) {
	baseURL := "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/my-project/locations/us-central1"
	got := buildURL(baseURL, "gemini-1.5-pro", true)
	want := "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/my-project/locations/us-central1/publishers/google/models/gemini-1.5-pro:streamGenerateContent?alt=sse"
	if got != want {
		t.Errorf("buildURL() =\n  %q\nwant:\n  %q", got, want)
	}
}

func TestBuildURL_VertexAI_MultiRegion(t *testing.T) {
	// eu/us multi-region hosts carry no "aiplatform.googleapis.com" substring,
	// but must still take the Vertex publisher path, not AI Studio's /v1beta.
	for _, loc := range []string{"eu", "us"} {
		baseURL := "https://aiplatform." + loc + ".rep.googleapis.com/v1beta1/projects/my-project/locations/" + loc
		got := buildURL(baseURL, "gemini-1.5-pro", false)
		want := baseURL + "/publishers/google/models/gemini-1.5-pro:generateContent"
		if got != want {
			t.Errorf("buildURL(%s) =\n  %q\nwant:\n  %q", loc, got, want)
		}
		got = buildURL(baseURL, "gemini-1.5-pro", true)
		want = baseURL + "/publishers/google/models/gemini-1.5-pro:streamGenerateContent?alt=sse"
		if got != want {
			t.Errorf("buildURL(%s, stream) =\n  %q\nwant:\n  %q", loc, got, want)
		}
	}
}

func TestBuildURL_VertexAI_WithoutProjectPath(t *testing.T) {
	baseURL := "https://europe-west4-aiplatform.googleapis.com"
	got := buildURL(baseURL, "gemini-1.5-flash", false)
	want := "https://europe-west4-aiplatform.googleapis.com/v1beta1/models/gemini-1.5-flash:generateContent"
	if got != want {
		t.Errorf("buildURL() =\n  %q\nwant:\n  %q", got, want)
	}
}

func TestBuildURL_AIStudio_UnchangedBehavior(t *testing.T) {
	// AI Studio URLs should still produce the v1beta format.
	baseURL := "https://generativelanguage.googleapis.com"
	got := buildURL(baseURL, "gemini-1.5-pro", false)
	want := "https://generativelanguage.googleapis.com/v1beta/models/gemini-1.5-pro:generateContent"
	if got != want {
		t.Errorf("buildURL() = %q, want %q", got, want)
	}

	got = buildURL(baseURL, "gemini-1.5-pro", true)
	want = "https://generativelanguage.googleapis.com/v1beta/models/gemini-1.5-pro:streamGenerateContent?alt=sse"
	if got != want {
		t.Errorf("buildURL() = %q, want %q", got, want)
	}
}

// ---------------------------------------------------------------------------
// parseStreamData tests
// ---------------------------------------------------------------------------

func TestParseStreamData_TextContentChunk(t *testing.T) {
	data := `{
		"candidates": [{
			"content": {
				"role": "model",
				"parts": [{"text": "Hello world"}]
			}
		}]
	}`

	state := newStreamState("gemini-1.5-pro")
	chunk, err := state.parseStreamData(data)

	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if chunk == nil {
		t.Fatal("chunk should not be nil")
	}
	if chunk.Object != "chat.completion.chunk" {
		t.Errorf("Object = %q, want %q", chunk.Object, "chat.completion.chunk")
	}
	if chunk.Model != "gemini-1.5-pro" {
		t.Errorf("Model = %q, want %q", chunk.Model, "gemini-1.5-pro")
	}
	if !strings.HasPrefix(chunk.ID, "gen-") {
		t.Errorf("ID = %q, want prefix %q", chunk.ID, "gen-")
	}
	if len(chunk.Choices) != 1 {
		t.Fatalf("Choices length = %d, want 1", len(chunk.Choices))
	}

	sc := chunk.Choices[0]
	if sc.Delta.Content == nil {
		t.Fatal("Delta.Content should not be nil")
	}
	if *sc.Delta.Content != "Hello world" {
		t.Errorf("Delta.Content = %q, want %q", *sc.Delta.Content, "Hello world")
	}
	if sc.FinishReason != nil {
		t.Errorf("FinishReason should be nil for intermediate chunk, got %q", *sc.FinishReason)
	}
}

func TestParseStreamData_FunctionCallChunk(t *testing.T) {
	data := `{
		"candidates": [{
			"content": {
				"role": "model",
				"parts": [{
					"functionCall": {
						"name": "search",
						"args": {"query": "golang"}
					}
				}]
			}
		}]
	}`

	state := newStreamState("gemini-1.5-pro")
	chunk, err := state.parseStreamData(data)

	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if chunk == nil {
		t.Fatal("chunk should not be nil")
	}
	if len(chunk.Choices) != 1 {
		t.Fatalf("Choices length = %d, want 1", len(chunk.Choices))
	}

	delta := chunk.Choices[0].Delta
	if len(delta.ToolCalls) != 1 {
		t.Fatalf("ToolCalls length = %d, want 1", len(delta.ToolCalls))
	}
	if delta.ToolCalls[0].Function == nil {
		t.Fatal("Function should not be nil")
	}
	if delta.ToolCalls[0].Function.Name != "search" {
		t.Errorf("Function.Name = %q, want %q", delta.ToolCalls[0].Function.Name, "search")
	}
	if delta.ToolCalls[0].Type != "function" {
		t.Errorf("Type = %q, want %q", delta.ToolCalls[0].Type, "function")
	}
}

// Ids must not repeat across streams, while each delta Index stays the
// per-stream position clients key chunks by. The first stream sends both
// parallel calls in one chunk, the second sends one call per chunk.
func TestParseStreamData_ToolCallIDsUniqueAcrossStreams(t *testing.T) {
	streams := []struct {
		sig    string
		chunks []string
	}{
		{"sig-a", []string{
			`{"candidates":[{"content":{"role":"model","parts":[{"thoughtSignature":"sig-a","functionCall":{"name":"f1","args":{}}},{"functionCall":{"name":"f2","args":{}}}]}}]}`,
		}},
		{"sig-b", []string{
			`{"candidates":[{"content":{"role":"model","parts":[{"thoughtSignature":"sig-b","functionCall":{"name":"f1","args":{}}}]}}]}`,
			`{"candidates":[{"content":{"role":"model","parts":[{"functionCall":{"name":"f2","args":{}}}]}}]}`,
		}},
	}
	seen := map[string]bool{}
	for _, s := range streams {
		state := newStreamState("gemini-3")
		var deltas []models.ToolCallDelta
		for _, data := range s.chunks {
			chunk, err := state.parseStreamData(data)
			if err != nil {
				t.Fatalf("parseStreamData: %v", err)
			}
			deltas = append(deltas, chunk.Choices[0].Delta.ToolCalls...)
		}
		if len(deltas) != 2 {
			t.Fatalf("tool call deltas = %d, want 2", len(deltas))
		}
		if got := toolCallIDSignature(deltas[0].ID); got != s.sig {
			t.Errorf("signature of %q = %q, want %q", deltas[0].ID, got, s.sig)
		}
		if got := toolCallIDSignature(deltas[1].ID); got != "" {
			t.Errorf("signature of %q = %q, want none", deltas[1].ID, got)
		}
		for i, d := range deltas {
			if d.Index != i {
				t.Errorf("delta %q Index = %d, want %d", d.ID, d.Index, i)
			}
			if seen[d.ID] {
				t.Errorf("tool call id %q repeats across streams", d.ID)
			}
			seen[d.ID] = true
		}
	}
}

func TestParseStreamData_FunctionCallChunkUsesToolCallsFinishReason(t *testing.T) {
	data := `{
		"candidates": [{
			"content": {
				"role": "model",
				"parts": [{
					"functionCall": {
						"name": "search",
						"args": {"query": "golang"}
					}
				}]
			},
			"finishReason": "STOP"
		}]
	}`

	state := newStreamState("gemini-1.5-pro")
	chunk, err := state.parseStreamData(data)

	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if chunk == nil {
		t.Fatal("chunk should not be nil")
	}
	if chunk.Choices[0].FinishReason == nil {
		t.Fatal("finish reason should not be nil")
	}
	if *chunk.Choices[0].FinishReason != "tool_calls" {
		t.Errorf("finish reason = %q, want %q", *chunk.Choices[0].FinishReason, "tool_calls")
	}
}

func TestParseStreamData_ChunkWithFinishReason(t *testing.T) {
	data := `{
		"candidates": [{
			"content": {
				"role": "model",
				"parts": [{"text": "Done."}]
			},
			"finishReason": "STOP"
		}]
	}`

	state := newStreamState("gemini-1.5-pro")
	chunk, err := state.parseStreamData(data)

	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	sc := chunk.Choices[0]
	if sc.FinishReason == nil {
		t.Fatal("FinishReason should not be nil")
	}
	if *sc.FinishReason != "stop" {
		t.Errorf("FinishReason = %q, want %q", *sc.FinishReason, "stop")
	}
}

func TestParseStreamData_ChunkWithMaxTokensFinishReason(t *testing.T) {
	data := `{
		"candidates": [{
			"content": {
				"role": "model",
				"parts": [{"text": "truncated output"}]
			},
			"finishReason": "MAX_TOKENS"
		}]
	}`

	state := newStreamState("gemini-1.5-pro")
	chunk, err := state.parseStreamData(data)

	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if *chunk.Choices[0].FinishReason != "length" {
		t.Errorf("FinishReason = %q, want %q", *chunk.Choices[0].FinishReason, "length")
	}
}

func TestParseStreamData_ChunkWithUsage(t *testing.T) {
	data := `{
		"candidates": [{
			"content": {
				"role": "model",
				"parts": [{"text": "final"}]
			},
			"finishReason": "STOP"
		}],
		"usageMetadata": {
			"promptTokenCount": 10,
			"candidatesTokenCount": 20,
			"totalTokenCount": 30
		}
	}`

	state := newStreamState("gemini-1.5-pro")
	chunk, err := state.parseStreamData(data)

	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if chunk.Usage == nil {
		t.Fatal("Usage should not be nil")
	}
	if chunk.Usage.PromptTokens != 10 {
		t.Errorf("PromptTokens = %d, want 10", chunk.Usage.PromptTokens)
	}
	if chunk.Usage.CompletionTokens != 20 {
		t.Errorf("CompletionTokens = %d, want 20", chunk.Usage.CompletionTokens)
	}
	if chunk.Usage.TotalTokens != 30 {
		t.Errorf("TotalTokens = %d, want 30", chunk.Usage.TotalTokens)
	}
	if chunk.Usage.PromptTokensDetails != nil {
		t.Errorf("PromptTokensDetails = %s, want nil when the cached count is absent",
			string(*chunk.Usage.PromptTokensDetails))
	}
}

func TestParseStreamData_ChunkWithCachedTokens(t *testing.T) {
	data := `{
		"candidates": [{
			"content": {
				"role": "model",
				"parts": [{"text": "final"}]
			},
			"finishReason": "STOP"
		}],
		"usageMetadata": {
			"promptTokenCount": 100,
			"cachedContentTokenCount": 75,
			"candidatesTokenCount": 20,
			"totalTokenCount": 120
		}
	}`

	state := newStreamState("gemini-1.5-pro")
	chunk, err := state.parseStreamData(data)

	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if chunk.Usage == nil {
		t.Fatal("Usage should not be nil")
	}
	if chunk.Usage.PromptTokens != 100 {
		t.Errorf("PromptTokens = %d, want 100", chunk.Usage.PromptTokens)
	}
	if chunk.Usage.PromptTokensDetails == nil || string(*chunk.Usage.PromptTokensDetails) != `{"cached_tokens":75}` {
		t.Errorf("PromptTokensDetails = %v, want the cached tokens", chunk.Usage.PromptTokensDetails)
	}
}

func TestParseStreamData_CachedTokensMatchNonStreaming(t *testing.T) {
	for _, data := range []string{
		`{"usageMetadata":{"promptTokenCount":100,"candidatesTokenCount":20,"totalTokenCount":120}}`,
		`{"usageMetadata":{"promptTokenCount":100,"cachedContentTokenCount":0,"candidatesTokenCount":20,"totalTokenCount":120}}`,
		`{"usageMetadata":{"promptTokenCount":100,"cachedContentTokenCount":75,"candidatesTokenCount":20,"totalTokenCount":120}}`,
	} {
		var resp geminiResponse
		if err := json.Unmarshal([]byte(data), &resp); err != nil {
			t.Fatalf("unmarshal: %v", err)
		}
		want := translateResponse(&resp, "gemini-1.5-pro").Usage

		state := newStreamState("gemini-1.5-pro")
		chunk, err := state.parseStreamData(data)
		if err != nil {
			t.Fatalf("parseStreamData: %v", err)
		}
		got := chunk.Usage
		if got == nil || want == nil {
			t.Fatalf("usage missing: stream=%v non-stream=%v", got, want)
		}
		if (got.PromptTokensDetails == nil) != (want.PromptTokensDetails == nil) {
			t.Fatalf("%s: stream details %v, non-stream details %v", data, got.PromptTokensDetails, want.PromptTokensDetails)
		}
		if got.PromptTokensDetails != nil && string(*got.PromptTokensDetails) != string(*want.PromptTokensDetails) {
			t.Errorf("%s: stream details %s, non-stream details %s", data,
				string(*got.PromptTokensDetails), string(*want.PromptTokensDetails))
		}
	}
}

func TestParseStreamData_NoFinishReason(t *testing.T) {
	data := `{"candidates":[{"content":{"parts":[{"text":"partial"}]}}]}`

	state := newStreamState("gemini-1.5-pro")
	chunk, err := state.parseStreamData(data)

	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if chunk.Choices[0].FinishReason != nil {
		t.Errorf("FinishReason should be nil for intermediate chunk, got %q",
			*chunk.Choices[0].FinishReason)
	}
}

func TestParseStreamData_NoCandidates(t *testing.T) {
	data := `{"usageMetadata":{"promptTokenCount":10,"candidatesTokenCount":0,"totalTokenCount":10}}`

	state := newStreamState("gemini-1.5-pro")
	chunk, err := state.parseStreamData(data)

	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if chunk == nil {
		t.Fatal("chunk should not be nil")
	}
	if len(chunk.Choices) != 0 {
		t.Errorf("Choices length = %d, want 0", len(chunk.Choices))
	}
}

func TestParseStreamData_InvalidJSON(t *testing.T) {
	state := newStreamState("gemini-1.5-pro")
	_, err := state.parseStreamData("not json")

	if err == nil {
		t.Error("expected error for invalid JSON, got nil")
	}
}

func TestParseStreamData_ConsistentChunkID(t *testing.T) {
	state := newStreamState("gemini-1.5-pro")

	data1 := `{"candidates":[{"content":{"parts":[{"text":"Hello"}]}}]}`
	data2 := `{"candidates":[{"content":{"parts":[{"text":" world"}]}}]}`

	chunk1, err := state.parseStreamData(data1)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	chunk2, err := state.parseStreamData(data2)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	if chunk1.ID != chunk2.ID {
		t.Errorf("chunk IDs differ: %q vs %q (should be same for one stream)", chunk1.ID, chunk2.ID)
	}
}

// ---------------------------------------------------------------------------
// mapRoleToGemini tests
// ---------------------------------------------------------------------------

func TestMapRoleToGemini(t *testing.T) {
	tests := []struct {
		input string
		want  string
	}{
		{"assistant", "model"},
		{"user", "user"},
		{"tool", "tool"},
		{"system", "system"},
	}
	for _, tt := range tests {
		t.Run(tt.input, func(t *testing.T) {
			got := mapRoleToGemini(tt.input)
			if got != tt.want {
				t.Errorf("mapRoleToGemini(%q) = %q, want %q", tt.input, got, tt.want)
			}
		})
	}
}

// ---------------------------------------------------------------------------
// resolveModelName tests
// ---------------------------------------------------------------------------

func TestResolveModelName(t *testing.T) {
	tests := []struct {
		input string
		want  string
	}{
		{"gemini-1.5-pro", "gemini-1.5-pro"},
		{"google/gemini-1.5-pro", "gemini-1.5-pro"},
		{"provider/sub/model", "sub/model"},
		{"no-slash", "no-slash"},
	}
	for _, tt := range tests {
		t.Run(tt.input, func(t *testing.T) {
			got := resolveModelName(tt.input)
			if got != tt.want {
				t.Errorf("resolveModelName(%q) = %q, want %q", tt.input, got, tt.want)
			}
		})
	}
}

// ---------------------------------------------------------------------------
// extractTextContent tests
// ---------------------------------------------------------------------------

func TestExtractTextContent(t *testing.T) {
	tests := []struct {
		name  string
		input json.RawMessage
		want  string
	}{
		{"plain string", mustJSON("hello"), "hello"},
		{"empty", nil, ""},
		{"array with text part", mustJSON([]map[string]string{{"type": "text", "text": "hello"}}), "hello"},
		{"array with multiple text parts", mustJSON([]map[string]string{{"type": "text", "text": "hello"}, {"type": "text", "text": " world"}}), "hello world"},
		{"array without text", mustJSON([]map[string]string{{"type": "image_url"}}), ""},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got := extractTextContent(tt.input)
			if got != tt.want {
				t.Errorf("extractTextContent(%s) = %q, want %q", tt.input, got, tt.want)
			}
		})
	}
}

// ---------------------------------------------------------------------------
// parseGeminiError tests
// ---------------------------------------------------------------------------

func TestParseGeminiError_StructuredError(t *testing.T) {
	body := []byte(`{"error":{"code":400,"message":"Invalid argument","status":"INVALID_ARGUMENT"}}`)
	apiErr := parseGeminiError(400, body)

	if apiErr.Status != 400 {
		t.Errorf("Status = %d, want 400", apiErr.Status)
	}
	if apiErr.Message != "Invalid argument" {
		t.Errorf("Message = %q, want %q", apiErr.Message, "Invalid argument")
	}
	if apiErr.Type != models.ErrTypeInvalidRequest {
		t.Errorf("Type = %q, want %q", apiErr.Type, models.ErrTypeInvalidRequest)
	}
	if apiErr.Code != "provider_INVALID_ARGUMENT" {
		t.Errorf("Code = %q, want %q", apiErr.Code, "provider_INVALID_ARGUMENT")
	}
}

func TestParseGeminiError_RateLimitError(t *testing.T) {
	body := []byte(`{"error":{"code":429,"message":"Quota exceeded","status":"RESOURCE_EXHAUSTED"}}`)
	apiErr := parseGeminiError(429, body)

	if apiErr.Status != 429 {
		t.Errorf("Status = %d, want 429", apiErr.Status)
	}
	if apiErr.Type != models.ErrTypeRateLimit {
		t.Errorf("Type = %q, want %q", apiErr.Type, models.ErrTypeRateLimit)
	}
}

func TestParseGeminiError_UnstructuredBody(t *testing.T) {
	body := []byte("some raw error text")
	apiErr := parseGeminiError(500, body)

	if apiErr.Status != 502 {
		t.Errorf("Status = %d, want 502 (ErrUpstreamProvider)", apiErr.Status)
	}
	if !strings.Contains(apiErr.Message, "some raw error text") {
		t.Errorf("Message = %q, should contain the raw text", apiErr.Message)
	}
}

func TestParseGeminiError_LongBody(t *testing.T) {
	// Bodies longer than 500 chars get truncated.
	body := make([]byte, 600)
	for i := range body {
		body[i] = 'x'
	}
	apiErr := parseGeminiError(500, body)

	if !strings.HasSuffix(apiErr.Message, "...") {
		t.Errorf("long body should be truncated with '...' suffix")
	}
}

// ---------------------------------------------------------------------------
// mapGeminiStatus tests
// ---------------------------------------------------------------------------

func TestMapGeminiStatus(t *testing.T) {
	tests := []struct {
		input string
		want  int
	}{
		{"INVALID_ARGUMENT", 400},
		{"UNAUTHENTICATED", 401},
		{"PERMISSION_DENIED", 403},
		{"NOT_FOUND", 404},
		{"RESOURCE_EXHAUSTED", 429},
		{"UNKNOWN", 502},
	}
	for _, tt := range tests {
		t.Run(tt.input, func(t *testing.T) {
			got := mapGeminiStatus(tt.input)
			if got != tt.want {
				t.Errorf("mapGeminiStatus(%q) = %d, want %d", tt.input, got, tt.want)
			}
		})
	}
}

// ---------------------------------------------------------------------------
// mapGeminiErrorType tests
// ---------------------------------------------------------------------------

func TestMapGeminiErrorType(t *testing.T) {
	tests := []struct {
		input string
		want  string
	}{
		{"INVALID_ARGUMENT", models.ErrTypeInvalidRequest},
		{"UNAUTHENTICATED", models.ErrTypeAuthentication},
		{"PERMISSION_DENIED", models.ErrTypePermission},
		{"NOT_FOUND", models.ErrTypeNotFound},
		{"RESOURCE_EXHAUSTED", models.ErrTypeRateLimit},
		{"INTERNAL", models.ErrTypeUpstream},
	}
	for _, tt := range tests {
		t.Run(tt.input, func(t *testing.T) {
			got := mapGeminiErrorType(tt.input)
			if got != tt.want {
				t.Errorf("mapGeminiErrorType(%q) = %q, want %q", tt.input, got, tt.want)
			}
		})
	}
}

// Gemini reports thinking tokens as thoughtsTokenCount, separate from
// candidatesTokenCount, but bills them as output. CompletionTokens must fold
// them in, or thinking-on runs (the cluster-RCA agent's default) under-bill by
// exactly their thinking cost — invisibly, since cost is derived from it.
func TestTranslateResponse_FoldsThinkingTokensIntoCompletion(t *testing.T) {
	resp := &geminiResponse{
		UsageMetadata: &geminiUsageMetadata{
			PromptTokenCount:     usageCount(100),
			CandidatesTokenCount: usageCount(40),
			ThoughtsTokenCount:   25,
			TotalTokenCount:      165,
		},
	}

	out := translateResponse(resp, "gemini-3.5-flash")

	if out.Usage == nil {
		t.Fatal("expected usage to be populated")
	}
	if got, want := out.Usage.CompletionTokens, 65; got != want {
		t.Fatalf("CompletionTokens = %d, want %d (candidates 40 + thoughts 25)", got, want)
	}
	if got, want := out.Usage.PromptTokens, 100; got != want {
		t.Fatalf("PromptTokens = %d, want %d", got, want)
	}
}

func TestTranslateResponse_PreservesCachedTokensWithoutInventingCacheHits(t *testing.T) {
	for _, value := range []*int{nil, new(int)} {
		resp := &geminiResponse{UsageMetadata: &geminiUsageMetadata{PromptTokenCount: usageCount(100),
			CachedContentTokenCount: value}}
		out := translateResponse(resp, "gemini-3.8-flash")
		if value == nil && out.Usage.PromptTokensDetails != nil {
			t.Fatal("absent provider cache usage must remain unknown")
		}
		if value != nil && (out.Usage.PromptTokensDetails == nil || string(*out.Usage.PromptTokensDetails) != `{"cached_tokens":0}`) {
			t.Fatal("explicit zero cache usage must be preserved")
		}
	}
	cached := 75
	out := translateResponse(&geminiResponse{UsageMetadata: &geminiUsageMetadata{
		PromptTokenCount: usageCount(100), CachedContentTokenCount: &cached}}, "gemini-3.8-flash")
	if out.Usage.PromptTokens != 100 || string(*out.Usage.PromptTokensDetails) != `{"cached_tokens":75}` {
		t.Fatal("cached tokens must be retained without subtracting input context")
	}
}

func TestTranslateRequest_TrailingModelTurnAppendsUserTurn(t *testing.T) {
	tests := []struct {
		name      string
		messages  []models.Message
		wantRoles []string
		wantTexts []string
	}{
		{
			name: "assistant prefill after user",
			messages: []models.Message{
				{Role: "user", Content: mustJSON("Extract JSON")},
				{Role: "assistant", Content: mustJSON("{")},
			},
			wantRoles: []string{"user", "model", "user"},
			wantTexts: []string{"Extract JSON", "{", emptyContentsFallbackText},
		},
		{
			name: "single assistant turn",
			messages: []models.Message{
				{Role: "assistant", Content: mustJSON("Previous reply")},
			},
			wantRoles: []string{"model", "user"},
			wantTexts: []string{"Previous reply", emptyContentsFallbackText},
		},
		{
			name: "empty mid-conversation system after assistant",
			messages: []models.Message{
				{Role: "user", Content: mustJSON("hi")},
				{Role: "assistant", Content: mustJSON("hello")},
				{Role: "system", Content: mustJSON("")},
			},
			wantRoles: []string{"user", "model", "user"},
			wantTexts: []string{"hi", "hello", emptyContentsFallbackText},
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			gr, _ := translateRequest(&models.ChatCompletionRequest{
				Model:    "vertex_ai/gemini-3.8-flash",
				Messages: tc.messages,
			})
			assertNoEmptyMarshalledParts(t, gr)
			if len(gr.Contents) != len(tc.wantRoles) {
				t.Fatalf("len(gr.Contents) = %d, want %d (%+v)", len(gr.Contents), len(tc.wantRoles), gr.Contents)
			}
			for i, wantRole := range tc.wantRoles {
				if gr.Contents[i].Role != wantRole {
					t.Errorf("contents[%d].Role = %q, want %q", i, gr.Contents[i].Role, wantRole)
				}
				if len(gr.Contents[i].Parts) != 1 || gr.Contents[i].Parts[0].Text != tc.wantTexts[i] {
					t.Errorf("contents[%d].Parts = %+v, want single text %q", i, gr.Contents[i].Parts, tc.wantTexts[i])
				}
			}
		})
	}

	t.Run("anthropic messages round-trip ending on assistant turn", func(t *testing.T) {
		rawAnthropic := []byte(`{
			"model": "vertex_ai/gemini-3.8-flash",
			"max_tokens": 256,
			"messages": [
				{"role": "user", "content": "Summarize the repository."},
				{"role": "assistant", "content": "Here is the summary:"}
			]
		}`)
		canonical, _, err := anthropicwire.New().RequestToCanonical(rawAnthropic)
		if err != nil {
			t.Fatalf("RequestToCanonical failed: %v", err)
		}
		gr, _ := translateRequest(canonical)
		assertNoEmptyMarshalledParts(t, gr)
		if len(gr.Contents) != 3 {
			t.Fatalf("len(gr.Contents) = %d, want 3 (%+v)", len(gr.Contents), gr.Contents)
		}
		last := gr.Contents[len(gr.Contents)-1]
		if last.Role != "user" || len(last.Parts) != 1 || last.Parts[0].Text != emptyContentsFallbackText {
			t.Fatalf("last turn = %+v, want user(%q)", last, emptyContentsFallbackText)
		}
	})
}

// The time to build the turns grows with the number of messages. It is compared
// with messages that never share a turn.
func TestTranslateRequest_ManyMessagesInOneTurn(t *testing.T) {
	const n = 60_000
	text := func(role string) models.Message {
		return models.Message{Role: role, Content: json.RawMessage(`"hi"`)}
	}
	calls := models.Message{Role: "assistant"}
	results := make([]models.Message, 0, n)
	for i := range n {
		id := fmt.Sprintf("call-%d", i)
		calls.ToolCalls = append(calls.ToolCalls, models.ToolCall{ID: id, Type: "function", Function: models.FunctionCall{Name: "f", Arguments: `{}`}})
		results = append(results, models.Message{Role: "tool", ToolCallID: id, Content: json.RawMessage(`"r"`)})
	}

	translate := func(messages []models.Message) (*geminiRequest, time.Duration) {
		start := time.Now()
		gr, _ := translateRequest(&models.ChatCompletionRequest{Model: "gemini-2.5-flash", Messages: messages})
		return gr, time.Since(start)
	}
	_, apart := translate(slices.Repeat([]models.Message{text("user"), text("assistant")}, n/2))

	for _, tc := range []struct {
		name     string
		messages []models.Message
		want     []int // parts per turn
	}{
		{"user", slices.Repeat([]models.Message{text("user")}, n), []int{n}},
		{"assistant", slices.Repeat([]models.Message{text("assistant")}, n), []int{n, 1}},
		{"text before the results", slices.Concat([]models.Message{calls, text("system")}, results), []int{n, n, 1}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			gr, took := translate(tc.messages)
			if limit := 10*apart + time.Second; took > limit {
				t.Errorf("took %v, want at most %v", took, limit)
			}
			var got []int
			for _, turn := range gr.Contents {
				got = append(got, len(turn.Parts))
			}
			if !slices.Equal(got, tc.want) {
				t.Errorf("parts per turn = %v, want %v", got, tc.want)
			}
		})
	}
}
