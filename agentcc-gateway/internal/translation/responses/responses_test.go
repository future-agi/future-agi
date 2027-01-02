package responses

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
	"github.com/futureagi/agentcc-gateway/internal/translation"
)

func TestRegistration(t *testing.T) {
	tr, ok := translation.InboundFor("responses")
	if !ok {
		t.Fatal("responses translator not registered")
	}
	if tr.Name() != "responses" {
		t.Fatalf("Name() = %q, want responses", tr.Name())
	}
}

func TestRequestToCanonical_InputsToolsParamsAndDrops(t *testing.T) {
	tr := New()

	t.Run("string input with instructions and drops", func(t *testing.T) {
		body := `{
			"model": "vertex_ai_global/gemini-3.8-flash",
			"instructions": "You are helpful.",
			"input": "Hello world",
			"temperature": 0.4,
			"top_p": 0.9,
			"max_output_tokens": 512,
			"parallel_tool_calls": true,
			"user": "user-1",
			"reasoning": {"effort": "medium"},
			"metadata": {"trace": "abc"},
			"service_tier": "auto",
			"prompt_cache_key": "cache-1",
			"safety_identifier": "safe-1",
			"truncation": "auto",
			"include": ["reasoning.encrypted_content"],
			"top_logprobs": 2,
			"max_tool_calls": 4,
			"text": {"verbosity": "low", "format": {"type": "json_object"}}
		}`
		req, drops, err := tr.RequestToCanonical([]byte(body))
		if err != nil {
			t.Fatalf("RequestToCanonical error: %v", err)
		}
		if len(req.Messages) != 2 {
			t.Fatalf("messages = %d, want 2", len(req.Messages))
		}
		if req.Messages[0].Role != "system" || string(req.Messages[0].Content) != `"You are helpful."` {
			t.Errorf("msg[0] = %+v", req.Messages[0])
		}
		if req.Messages[1].Role != "user" || string(req.Messages[1].Content) != `"Hello world"` {
			t.Errorf("msg[1] = %+v", req.Messages[1])
		}
		if req.MaxCompletionTokens == nil || *req.MaxCompletionTokens != 512 {
			t.Errorf("MaxCompletionTokens = %v, want 512", req.MaxCompletionTokens)
		}
		if req.ResponseFormat == nil || req.ResponseFormat.Type != "json_object" {
			t.Errorf("ResponseFormat = %+v, want json_object", req.ResponseFormat)
		}
		if string(req.Extra["reasoning_effort"]) != `"medium"` {
			t.Errorf("Extra[reasoning_effort] = %s, want \"medium\"", req.Extra["reasoning_effort"])
		}
		if string(req.Extra["metadata"]) != `{"trace": "abc"}` && string(req.Extra["metadata"]) != `{"trace":"abc"}` {
			t.Errorf("Extra[metadata] = %s", req.Extra["metadata"])
		}
		for _, forbidden := range []string{"service_tier", "prompt_cache_key", "safety_identifier"} {
			if _, ok := req.Extra[forbidden]; ok {
				t.Errorf("Extra unexpectedly contains %q", forbidden)
			}
		}
		wantDrops := []string{"service_tier", "prompt_cache_key", "safety_identifier", "truncation", "include", "top_logprobs", "max_tool_calls", "text.verbosity"}
		if !slices.Equal(drops, wantDrops) {
			t.Errorf("drops = %v, want %v", drops, wantDrops)
		}
	})

	t.Run("multi-turn array with developer role, multimodal parts, parallel function_call coalescing, reasoning noop", func(t *testing.T) {
		body := `{
			"model": "gemini-3.8-flash",
			"input": [
				{"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "Be concise."}]},
				{"type": "message", "role": "user", "content": [
					{"type": "input_text", "text": "Analyze this image and pdf"},
					{"type": "input_image", "image_url": "https://example.com/a.png", "detail": "high"},
					{"type": "input_file", "file_data": "data:application/pdf;base64,AAAA", "filename": "doc.pdf"}
				]},
				{"type": "reasoning", "id": "rs_1", "summary": [{"type": "summary_text", "text": "thinking"}]},
				{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Checking both."}]},
				{"type": "function_call", "id": "fc_1", "call_id": "call_1-sig-YWJj", "name": "get_weather", "arguments": "{\"city\":\"Paris\"}"},
				{"type": "function_call", "id": "fc_2", "call_id": "call_2", "name": "get_time", "arguments": "{}"},
				{"type": "function_call_output", "call_id": "call_1-sig-YWJj", "output": "72F"},
				{"type": "function_call_output", "call_id": "call_2", "output": {"time": "12:00"}}
			],
			"tools": [
				{"type": "function", "name": "get_weather", "description": "weather", "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"], "additionalProperties": false}, "strict": true},
				{"type": "function", "name": "get_time", "parameters": {"type": "object"}, "strict": false},
				{"type": "function", "name": "get_news", "parameters": {"type": "object"}}
			],
			"tool_choice": {"type": "function", "name": "get_weather"},
			"text": {"format": {"type": "json_schema", "name": "report", "description": "structured report", "strict": true, "schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}}}}
		}`
		req, _, err := tr.RequestToCanonical([]byte(body))
		if err != nil {
			t.Fatalf("RequestToCanonical error: %v", err)
		}
		if len(req.Messages) != 5 {
			t.Fatalf("messages = %d (%+v), want 5 (system, user, coalesced assistant, tool1, tool2)", len(req.Messages), req.Messages)
		}
		if req.Messages[0].Role != "system" || string(req.Messages[0].Content) != `"Be concise."` {
			t.Errorf("msg[0] = %+v", req.Messages[0])
		}
		if req.Messages[1].Role != "user" || !strings.Contains(string(req.Messages[1].Content), `"image_url"`) || !strings.Contains(string(req.Messages[1].Content), `"file_data"`) {
			t.Errorf("msg[1] multimodal content = %s", req.Messages[1].Content)
		}
		// Assistant message coalesces preceding text + both parallel function_calls.
		asst := req.Messages[2]
		if asst.Role != "assistant" || string(asst.Content) != `"Checking both."` || len(asst.ToolCalls) != 2 {
			t.Fatalf("msg[2] = %+v, want assistant with 2 coalesced tool_calls", asst)
		}
		if asst.ToolCalls[0].ID != "call_1-sig-YWJj" || asst.ToolCalls[1].ID != "call_2" {
			t.Errorf("tool call IDs = %q, %q", asst.ToolCalls[0].ID, asst.ToolCalls[1].ID)
		}
		if req.Messages[3].Role != "tool" || req.Messages[3].ToolCallID != "call_1-sig-YWJj" || string(req.Messages[3].Content) != `"72F"` {
			t.Errorf("msg[3] = %+v", req.Messages[3])
		}
		if req.Messages[4].Role != "tool" || req.Messages[4].ToolCallID != "call_2" || string(req.Messages[4].Content) != `"{\"time\":\"12:00\"}"` {
			t.Errorf("msg[4] = %+v", req.Messages[4])
		}
		if len(req.Tools) != 3 {
			t.Fatalf("tools = %d, want 3", len(req.Tools))
		}
		if req.Tools[0].Function.Strict == nil || !*req.Tools[0].Function.Strict {
			t.Errorf("tools[0].Strict = %v, want true", req.Tools[0].Function.Strict)
		}
		if req.Tools[1].Function.Strict == nil || *req.Tools[1].Function.Strict {
			t.Errorf("tools[1].Strict = %v, want false", req.Tools[1].Function.Strict)
		}
		if req.Tools[2].Function.Strict != nil {
			t.Errorf("tools[2].Strict = %v, want nil", req.Tools[2].Function.Strict)
		}
		if !strings.Contains(string(req.ToolChoice), `"function":{"name":"get_weather"}`) {
			t.Errorf("ToolChoice = %s", req.ToolChoice)
		}
		if req.ResponseFormat == nil || req.ResponseFormat.Type != "json_schema" || !strings.Contains(string(req.ResponseFormat.JSONSchema), `"name":"report"`) {
			t.Errorf("ResponseFormat = %+v", req.ResponseFormat)
		}
	})

	t.Run("allowed_tools tool_choice translates cleanly for ParseAllowedToolsChoice", func(t *testing.T) {
		body := `{
			"model": "gemini-3.8-flash",
			"input": "hi",
			"tools": [
				{"type": "function", "name": "a", "parameters": {"type": "object"}},
				{"type": "function", "name": "b", "parameters": {"type": "object"}}
			],
			"tool_choice": {"type": "allowed_tools", "mode": "required", "tools": [{"type": "function", "name": "a"}]}
		}`
		req, _, err := tr.RequestToCanonical([]byte(body))
		if err != nil {
			t.Fatalf("RequestToCanonical error: %v", err)
		}
		parsed, err := models.ParseAllowedToolsChoice(req.ToolChoice)
		if err != nil || parsed == nil || parsed.Mode != "required" || !slices.Equal(parsed.Names, []string{"a"}) {
			t.Fatalf("ParseAllowedToolsChoice = %+v, err=%v", parsed, err)
		}
	})
}

func TestRequestToCanonical_PreservesReasoningHistory(t *testing.T) {
	tr := New()
	req, _, err := tr.RequestToCanonical([]byte(`{
		"model":"gemini-3.8-flash",
		"input":[
			{"type":"message","role":"user","content":"What is next?"},
			{"type":"reasoning","summary":[
				{"type":"summary_text","text":"First inspect the prior result."},
				{"type":"summary_text","text":"Then choose the next tool."}
			]},
			{"type":"message","role":"assistant","content":[{"type":"output_text","text":"I will inspect it."}]}
		]
	}`))
	if err != nil {
		t.Fatalf("RequestToCanonical error: %v", err)
	}
	if len(req.Messages) != 2 {
		t.Fatalf("messages = %d, want 2", len(req.Messages))
	}
	got := req.Messages[1]
	if got.Role != "assistant" || got.ReasoningContent != "First inspect the prior result.\nThen choose the next tool." {
		t.Fatalf("assistant reasoning = %+v", got)
	}
}

func TestRequestToCanonical_ReasoningTurnBoundariesAndFunctionCalls(t *testing.T) {
	tr := New()

	t.Run("multi-turn reasoning does not clobber or synthesize trailing assistant", func(t *testing.T) {
		req, _, err := tr.RequestToCanonical([]byte(`{
			"model":"m",
			"input":[
				{"type":"message","role":"user","content":"Q1"},
				{"type":"reasoning","summary":[{"type":"summary_text","text":"R1"}]},
				{"type":"message","role":"assistant","content":"A1"},
				{"type":"message","role":"user","content":"Q2"},
				{"type":"reasoning","summary":[{"type":"summary_text","text":"R2"}]}
			]
		}`))
		if err != nil {
			t.Fatal(err)
		}
		if len(req.Messages) != 3 {
			t.Fatalf("messages = %d, want 3: %+v", len(req.Messages), req.Messages)
		}
		if req.Messages[1].Role != "assistant" || req.Messages[1].ReasoningContent != "R1" {
			t.Fatalf("assistant turn = %+v, want R1", req.Messages[1])
		}
		if req.Messages[2].Role != "user" || req.Messages[2].ReasoningContent != "" {
			t.Fatalf("trailing turn = %+v, want user without reasoning", req.Messages[2])
		}
	})

	t.Run("reasoning does not leak across user boundary", func(t *testing.T) {
		req, _, err := tr.RequestToCanonical([]byte(`{
			"model":"m",
			"input":[
				{"type":"message","role":"user","content":"Q1"},
				{"type":"reasoning","summary":[{"type":"summary_text","text":"R1"}]},
				{"type":"message","role":"user","content":"Q2"},
				{"type":"message","role":"assistant","content":"A2"}
			]
		}`))
		if err != nil {
			t.Fatal(err)
		}
		if len(req.Messages) != 3 {
			t.Fatalf("messages = %d, want 3: %+v", len(req.Messages), req.Messages)
		}
		if req.Messages[2].Role != "assistant" || req.Messages[2].ReasoningContent != "" {
			t.Fatalf("assistant turn = %+v, want no leaked reasoning", req.Messages[2])
		}
	})

	t.Run("reasoning attaches before coalesced function call", func(t *testing.T) {
		req, _, err := tr.RequestToCanonical([]byte(`{
			"model":"m",
			"input":[
				{"type":"message","role":"assistant","content":"text"},
				{"type":"reasoning","summary":[{"type":"summary_text","text":"R"}]},
				{"type":"function_call","call_id":"c1","name":"lookup","arguments":"{}"}
			]
		}`))
		if err != nil {
			t.Fatal(err)
		}
		if len(req.Messages) != 1 {
			t.Fatalf("messages = %d, want 1: %+v", len(req.Messages), req.Messages)
		}
		msg := req.Messages[0]
		if msg.Role != "assistant" || msg.ReasoningContent != "R" || len(msg.ToolCalls) != 1 {
			t.Fatalf("assistant turn = %+v, want reasoning and one tool call", msg)
		}
	})
}

func TestRequestToCanonical_FailLoudUnsupportedFeatures(t *testing.T) {
	tr := New()
	cases := []struct {
		name     string
		body     string
		wantCode string
	}{
		{"background true", `{"model":"m","input":"hi","background":true}`, "background_not_supported"},
		{"previous_response_id", `{"model":"m","input":"hi","previous_response_id":"resp_123"}`, "unsupported_responses_feature"},
		{"conversation", `{"model":"m","input":"hi","conversation":"conv_123"}`, "unsupported_responses_feature"},
		{"prompt", `{"model":"m","input":"hi","prompt":{"id":"pmpt_1"}}`, "unsupported_responses_feature"},
		{"item_reference", `{"model":"m","input":[{"type":"item_reference","id":"item_1"}]}`, "unsupported_responses_feature"},
		{"file_search tool", `{"model":"m","input":"hi","tools":[{"type":"file_search"}]}`, "unsupported_tool"},
		{"computer_use_preview tool", `{"model":"m","input":"hi","tools":[{"type":"computer_use_preview"}]}`, "unsupported_tool"},
		{"mcp tool", `{"model":"m","input":"hi","tools":[{"type":"mcp","server_label":"s"}]}`, "unsupported_tool"},
		{"web_search tool", `{"model":"m","input":"hi","tools":[{"type":"web_search"}]}`, "unsupported_tool"},
		{"custom tool", `{"model":"m","input":"hi","tools":[{"type":"custom","name":"code_exec"}]}`, "unsupported_tool"},
		{"custom_tool_call input", `{"model":"m","input":[{"type":"custom_tool_call","call_id":"c1","name":"code_exec","input":"print(1)"}]}`, "unsupported_responses_feature"},
		{"file_id-only image", `{"model":"m","input":[{"role":"user","content":[{"type":"input_image","file_id":"file_123"}]}]}`, "unsupported_responses_feature"},
		{"file_id-only file", `{"model":"m","input":[{"role":"user","content":[{"type":"input_file","file_id":"file_123"}]}]}`, "unsupported_responses_feature"},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			_, _, err := tr.RequestToCanonical([]byte(tc.body))
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) {
				t.Fatalf("expected *models.APIError, got %v", err)
			}
			if apiErr.Status != http.StatusBadRequest || apiErr.Code != tc.wantCode {
				t.Fatalf("got status=%d code=%q msg=%q, want 400 %q", apiErr.Status, apiErr.Code, apiErr.Message, tc.wantCode)
			}
		})
	}
}

func TestResponseFromCanonical(t *testing.T) {
	tr := New()
	cachedRaw := json.RawMessage(`{"cached_tokens":12}`)
	reasoningRaw := json.RawMessage(`{"reasoning_tokens":7}`)
	resp := &models.ChatCompletionResponse{
		ID:      "chatcmpl-fixed",
		Created: 1735000000,
		Model:   "vertex_ai_global/gemini-3.8-flash",
		Choices: []models.Choice{{
			Index:        0,
			FinishReason: "tool_calls",
			Message: models.Message{
				Role:             "assistant",
				ReasoningContent: "need weather",
				Content:          json.RawMessage(`"Checking weather."`),
				Annotations:      json.RawMessage(`[{"type":"url_citation","url":"https://example.com"}]`),
				ToolCalls: []models.ToolCall{
					{
						ID:   "call_abc-sig-c2lnMQ",
						Type: "function",
						Function: models.FunctionCall{
							Name:      "get_weather",
							Arguments: `{"city":"Paris"}`,
						},
					},
					{
						ID:   "call_def",
						Type: "function",
						Function: models.FunctionCall{
							Name:      "get_time",
							Arguments: `{}`,
						},
					},
				},
			},
		}},
		Usage: &models.Usage{
			PromptTokens:            100,
			CompletionTokens:        40,
			TotalTokens:             140,
			PromptTokensDetails:     &cachedRaw,
			CompletionTokensDetails: &reasoningRaw,
		},
	}

	out1, err := tr.ResponseFromCanonical(resp)
	if err != nil {
		t.Fatalf("ResponseFromCanonical(1): %v", err)
	}
	out2, err := tr.ResponseFromCanonical(resp)
	if err != nil {
		t.Fatalf("ResponseFromCanonical(2): %v", err)
	}

	var r1, r2 testParsedResponse
	if err := json.Unmarshal(out1, &r1); err != nil {
		t.Fatalf("unmarshal r1: %v", err)
	}
	if err := json.Unmarshal(out2, &r2); err != nil {
		t.Fatalf("unmarshal r2: %v", err)
	}
	if !strings.HasPrefix(r1.ID, "resp_") || len(r1.ID) != len("resp_")+24 {
		t.Fatalf("r1.ID = %q, want resp_<24hex>", r1.ID)
	}
	if r1.ID == r2.ID {
		t.Fatalf("ResponseFromCanonical produced duplicate ID %q", r1.ID)
	}
	if r1.Status != "completed" || r1.Object != "response" || len(r1.Output) != 4 {
		t.Fatalf("unexpected response shape: %+v", r1)
	}
	if r1.Output[0].Type != "reasoning" || r1.Output[1].Type != "message" || r1.Output[2].Type != "function_call" || r1.Output[3].Type != "function_call" {
		t.Fatalf("unexpected output order: %+v", r1.Output)
	}
	if r1.Output[2].CallID != "call_abc-sig-c2lnMQ" {
		t.Errorf("call_id signature not preserved: %q", r1.Output[2].CallID)
	}
	if r1.Usage == nil || r1.Usage.InputTokens != 100 || r1.Usage.OutputTokens != 40 || r1.Usage.InputTokensDetails.CachedTokens != 12 || r1.Usage.OutputTokensDetails.ReasoningTokens != 7 {
		t.Errorf("unexpected usage: %+v", r1.Usage)
	}

	// Cross-check compatibility with openai.ResponsesAnswer.
	chatAns, err := openai.ResponsesAnswer(out1)
	if err != nil {
		t.Fatalf("openai.ResponsesAnswer(out1) error: %v", err)
	}
	if len(chatAns.Choices) != 1 || len(chatAns.Choices[0].Message.ToolCalls) != 2 || chatAns.Choices[0].Message.ToolCalls[0].ID != "call_abc-sig-c2lnMQ" {
		t.Fatalf("ResponsesAnswer mismatch: %+v", chatAns)
	}

	// Incomplete status on finish_reason=length.
	lenResp := &models.ChatCompletionResponse{
		Model: "gemini-3.8-flash",
		Choices: []models.Choice{{
			FinishReason: "length",
			Message:      models.Message{Role: "assistant", Content: json.RawMessage(`"cut off"`)},
		}},
	}
	incBytes, err := tr.ResponseFromCanonical(lenResp)
	if err != nil {
		t.Fatalf("ResponseFromCanonical(incomplete): %v", err)
	}
	var inc testParsedResponse
	if err := json.Unmarshal(incBytes, &inc); err != nil {
		t.Fatal(err)
	}
	if inc.Status != "incomplete" || inc.IncompleteDetails == nil || inc.IncompleteDetails.Reason != "max_output_tokens" {
		t.Fatalf("incomplete response = %+v", inc)
	}

	// Empty completion must still emit required "text": "" and "annotations": [] keys.
	emptyResp := &models.ChatCompletionResponse{
		Model: "gemini-3.8-flash",
		Choices: []models.Choice{{
			FinishReason: "stop",
			Message:      models.Message{Role: "assistant", Content: json.RawMessage(`""`)},
		}},
	}
	emptyBytes, err := tr.ResponseFromCanonical(emptyResp)
	if err != nil {
		t.Fatalf("ResponseFromCanonical(empty): %v", err)
	}
	var emptyRaw map[string]any
	if err := json.Unmarshal(emptyBytes, &emptyRaw); err != nil {
		t.Fatal(err)
	}
	emptyOut := emptyRaw["output"].([]any)
	emptyMsg := emptyOut[0].(map[string]any)
	emptyPart := emptyMsg["content"].([]any)[0].(map[string]any)
	if v, ok := emptyPart["text"].(string); !ok || v != "" {
		t.Errorf("empty output_text part missing required text key: %v", emptyPart)
	}
	if _, ok := emptyPart["annotations"].([]any); !ok {
		t.Errorf("empty output_text part missing required annotations array: %v", emptyPart)
	}

	// Chat-style nested url_citation annotations flatten to Responses shape.
	citedResp := &models.ChatCompletionResponse{
		Model: "gemini-3.8-flash",
		Choices: []models.Choice{{
			FinishReason: "stop",
			Message: models.Message{
				Role:        "assistant",
				Content:     json.RawMessage(`"See source"`),
				Annotations: json.RawMessage(`[{"type":"url_citation","url_citation":{"url":"https://example.com","title":"Example","start_index":0,"end_index":10}}]`),
			},
		}},
	}
	citedBytes, err := tr.ResponseFromCanonical(citedResp)
	if err != nil {
		t.Fatalf("ResponseFromCanonical(cited): %v", err)
	}
	var citedRaw map[string]any
	if err := json.Unmarshal(citedBytes, &citedRaw); err != nil {
		t.Fatal(err)
	}
	citedPart := citedRaw["output"].([]any)[0].(map[string]any)["content"].([]any)[0].(map[string]any)
	ann := citedPart["annotations"].([]any)[0].(map[string]any)
	if ann["type"] != "url_citation" || ann["url"] != "https://example.com" || ann["title"] != "Example" {
		t.Errorf("nested url_citation was not flattened: %v", ann)
	}
	if _, hasNested := ann["url_citation"]; hasNested {
		t.Errorf("unexpected nested url_citation key left in Responses annotation: %v", ann)
	}
}

type testParsedResponse struct {
	ID                string                      `json:"id"`
	Object            string                      `json:"object"`
	CreatedAt         int64                       `json:"created_at"`
	Model             string                      `json:"model"`
	Status            string                      `json:"status"`
	IncompleteDetails *responsesIncompleteDetails `json:"incomplete_details"`
	Output            []testParsedOutputItem      `json:"output"`
	Usage             *responsesUsage             `json:"usage,omitempty"`
	Store             bool                        `json:"store"`
}

type testParsedOutputItem struct {
	ID        string                  `json:"id"`
	Type      string                  `json:"type"`
	Status    string                  `json:"status"`
	Role      string                  `json:"role"`
	Content   []testParsedContentPart `json:"content"`
	Summary   []responsesSummaryPart  `json:"summary"`
	CallID    string                  `json:"call_id"`
	Name      string                  `json:"name"`
	Arguments string                  `json:"arguments"`
}

type testParsedContentPart struct {
	Type        string          `json:"type"`
	Text        string          `json:"text"`
	Refusal     string          `json:"refusal"`
	Annotations json.RawMessage `json:"annotations"`
}

func TestStreamEventsFromCanonical_FullStateMachine(t *testing.T) {
	tr := New()
	chunks := make(chan models.StreamChunk, 10)
	strPtr := func(s string) *string { return &s }

	chunks <- models.StreamChunk{
		ID:      "chunk-1",
		Created: 1735000001,
		Model:   "vertex_ai_global/gemini-3.8-flash",
		Choices: []models.StreamChoice{{Delta: models.Delta{Role: "assistant", ReasoningContent: strPtr("think 1 ")}}},
	}
	chunks <- models.StreamChunk{
		Model:   "vertex_ai_global/gemini-3.8-flash",
		Choices: []models.StreamChoice{{Delta: models.Delta{ReasoningContent: strPtr("think 2")}}},
	}
	chunks <- models.StreamChunk{
		Model:   "vertex_ai_global/gemini-3.8-flash",
		Choices: []models.StreamChoice{{Delta: models.Delta{Content: strPtr("Hello ")}}},
	}
	chunks <- models.StreamChunk{
		Model:   "vertex_ai_global/gemini-3.8-flash",
		Choices: []models.StreamChoice{{Delta: models.Delta{Content: strPtr("world!")}}},
	}
	chunks <- models.StreamChunk{
		Model: "vertex_ai_global/gemini-3.8-flash",
		Choices: []models.StreamChoice{{Delta: models.Delta{ToolCalls: []models.ToolCallDelta{{
			Index:    0,
			ID:       "call_1-sig-YWJj",
			Type:     "function",
			Function: &models.FunctionCallDelta{Name: "get_weather", Arguments: `{"city":`},
		}}}}},
	}
	chunks <- models.StreamChunk{
		Model: "vertex_ai_global/gemini-3.8-flash",
		Choices: []models.StreamChoice{{
			Delta:        models.Delta{ToolCalls: []models.ToolCallDelta{{Index: 0, Function: &models.FunctionCallDelta{Arguments: `"Paris"}`}}}},
			FinishReason: strPtr("tool_calls"),
		}},
		Usage: &models.Usage{PromptTokens: 20, CompletionTokens: 15, TotalTokens: 35},
	}
	close(chunks)

	eventCh, errCh := tr.StreamEventsFromCanonical(context.Background(), nil, chunks)
	var rawStream bytes.Buffer
	for ev := range eventCh {
		rawStream.Write(ev)
	}
	for err := range errCh {
		if err != nil {
			t.Fatalf("stream error: %v", err)
		}
	}

	reader := streaming.NewEventReader(&rawStream)
	var types []string
	seq := 0
	var completedResp testParsedResponse
	for {
		ev, err := reader.Next()
		if len(ev.Raw) > 0 {
			var payload map[string]any
			if uErr := json.Unmarshal(ev.Data(), &payload); uErr != nil {
				t.Fatalf("event %q invalid JSON: %v", ev.Name, uErr)
			}
			if payload["type"] != ev.Name {
				t.Errorf("event header %q != payload type %v", ev.Name, payload["type"])
			}
			gotSeq, ok := payload["sequence_number"].(float64)
			if !ok || int(gotSeq) != seq {
				t.Errorf("event %q sequence_number = %v, want %d", ev.Name, payload["sequence_number"], seq)
			}
			seq++
			types = append(types, ev.Name)

			// Verify required item_id / output_index / content_index and required
			// OpenAI Responses schema keys on every added, delta, and done event.
			hasNonEmptyStr := func(m map[string]any, k string) bool {
				v, ok := m[k].(string)
				return ok && v != ""
			}
			hasNum := func(m map[string]any, k string) bool {
				_, ok := m[k].(float64)
				return ok
			}
			switch ev.Name {
			case "response.output_item.added", "response.output_item.done":
				if !hasNum(payload, "output_index") {
					t.Errorf("event %q missing output_index: %v", ev.Name, payload)
				}
				item, ok := payload["item"].(map[string]any)
				if !ok {
					t.Fatalf("event %q missing item object: %v", ev.Name, payload)
				}
				switch item["type"] {
				case "message":
					if _, ok := item["content"].([]any); !ok {
						t.Errorf("event %q message item missing required content array: %v", ev.Name, item)
					}
				case "reasoning":
					if _, ok := item["summary"].([]any); !ok {
						t.Errorf("event %q reasoning item missing required summary array: %v", ev.Name, item)
					}
				case "function_call":
					if _, ok := item["arguments"].(string); !ok {
						t.Errorf("event %q function_call item missing required arguments string: %v", ev.Name, item)
					}
					if !hasNonEmptyStr(item, "call_id") {
						t.Errorf("event %q function_call item missing call_id: %v", ev.Name, item)
					}
				}
			case "response.content_part.added", "response.content_part.done":
				if !hasNonEmptyStr(payload, "item_id") || !hasNum(payload, "output_index") || !hasNum(payload, "content_index") {
					t.Errorf("event %q missing item_id/output_index/content_index: %v", ev.Name, payload)
				}
				part, ok := payload["part"].(map[string]any)
				if !ok {
					t.Fatalf("event %q missing part object: %v", ev.Name, payload)
				}
				if part["type"] == "output_text" {
					if _, ok := part["text"].(string); !ok {
						t.Errorf("event %q output_text part missing required text key: %v", ev.Name, part)
					}
					if _, ok := part["annotations"].([]any); !ok {
						t.Errorf("event %q output_text part missing required annotations array: %v", ev.Name, part)
					}
				}
			case "response.output_text.delta", "response.output_text.done":
				if !hasNonEmptyStr(payload, "item_id") || !hasNum(payload, "output_index") || !hasNum(payload, "content_index") {
					t.Errorf("event %q missing item_id/output_index/content_index: %v", ev.Name, payload)
				}
			case "response.reasoning_summary_text.delta", "response.reasoning_summary_text.done", "response.reasoning_summary_part.added", "response.reasoning_summary_part.done":
				if !hasNonEmptyStr(payload, "item_id") || !hasNum(payload, "output_index") || !hasNum(payload, "summary_index") {
					t.Errorf("event %q missing item_id/output_index/summary_index: %v", ev.Name, payload)
				}
			case "response.function_call_arguments.delta", "response.function_call_arguments.done":
				if !hasNonEmptyStr(payload, "item_id") || !hasNum(payload, "output_index") {
					t.Errorf("event %q missing item_id/output_index: %v", ev.Name, payload)
				}
			case "response.completed":
				rawResp, _ := json.Marshal(payload["response"])
				if uErr := json.Unmarshal(rawResp, &completedResp); uErr != nil {
					t.Fatalf("unmarshal completed response: %v", uErr)
				}
			}
		}
		if err != nil {
			break
		}
	}

	wantOrder := []string{
		"response.created",
		"response.in_progress",
		"response.output_item.added",
		"response.reasoning_summary_part.added",
		"response.reasoning_summary_text.delta",
		"response.reasoning_summary_text.delta",
		"response.reasoning_summary_text.done",
		"response.reasoning_summary_part.done",
		"response.output_item.done",
		"response.output_item.added",
		"response.content_part.added",
		"response.output_text.delta",
		"response.output_text.delta",
		"response.output_text.done",
		"response.content_part.done",
		"response.output_item.done",
		"response.output_item.added",
		"response.function_call_arguments.delta",
		"response.function_call_arguments.delta",
		"response.function_call_arguments.done",
		"response.output_item.done",
		"response.completed",
	}
	if !slices.Equal(types, wantOrder) {
		t.Fatalf("event order =\n%v\nwant\n%v", types, wantOrder)
	}
	if len(completedResp.Output) != 3 {
		t.Fatalf("completed output len = %d, want 3", len(completedResp.Output))
	}
	if completedResp.Output[0].Summary[0].Text != "think 1 think 2" {
		t.Errorf("reasoning summary = %q", completedResp.Output[0].Summary[0].Text)
	}
	if completedResp.Output[1].Content[0].Text != "Hello world!" {
		t.Errorf("message text = %q", completedResp.Output[1].Content[0].Text)
	}
	if completedResp.Output[2].CallID != "call_1-sig-YWJj" || completedResp.Output[2].Arguments != `{"city":"Paris"}` {
		t.Errorf("function_call = %+v", completedResp.Output[2])
	}
	if completedResp.Usage == nil || completedResp.Usage.InputTokens != 20 || completedResp.Usage.OutputTokens != 15 {
		t.Errorf("completed usage = %+v", completedResp.Usage)
	}
}

func TestStreamEventsFromCanonical_IncompleteOnLength(t *testing.T) {
	tr := New()
	chunks := make(chan models.StreamChunk, 2)
	strPtr := func(s string) *string { return &s }
	chunks <- models.StreamChunk{
		Model: "gemini-3.8-flash",
		Choices: []models.StreamChoice{{
			Delta:        models.Delta{Content: strPtr("partial")},
			FinishReason: strPtr("length"),
		}},
	}
	close(chunks)

	eventCh, errCh := tr.StreamEventsFromCanonical(context.Background(), nil, chunks)
	var lastEvent []byte
	for ev := range eventCh {
		lastEvent = ev
	}
	for err := range errCh {
		if err != nil {
			t.Fatalf("stream error: %v", err)
		}
	}
	if !bytes.HasPrefix(lastEvent, []byte("event: response.incomplete\n")) {
		t.Fatalf("last event = %s, want response.incomplete", lastEvent)
	}
	if !strings.Contains(string(lastEvent), `"reason":"max_output_tokens"`) {
		t.Fatalf("last event missing max_output_tokens reason: %s", lastEvent)
	}
}

func TestStreamEventsFromCanonical_OutputOrderAndStoreFalse(t *testing.T) {
	tr := New()
	chunks := make(chan models.StreamChunk, 4)
	strPtr := func(s string) *string { return &s }

	// Tool call emitted before text: final output must preserve output_index order [fc(0), msg(1)].
	chunks <- models.StreamChunk{
		Model: "gemini-3.8-flash",
		Choices: []models.StreamChoice{{Delta: models.Delta{ToolCalls: []models.ToolCallDelta{{
			Index:    0,
			ID:       "call_first",
			Type:     "function",
			Function: &models.FunctionCallDelta{Name: "lookup", Arguments: `{"q":"x"}`},
		}}}}},
	}
	chunks <- models.StreamChunk{
		Model: "gemini-3.8-flash",
		Choices: []models.StreamChoice{{
			Delta:        models.Delta{Content: strPtr("After tool.")},
			FinishReason: strPtr("stop"),
		}},
	}
	close(chunks)

	rc := &models.RequestContext{Metadata: map[string]string{"responses_store": "false"}}
	eventCh, errCh := tr.StreamEventsFromCanonical(context.Background(), rc, chunks)
	var raw bytes.Buffer
	for ev := range eventCh {
		raw.Write(ev)
	}
	for err := range errCh {
		if err != nil {
			t.Fatalf("stream error: %v", err)
		}
	}

	reader := streaming.NewEventReader(&raw)
	var completed testParsedResponse
	for {
		ev, err := reader.Next()
		if len(ev.Raw) > 0 && (ev.Name == "response.created" || ev.Name == "response.completed") {
			var payload struct {
				Response testParsedResponse `json:"response"`
			}
			if uErr := json.Unmarshal(ev.Data(), &payload); uErr != nil {
				t.Fatal(uErr)
			}
			if payload.Response.Store {
				t.Errorf("event %q echoed store:true when responses_store=false", ev.Name)
			}
			if ev.Name == "response.completed" {
				completed = payload.Response
			}
		}
		if err != nil {
			break
		}
	}
	if len(completed.Output) != 2 || completed.Output[0].Type != "function_call" || completed.Output[1].Type != "message" {
		t.Fatalf("completed output order = %+v, want [function_call, message]", completed.Output)
	}
}

func TestRequestToCanonical_FunctionCallOutputRequiresCallIDAndReasoningSummaryDrop(t *testing.T) {
	tr := New()

	for _, body := range []string{
		`{"model":"gemini-3.8-flash","input":[{"type":"function_call_output","output":"ok"}]}`,
		`{"model":"gemini-3.8-flash","input":[{"type":"function_call_output","id":"fco_1","output":"ok"}]}`,
	} {
		_, _, err := tr.RequestToCanonical([]byte(body))
		var apiErr *models.APIError
		if !errors.As(err, &apiErr) || apiErr.Status != 400 || apiErr.Code != "invalid_input" {
			t.Fatalf("missing call_id (%s) error = %v, want 400 invalid_input", body, err)
		}
	}

	_, drops, err := tr.RequestToCanonical([]byte(`{
		"model": "gemini-3.8-flash",
		"input": "hi",
		"reasoning": {"effort": "high", "summary": "auto"}
	}`))
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if !slices.Contains(drops, "reasoning.summary") {
		t.Errorf("drops = %v, want reasoning.summary", drops)
	}
}

func TestStreamEventsFromCanonical_NoMetadataRaceOnImmediateCancel(t *testing.T) {
	tr := New()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	rc := &models.RequestContext{Metadata: map[string]string{"responses_store": "false"}}
	chunks := make(chan models.StreamChunk, 1)

	eventCh, errCh := tr.StreamEventsFromCanonical(ctx, rc, chunks)
	// Immediately mutate rc.Metadata on the caller goroutine before reading any
	// event (simulating ctx.Done / non-flusher finalize path) under -race.
	rc.SetMetadata("call_end", "cancelled")
	rc.Metadata["input_tokens"] = "10"
	cancel()
	close(chunks)

	for range eventCh {
	}
	for err := range errCh {
		if err != nil {
			t.Fatalf("unexpected translator err: %v", err)
		}
	}
}

func TestStreamEventsFromCanonical_RefusalWireKeysAndReasoningTextReasoningOrder(t *testing.T) {
	tr := New()
	chunks := make(chan models.StreamChunk, 5)
	strPtr := func(s string) *string { return &s }

	chunks <- models.StreamChunk{
		Model:   "gemini-3.8-flash",
		Choices: []models.StreamChoice{{Delta: models.Delta{ReasoningContent: strPtr("r1")}}},
	}
	chunks <- models.StreamChunk{
		Model:   "gemini-3.8-flash",
		Choices: []models.StreamChoice{{Delta: models.Delta{Content: strPtr("txt")}}},
	}
	chunks <- models.StreamChunk{
		Model:   "gemini-3.8-flash",
		Choices: []models.StreamChoice{{Delta: models.Delta{Refusal: strPtr("nope")}}},
	}
	chunks <- models.StreamChunk{
		Model: "gemini-3.8-flash",
		Choices: []models.StreamChoice{{
			Delta:        models.Delta{ReasoningContent: strPtr("r2")},
			FinishReason: strPtr("stop"),
		}},
	}
	close(chunks)

	eventCh, errCh := tr.StreamEventsFromCanonical(context.Background(), nil, chunks)
	var raw bytes.Buffer
	for ev := range eventCh {
		raw.Write(ev)
	}
	for err := range errCh {
		if err != nil {
			t.Fatalf("stream error: %v", err)
		}
	}

	reader := streaming.NewEventReader(&raw)
	sawRefusalAddedKey := false
	var completed testParsedResponse
	for {
		ev, err := reader.Next()
		if len(ev.Raw) > 0 {
			var payload map[string]any
			if uErr := json.Unmarshal(ev.Data(), &payload); uErr != nil {
				t.Fatal(uErr)
			}
			if ev.Name == "response.content_part.added" {
				part := payload["part"].(map[string]any)
				if part["type"] == "refusal" {
					if v, ok := part["refusal"].(string); !ok || v != "" {
						t.Errorf("refusal content_part.added missing required empty refusal string: %v", part)
					} else {
						sawRefusalAddedKey = true
					}
				}
			}
			if ev.Name == "response.completed" {
				rawResp, _ := json.Marshal(payload["response"])
				if uErr := json.Unmarshal(rawResp, &completed); uErr != nil {
					t.Fatal(uErr)
				}
			}
		}
		if err != nil {
			break
		}
	}
	if !sawRefusalAddedKey {
		t.Fatalf("expected refusal content_part.added with empty refusal key")
	}
	if len(completed.Output) != 4 ||
		completed.Output[0].Type != "reasoning" ||
		completed.Output[1].Type != "message" ||
		completed.Output[2].Type != "message" ||
		completed.Output[3].Type != "reasoning" {
		t.Fatalf("completed output = %+v, want [reasoning, message(text), message(refusal), reasoning]", completed.Output)
	}
	if completed.Output[2].Content[0].Type != "refusal" || completed.Output[2].Content[0].Refusal != "nope" {
		t.Errorf("refusal output = %+v", completed.Output[2])
	}
}
