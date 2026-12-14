package anthropic

import (
	"bytes"
	"encoding/json"
	"errors"
	"reflect"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	geminitrans "github.com/futureagi/agentcc-gateway/internal/translation/gemini"
)

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

func intPtr(v int) *int             { return &v }
func float64Ptr(v float64) *float64 { return &v }

// ---------------------------------------------------------------------------
// translateRequest tests
// ---------------------------------------------------------------------------

func TestTranslateRequest_BasicChat(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "claude-3-opus-20240229",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"Hello, Claude!"`)},
		},
	}

	ar, err := translateRequest(req)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if ar.Model != "claude-3-opus-20240229" {
		t.Errorf("model = %q, want %q", ar.Model, "claude-3-opus-20240229")
	}
	if len(ar.Messages) != 1 {
		t.Fatalf("messages length = %d, want 1", len(ar.Messages))
	}
	if ar.Messages[0].Role != "user" {
		t.Errorf("message role = %q, want %q", ar.Messages[0].Role, "user")
	}

	// Content should be wrapped as a text block array.
	var blocks []anthropicContentBlock
	if err := json.Unmarshal(ar.Messages[0].Content, &blocks); err != nil {
		t.Fatalf("failed to unmarshal content blocks: %v", err)
	}
	if len(blocks) != 1 || blocks[0].Type != "text" || blocks[0].Text != "Hello, Claude!" {
		t.Errorf("unexpected content blocks: %+v", blocks)
	}
}

func TestTranslateRequest_ResponseFormatJSONSchema(t *testing.T) {
	schema := json.RawMessage(`{"name":"answer","schema":{"type":"object","properties":{"result":{"type":"string"}},"required":["result"],"additionalProperties":false},"strict":true}`)
	req := &models.ChatCompletionRequest{
		Model:    "claude-haiku-4-5",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"Return JSON"`)}},
		ResponseFormat: &models.ResponseFormat{
			Type:       "json_schema",
			JSONSchema: schema,
		},
	}

	ar, err := translateRequest(req)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if ar.OutputConfig == nil || ar.OutputConfig.Format == nil {
		t.Fatal("OutputConfig.Format should not be nil")
	}
	if ar.OutputConfig.Format.Type != "json_schema" {
		t.Fatalf("format.type = %q, want %q", ar.OutputConfig.Format.Type, "json_schema")
	}

	var parsed map[string]any
	if err := json.Unmarshal(ar.OutputConfig.Format.Schema, &parsed); err != nil {
		t.Fatalf("failed to unmarshal schema: %v", err)
	}
	if parsed["type"] != "object" {
		t.Fatalf("schema type = %v, want object", parsed["type"])
	}
	if _, ok := parsed["strict"]; ok {
		t.Fatal("schema should not include OpenAI wrapper fields like strict")
	}
}

func TestTranslateRequest_SystemMessageExtraction(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "claude-3-sonnet-20240229",
		Messages: []models.Message{
			{Role: "system", Content: json.RawMessage(`"You are a helpful assistant."`)},
			{Role: "user", Content: json.RawMessage(`"Hi"`)},
		},
	}

	ar, err := translateRequest(req)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if ar.System != "You are a helpful assistant." {
		t.Errorf("system = %q, want %q", ar.System, "You are a helpful assistant.")
	}
	// System messages should NOT appear in the messages array.
	if len(ar.Messages) != 1 {
		t.Fatalf("messages length = %d, want 1 (system should be extracted)", len(ar.Messages))
	}
	if ar.Messages[0].Role != "user" {
		t.Errorf("remaining message role = %q, want %q", ar.Messages[0].Role, "user")
	}
}

func TestTranslateRequest_MultipleSystemMessages(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "claude-3-sonnet-20240229",
		Messages: []models.Message{
			{Role: "system", Content: json.RawMessage(`"You are helpful."`)},
			{Role: "system", Content: json.RawMessage(`"Be concise."`)},
			{Role: "user", Content: json.RawMessage(`"Hi"`)},
		},
	}

	ar, err := translateRequest(req)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if ar.System != "You are helpful.\n\nBe concise." {
		t.Errorf("system = %q, want %q", ar.System, "You are helpful.\n\nBe concise.")
	}
	if len(ar.Messages) != 1 {
		t.Fatalf("messages length = %d, want 1", len(ar.Messages))
	}
}

func TestTranslateRequest_MaxTokensDefault(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "claude-3-sonnet-20240229",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"Hi"`)},
		},
		// No MaxTokens or MaxCompletionTokens set.
	}

	ar, err := translateRequest(req)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if ar.MaxTokens != 4096 {
		t.Errorf("max_tokens = %d, want 4096 (default)", ar.MaxTokens)
	}
}

func TestTranslateRequest_MaxTokensExplicit(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "claude-3-sonnet-20240229",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"Hi"`)},
		},
		MaxTokens: intPtr(2048),
	}

	ar, err := translateRequest(req)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if ar.MaxTokens != 2048 {
		t.Errorf("max_tokens = %d, want 2048", ar.MaxTokens)
	}
}

func TestTranslateRequest_MaxCompletionTokensFallback(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "claude-3-sonnet-20240229",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"Hi"`)},
		},
		MaxCompletionTokens: intPtr(8192),
	}

	ar, err := translateRequest(req)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if ar.MaxTokens != 8192 {
		t.Errorf("max_tokens = %d, want 8192 (from MaxCompletionTokens)", ar.MaxTokens)
	}
}

func TestTranslateRequest_MaxTokensTakesPrecedence(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "claude-3-sonnet-20240229",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"Hi"`)},
		},
		MaxTokens:           intPtr(1024),
		MaxCompletionTokens: intPtr(8192),
	}

	ar, err := translateRequest(req)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if ar.MaxTokens != 1024 {
		t.Errorf("max_tokens = %d, want 1024 (MaxTokens takes precedence)", ar.MaxTokens)
	}
}

func TestTranslateRequest_StopSequencesArray(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "claude-3-sonnet-20240229",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"Hi"`)},
		},
		Stop: json.RawMessage(`["stop1","stop2"]`),
	}

	ar, err := translateRequest(req)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(ar.StopSequences) != 2 {
		t.Fatalf("stop_sequences length = %d, want 2", len(ar.StopSequences))
	}
	if ar.StopSequences[0] != "stop1" || ar.StopSequences[1] != "stop2" {
		t.Errorf("stop_sequences = %v, want [stop1 stop2]", ar.StopSequences)
	}
}

func TestTranslateRequest_StopSequencesSingleString(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "claude-3-sonnet-20240229",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"Hi"`)},
		},
		Stop: json.RawMessage(`"end"`),
	}

	ar, err := translateRequest(req)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(ar.StopSequences) != 1 {
		t.Fatalf("stop_sequences length = %d, want 1", len(ar.StopSequences))
	}
	if ar.StopSequences[0] != "end" {
		t.Errorf("stop_sequences[0] = %q, want %q", ar.StopSequences[0], "end")
	}
}

func TestTranslateRequest_TemperatureAndTopP(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "claude-3-sonnet-20240229",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"Hi"`)},
		},
		Temperature: float64Ptr(0.7),
		TopP:        float64Ptr(0.9),
	}

	ar, err := translateRequest(req)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if ar.Temperature == nil || *ar.Temperature != 0.7 {
		t.Errorf("temperature = %v, want 0.7", ar.Temperature)
	}
	if ar.TopP == nil || *ar.TopP != 0.9 {
		t.Errorf("top_p = %v, want 0.9", ar.TopP)
	}
}

func TestTranslateRequest_ToolsTranslation(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "claude-3-sonnet-20240229",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"What is the weather?"`)},
		},
		Tools: []models.Tool{
			{
				Type: "function",
				Function: models.ToolFunction{
					Name:        "get_weather",
					Description: "Get current weather",
					Parameters:  json.RawMessage(`{"type":"object","properties":{"location":{"type":"string"}}}`),
				},
			},
		},
	}

	ar, err := translateRequest(req)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(ar.Tools) != 1 {
		t.Fatalf("tools length = %d, want 1", len(ar.Tools))
	}
	tool := decodeTool(t, ar.Tools[0])
	if tool.Name != "get_weather" {
		t.Errorf("tool name = %q, want %q", tool.Name, "get_weather")
	}
	if tool.Description != "Get current weather" {
		t.Errorf("tool description = %q, want %q", tool.Description, "Get current weather")
	}
	if string(tool.InputSchema) != `{"type":"object","properties":{"location":{"type":"string"}}}` {
		t.Errorf("tool input_schema = %s", string(tool.InputSchema))
	}
}

// decodeTool reads back one entry of the raw tools array.
func decodeTool(t *testing.T, raw json.RawMessage) anthropicTool {
	t.Helper()
	var tool anthropicTool
	if err := json.Unmarshal(raw, &tool); err != nil {
		t.Fatalf("decoding tool %s: %v", raw, err)
	}
	return tool
}

func TestTranslateRequest_ValidatedGeminiFunctionWithNoArguments(t *testing.T) {
	body := `{"contents":[{"role":"user","parts":[{"text":"synthetic"}]}],"tools":[{"functionDeclarations":[{"name":"first"}]}],"toolConfig":{"functionCallingConfig":{"mode":"VALIDATED"}}}`
	req, _, err := geminitrans.New().RequestToCanonical([]byte(body))
	if err != nil {
		t.Fatal(err)
	}
	ar, err := translateRequest(req)
	if err != nil {
		t.Fatal(err)
	}
	if len(ar.Tools) != 1 {
		t.Fatalf("tools = %s, want one declaration", ar.Tools)
	}
	var tool struct {
		Name   string         `json:"name"`
		Strict bool           `json:"strict"`
		Schema map[string]any `json:"input_schema"`
	}
	if err := json.Unmarshal(ar.Tools[0], &tool); err != nil {
		t.Fatal(err)
	}
	want := map[string]any{"type": "object", "properties": map[string]any{}, "additionalProperties": false}
	if tool.Name != "first" || !tool.Strict || !reflect.DeepEqual(tool.Schema, want) {
		t.Fatalf("expected a strict zero-argument tool, got %s", ar.Tools[0])
	}
	explicitNull := strings.Replace(body, `"name":"first"`, `"name":"first","parameters":null`, 1)
	withNull, _, err := geminitrans.New().RequestToCanonical([]byte(explicitNull))
	if err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(req.Tools, withNull.Tools) {
		t.Fatal("null and omitted parameters produced different canonical declarations")
	}
	other, err := translateRequest(withNull)
	if err != nil || !reflect.DeepEqual(ar.Tools, other.Tools) {
		t.Fatalf("null and omitted parameters must send the same strict tool: %v", err)
	}
}

func TestTranslateRequest_ToolStrictForwarded(t *testing.T) {
	strictTrue, strictFalse := true, false
	for _, tc := range []struct {
		name   string
		strict *bool
		want   string // raw JSON of the strict field, "" when omitted
	}{
		{name: "true", strict: &strictTrue, want: "true"},
		{name: "false", strict: &strictFalse, want: "false"},
		{name: "omitted", strict: nil, want: ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := &models.ChatCompletionRequest{
				Model:    "claude-3-sonnet-20240229",
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
				Tools: []models.Tool{{
					Type: "function",
					Function: models.ToolFunction{
						Name:       "get_weather",
						Parameters: json.RawMessage(`{"type":"object"}`),
						Strict:     tc.strict,
					},
				}},
			}
			ar, err := translateRequest(req)
			if err != nil {
				t.Fatalf("unexpected error: %v", err)
			}
			if len(ar.Tools) != 1 {
				t.Fatalf("tools length = %d, want 1", len(ar.Tools))
			}
			var wire map[string]json.RawMessage
			if err := json.Unmarshal(ar.Tools[0], &wire); err != nil {
				t.Fatalf("decoding tool %s: %v", ar.Tools[0], err)
			}
			if got := string(wire["strict"]); got != tc.want {
				t.Errorf("strict = %q, want %q in %s", got, tc.want, ar.Tools[0])
			}
			if string(wire["input_schema"]) != `{"type":"object"}` {
				t.Errorf("input_schema = %s, want it unchanged", wire["input_schema"])
			}
		})
	}
}

// A non-function tool with no original bytes has nothing to forward — it can
// only have been built in Go, never parsed off the wire.
func TestTranslateRequest_ToolsSkipNonFunctionWithoutRawBytes(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "claude-3-sonnet-20240229",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"Hi"`)},
		},
		Tools: []models.Tool{
			{Type: "not_a_function", Function: models.ToolFunction{Name: "skip_me"}},
			{Type: "function", Function: models.ToolFunction{Name: "keep_me", Parameters: json.RawMessage(`{}`)}},
		},
	}

	ar, err := translateRequest(req)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(ar.Tools) != 1 {
		t.Fatalf("tools length = %d, want 1 (a non-function tool with no raw bytes has nothing to send)", len(ar.Tools))
	}
	if got := decodeTool(t, ar.Tools[0]).Name; got != "keep_me" {
		t.Errorf("tool name = %q, want %q", got, "keep_me")
	}
}

// The real case: a server tool arrives as JSON, so its bytes are kept and must
// reach Anthropic unchanged. Dropping it is what made web search a silent no-op.
func TestTranslateRequest_ForwardsServerToolsVerbatim(t *testing.T) {
	const webSearch = `{"type":"web_search_20250305","name":"web_search","max_uses":5,` +
		`"allowed_domains":["example.com"],` +
		`"user_location":{"type":"approximate","city":"San Francisco","country":"US"}}`

	body := []byte(`{"model":"claude-sonnet-4-20250514","messages":[{"role":"user","content":"hi"}],` +
		`"tools":[` + webSearch + `,` +
		`{"type":"function","function":{"name":"keep_me","parameters":{}}}]}`)

	var req models.ChatCompletionRequest
	if err := json.Unmarshal(body, &req); err != nil {
		t.Fatalf("unmarshaling request: %v", err)
	}

	ar, err := translateRequest(&req)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(ar.Tools) != 2 {
		t.Fatalf("tools length = %d, want 2 (server tool + function tool)", len(ar.Tools))
	}

	// Byte-for-byte: max_uses, allowed_domains and user_location have nowhere
	// to live on the canonical struct, so anything short of the original bytes
	// loses them.
	var got, want interface{}
	if err := json.Unmarshal(ar.Tools[0], &got); err != nil {
		t.Fatalf("decoding forwarded server tool: %v", err)
	}
	if err := json.Unmarshal([]byte(webSearch), &want); err != nil {
		t.Fatalf("decoding expected server tool: %v", err)
	}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("server tool was not forwarded verbatim\n got %s\nwant %s", ar.Tools[0], webSearch)
	}

	if name := decodeTool(t, ar.Tools[1]).Name; name != "keep_me" {
		t.Errorf("function tool name = %q, want %q", name, "keep_me")
	}
}

// Version strings change — 20250305, 20260209, 20260318 and whatever follows.
// The passthrough must key on "not a function", never on a known-version list.
func TestTranslateRequest_ForwardsUnknownServerToolVersions(t *testing.T) {
	for _, toolType := range []string{
		"web_search_20250305",
		"web_search_20260209",
		"web_search_20260318",
		"web_search_29991231",
		"code_execution_20260120",
	} {
		t.Run(toolType, func(t *testing.T) {
			body := []byte(`{"model":"claude-sonnet-4-20250514","messages":[{"role":"user","content":"hi"}],` +
				`"tools":[{"type":"` + toolType + `","name":"t"}]}`)

			var req models.ChatCompletionRequest
			if err := json.Unmarshal(body, &req); err != nil {
				t.Fatalf("unmarshaling request: %v", err)
			}
			ar, err := translateRequest(&req)
			if err != nil {
				t.Fatalf("unexpected error: %v", err)
			}
			if len(ar.Tools) != 1 {
				t.Fatalf("tools length = %d, want 1 — %q was dropped", len(ar.Tools), toolType)
			}
		})
	}
}

func TestTranslateRequest_ToolChoiceAuto(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "claude-3-sonnet-20240229",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"Hi"`)},
		},
		ToolChoice: json.RawMessage(`"auto"`),
	}

	ar, err := translateRequest(req)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if ar.ToolChoice == nil {
		t.Fatal("tool_choice is nil, want auto")
	}
	if ar.ToolChoice.Type != "auto" {
		t.Errorf("tool_choice.type = %q, want %q", ar.ToolChoice.Type, "auto")
	}
}

func TestTranslateRequest_ToolChoiceNone(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "claude-3-sonnet-20240229",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"Hi"`)},
		},
		ToolChoice: json.RawMessage(`"none"`),
	}

	ar, err := translateRequest(req)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if ar.ToolChoice == nil || ar.ToolChoice.Type != "none" {
		t.Errorf("tool_choice = %+v, want {type: none}", ar.ToolChoice)
	}
}

func TestTranslateRequest_AllowedToolsRestrictsDeclarations(t *testing.T) {
	for _, tc := range []struct {
		mode       string
		wantChoice string
	}{
		{mode: "auto", wantChoice: "auto"},
		{mode: "required", wantChoice: "any"},
	} {
		t.Run(tc.mode, func(t *testing.T) {
			body := []byte(`{"model":"claude-sonnet-4-20250514","messages":[{"role":"user","content":"Hi"}],` +
				`"tools":[{"type":"function","function":{"name":"tool_a"}},{"type":"function","function":{"name":"tool_b"}}],` +
				`"tool_choice":{"type":"allowed_tools","allowed_tools":{"mode":"` + tc.mode + `","tools":[{"type":"function","function":{"name":"tool_b"}}]}}}`)
			var req models.ChatCompletionRequest
			if err := json.Unmarshal(body, &req); err != nil {
				t.Fatal(err)
			}
			ar, err := translateRequest(&req)
			if err != nil {
				t.Fatal(err)
			}
			if len(ar.Tools) != 1 || decodeTool(t, ar.Tools[0]).Name != "tool_b" {
				t.Fatalf("forwarded tools = %s, want only tool_b", ar.Tools)
			}
			if ar.ToolChoice == nil || ar.ToolChoice.Type != tc.wantChoice {
				t.Fatalf("tool_choice = %+v, want %s", ar.ToolChoice, tc.wantChoice)
			}
		})
	}
}

func TestTranslateRequest_DisablesParallelToolUse(t *testing.T) {
	body := []byte(`{"model":"claude-sonnet-4-20250514","messages":[{"role":"user","content":"Hi"}],` +
		`"tools":[{"type":"function","function":{"name":"tool_b"}}],` +
		`"tool_choice":{"type":"function","function":{"name":"tool_b"}},"parallel_tool_calls":false}`)
	var req models.ChatCompletionRequest
	if err := json.Unmarshal(body, &req); err != nil {
		t.Fatal(err)
	}
	ar, err := translateRequest(&req)
	if err != nil {
		t.Fatal(err)
	}
	if ar.ToolChoice == nil || ar.ToolChoice.Type != "tool" || ar.ToolChoice.Name != "tool_b" || !ar.ToolChoice.DisableParallelToolUse {
		t.Fatalf("tool_choice = %+v, want tool_b with disable_parallel_tool_use", ar.ToolChoice)
	}
	encoded, err := json.Marshal(ar)
	if err != nil {
		t.Fatal(err)
	}
	if !json.Valid(encoded) || !bytes.Contains(encoded, []byte(`"disable_parallel_tool_use":true`)) {
		t.Fatalf("forwarded request lacks disable_parallel_tool_use: %s", encoded)
	}
}

func TestTranslateRequest_PreservesAllowedCallersForAnthropic(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model:    "claude-sonnet-4-20250514",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"Hi"`)}},
		Tools: []models.Tool{{
			Type:           "function",
			Function:       models.ToolFunction{Name: "tool_a", Parameters: json.RawMessage(`{"type":"object"}`)},
			AllowedCallers: []string{"code_execution_20260120"},
		}},
	}
	ar, err := translateRequest(req)
	if err != nil {
		t.Fatal(err)
	}
	if len(ar.Tools) != 1 || !bytes.Contains(ar.Tools[0], []byte(`"allowed_callers":["code_execution_20260120"]`)) {
		t.Fatalf("forwarded tools lost allowed_callers: %s", ar.Tools)
	}
}

func TestTranslateRequest_ToolChoiceRequired(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "claude-3-sonnet-20240229",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"Hi"`)},
		},
		ToolChoice: json.RawMessage(`"required"`),
	}

	ar, err := translateRequest(req)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if ar.ToolChoice == nil {
		t.Fatal("tool_choice is nil, want any")
	}
	if ar.ToolChoice.Type != "any" {
		t.Errorf("tool_choice.type = %q, want %q (required maps to any)", ar.ToolChoice.Type, "any")
	}
}

func TestTranslateRequest_ToolChoiceSpecificFunction(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "claude-3-sonnet-20240229",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"Hi"`)},
		},
		ToolChoice: json.RawMessage(`{"type":"function","function":{"name":"my_func"}}`),
	}

	ar, err := translateRequest(req)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if ar.ToolChoice == nil {
		t.Fatal("tool_choice is nil, want specific function")
	}
	if ar.ToolChoice.Type != "tool" {
		t.Errorf("tool_choice.type = %q, want %q", ar.ToolChoice.Type, "tool")
	}
	if ar.ToolChoice.Name != "my_func" {
		t.Errorf("tool_choice.name = %q, want %q", ar.ToolChoice.Name, "my_func")
	}
}

func TestTranslateRequest_ModelNameWithSlash(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "anthropic/claude-3-sonnet-20240229",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"Hi"`)},
		},
	}

	ar, err := translateRequest(req)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if ar.Model != "claude-3-sonnet-20240229" {
		t.Errorf("model = %q, want %q (slash prefix should be stripped)", ar.Model, "claude-3-sonnet-20240229")
	}
}

// ---------------------------------------------------------------------------
// translateMessage tests
// ---------------------------------------------------------------------------

func TestTranslateMessage_StandardText(t *testing.T) {
	msg := models.Message{
		Role:    "user",
		Content: json.RawMessage(`"Hello world"`),
	}

	am, err := translateMessage(msg)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if am.Role != "user" {
		t.Errorf("role = %q, want %q", am.Role, "user")
	}

	var blocks []anthropicContentBlock
	if err := json.Unmarshal(am.Content, &blocks); err != nil {
		t.Fatalf("failed to unmarshal content: %v", err)
	}
	if len(blocks) != 1 || blocks[0].Type != "text" || blocks[0].Text != "Hello world" {
		t.Errorf("unexpected content blocks: %+v", blocks)
	}
}

func TestTranslateMessage_ToolResultMessage(t *testing.T) {
	msg := models.Message{
		Role:       "tool",
		Content:    json.RawMessage(`"The weather is sunny"`),
		ToolCallID: "toolu_abc",
	}

	am, err := translateMessage(msg)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if am.Role != "user" {
		t.Errorf("role = %q, want %q", am.Role, "user")
	}

	var blocks []anthropicContentBlock
	if err := json.Unmarshal(am.Content, &blocks); err != nil {
		t.Fatalf("failed to unmarshal content: %v", err)
	}
	if len(blocks) != 1 {
		t.Fatalf("blocks length = %d, want 1", len(blocks))
	}
	if blocks[0].Type != "tool_result" {
		t.Errorf("block type = %q, want %q", blocks[0].Type, "tool_result")
	}
	if blocks[0].ToolUseID != "toolu_abc" {
		t.Errorf("tool_use_id = %q, want %q", blocks[0].ToolUseID, "toolu_abc")
	}
	// The content field of the tool_result block should contain the text.
	var innerContent []struct {
		Type string `json:"type"`
		Text string `json:"text"`
	}
	if err := json.Unmarshal(blocks[0].Content, &innerContent); err != nil {
		t.Fatalf("failed to unmarshal inner content: %v", err)
	}
	if len(innerContent) != 1 || innerContent[0].Text != "The weather is sunny" {
		t.Errorf("inner content = %+v, want text 'The weather is sunny'", innerContent)
	}
}

func TestTranslateMessage_AssistantWithToolCalls(t *testing.T) {
	msg := models.Message{
		Role:    "assistant",
		Content: json.RawMessage(`"Let me check that."`),
		ToolCalls: []models.ToolCall{
			{
				ID:   "toolu_123",
				Type: "function",
				Function: models.FunctionCall{
					Name:      "get_weather",
					Arguments: `{"location":"NYC"}`,
				},
			},
		},
	}

	am, err := translateMessage(msg)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if am.Role != "assistant" {
		t.Errorf("role = %q, want %q", am.Role, "assistant")
	}

	var blocks []anthropicContentBlock
	if err := json.Unmarshal(am.Content, &blocks); err != nil {
		t.Fatalf("failed to unmarshal content: %v", err)
	}
	// Should have text block + tool_use block.
	if len(blocks) != 2 {
		t.Fatalf("blocks length = %d, want 2", len(blocks))
	}
	if blocks[0].Type != "text" || blocks[0].Text != "Let me check that." {
		t.Errorf("first block = %+v, want text block", blocks[0])
	}
	if blocks[1].Type != "tool_use" {
		t.Errorf("second block type = %q, want %q", blocks[1].Type, "tool_use")
	}
	if blocks[1].ID != "toolu_123" {
		t.Errorf("tool_use id = %q, want %q", blocks[1].ID, "toolu_123")
	}
	if blocks[1].Name != "get_weather" {
		t.Errorf("tool_use name = %q, want %q", blocks[1].Name, "get_weather")
	}
	if string(blocks[1].Input) != `{"location":"NYC"}` {
		t.Errorf("tool_use input = %s, want %s", string(blocks[1].Input), `{"location":"NYC"}`)
	}
}

func TestTranslateMessage_AssistantToolCallsWithoutText(t *testing.T) {
	msg := models.Message{
		Role: "assistant",
		// Empty content, only tool calls.
		ToolCalls: []models.ToolCall{
			{
				ID:   "toolu_456",
				Type: "function",
				Function: models.FunctionCall{
					Name:      "search",
					Arguments: `{"q":"test"}`,
				},
			},
		},
	}

	am, err := translateMessage(msg)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	var blocks []anthropicContentBlock
	if err := json.Unmarshal(am.Content, &blocks); err != nil {
		t.Fatalf("failed to unmarshal content: %v", err)
	}
	// Only tool_use block, no text.
	if len(blocks) != 1 {
		t.Fatalf("blocks length = %d, want 1", len(blocks))
	}
	if blocks[0].Type != "tool_use" {
		t.Errorf("block type = %q, want %q", blocks[0].Type, "tool_use")
	}
}

// ---------------------------------------------------------------------------
// translateResponse tests
// ---------------------------------------------------------------------------

func TestTranslateResponse_TextResponse(t *testing.T) {
	resp := &anthropicResponse{
		ID:    "msg_abc",
		Type:  "message",
		Model: "claude-3-sonnet-20240229",
		Role:  "assistant",
		Content: []anthropicContentBlock{
			{Type: "text", Text: "Hello! How can I help?"},
		},
		StopReason: "end_turn",
		Usage:      anthropicUsage{InputTokens: 10, OutputTokens: 15},
	}

	result := translateResponse(resp)

	if result.ID != "msg_abc" {
		t.Errorf("id = %q, want %q", result.ID, "msg_abc")
	}
	if result.Object != "chat.completion" {
		t.Errorf("object = %q, want %q", result.Object, "chat.completion")
	}
	if result.Model != "claude-3-sonnet-20240229" {
		t.Errorf("model = %q, want %q", result.Model, "claude-3-sonnet-20240229")
	}
	if len(result.Choices) != 1 {
		t.Fatalf("choices length = %d, want 1", len(result.Choices))
	}
	choice := result.Choices[0]
	if choice.Index != 0 {
		t.Errorf("choice index = %d, want 0", choice.Index)
	}
	if choice.FinishReason != "stop" {
		t.Errorf("finish_reason = %q, want %q", choice.FinishReason, "stop")
	}
	if choice.Message.Role != "assistant" {
		t.Errorf("message role = %q, want %q", choice.Message.Role, "assistant")
	}

	var content string
	if err := json.Unmarshal(choice.Message.Content, &content); err != nil {
		t.Fatalf("failed to unmarshal content: %v", err)
	}
	if content != "Hello! How can I help?" {
		t.Errorf("content = %q, want %q", content, "Hello! How can I help?")
	}
}

func TestTranslateResponse_ToolUseResponse(t *testing.T) {
	resp := &anthropicResponse{
		ID:    "msg_tool",
		Type:  "message",
		Model: "claude-3-sonnet-20240229",
		Role:  "assistant",
		Content: []anthropicContentBlock{
			{
				Type:  "tool_use",
				ID:    "toolu_xyz",
				Name:  "get_weather",
				Input: json.RawMessage(`{"location":"London"}`),
			},
		},
		StopReason: "tool_use",
		Usage:      anthropicUsage{InputTokens: 20, OutputTokens: 30},
	}

	result := translateResponse(resp)

	choice := result.Choices[0]
	if choice.FinishReason != "tool_calls" {
		t.Errorf("finish_reason = %q, want %q", choice.FinishReason, "tool_calls")
	}
	if len(choice.Message.ToolCalls) != 1 {
		t.Fatalf("tool_calls length = %d, want 1", len(choice.Message.ToolCalls))
	}
	tc := choice.Message.ToolCalls[0]
	if tc.ID != "toolu_xyz" {
		t.Errorf("tool call ID = %q, want %q", tc.ID, "toolu_xyz")
	}
	if tc.Type != "function" {
		t.Errorf("tool call type = %q, want %q", tc.Type, "function")
	}
	if tc.Function.Name != "get_weather" {
		t.Errorf("tool call name = %q, want %q", tc.Function.Name, "get_weather")
	}
	if tc.Function.Arguments != `{"location":"London"}` {
		t.Errorf("tool call arguments = %q, want %q", tc.Function.Arguments, `{"location":"London"}`)
	}
}

func TestTranslateResponse_FinishReasonMapping(t *testing.T) {
	tests := []struct {
		name       string
		stopReason string
		wantFinish string
	}{
		{"end_turn", "end_turn", "stop"},
		{"max_tokens", "max_tokens", "length"},
		{"stop_sequence", "stop_sequence", "stop"},
		{"tool_use", "tool_use", "tool_calls"},
		{"unknown_reason", "something_else", "stop"},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			resp := &anthropicResponse{
				ID:         "msg_fr",
				Model:      "claude-3",
				Role:       "assistant",
				Content:    []anthropicContentBlock{{Type: "text", Text: "ok"}},
				StopReason: tt.stopReason,
				Usage:      anthropicUsage{InputTokens: 1, OutputTokens: 1},
			}
			result := translateResponse(resp)
			if result.Choices[0].FinishReason != tt.wantFinish {
				t.Errorf("finish_reason = %q, want %q", result.Choices[0].FinishReason, tt.wantFinish)
			}
		})
	}
}

func TestTranslateResponse_UsageMapping(t *testing.T) {
	resp := &anthropicResponse{
		ID:         "msg_usage",
		Model:      "claude-3",
		Role:       "assistant",
		Content:    []anthropicContentBlock{{Type: "text", Text: "ok"}},
		StopReason: "end_turn",
		Usage:      anthropicUsage{InputTokens: 100, OutputTokens: 50},
	}

	result := translateResponse(resp)

	if result.Usage == nil {
		t.Fatal("usage is nil")
	}
	if result.Usage.PromptTokens != 100 {
		t.Errorf("prompt_tokens = %d, want 100", result.Usage.PromptTokens)
	}
	if result.Usage.CompletionTokens != 50 {
		t.Errorf("completion_tokens = %d, want 50", result.Usage.CompletionTokens)
	}
	if result.Usage.TotalTokens != 150 {
		t.Errorf("total_tokens = %d, want 150", result.Usage.TotalTokens)
	}
}

func TestTranslateResponse_MultipleTextBlocks(t *testing.T) {
	resp := &anthropicResponse{
		ID:    "msg_multi",
		Model: "claude-3",
		Role:  "assistant",
		Content: []anthropicContentBlock{
			{Type: "text", Text: "Hello "},
			{Type: "text", Text: "world!"},
		},
		StopReason: "end_turn",
		Usage:      anthropicUsage{InputTokens: 5, OutputTokens: 5},
	}

	result := translateResponse(resp)

	var content string
	if err := json.Unmarshal(result.Choices[0].Message.Content, &content); err != nil {
		t.Fatalf("failed to unmarshal content: %v", err)
	}
	// According to the code, multiple text parts are concatenated without separator.
	if content != "Hello world!" {
		t.Errorf("content = %q, want %q", content, "Hello world!")
	}
}

// ---------------------------------------------------------------------------
// parseSSELine tests (from stream.go)
// ---------------------------------------------------------------------------

func TestStreamParse_MessageStart(t *testing.T) {
	state := &streamState{}
	data := `{"type":"message_start","message":{"id":"msg_stream1","model":"claude-3-sonnet-20240229","usage":{"input_tokens":25}}}`

	chunk, done, err := state.parseSSELine("message_start", data)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if done {
		t.Error("done should be false for message_start")
	}
	if chunk == nil {
		t.Fatal("chunk should not be nil for message_start")
	}
	if chunk.ID != "msg_stream1" {
		t.Errorf("chunk ID = %q, want %q", chunk.ID, "msg_stream1")
	}
	if chunk.Model != "claude-3-sonnet-20240229" {
		t.Errorf("chunk model = %q, want %q", chunk.Model, "claude-3-sonnet-20240229")
	}
	if chunk.Object != "chat.completion.chunk" {
		t.Errorf("chunk object = %q, want %q", chunk.Object, "chat.completion.chunk")
	}
	if len(chunk.Choices) != 1 || chunk.Choices[0].Delta.Role != "assistant" {
		t.Errorf("expected delta with role=assistant, got %+v", chunk.Choices)
	}
	// State should be updated.
	if state.messageID != "msg_stream1" {
		t.Errorf("state messageID = %q, want %q", state.messageID, "msg_stream1")
	}
	if state.usage.InputTokens != 25 {
		t.Errorf("state inputTokens = %d, want 25", state.usage.InputTokens)
	}
}

func TestStreamParse_ContentBlockDelta_TextDelta(t *testing.T) {
	state := &streamState{messageID: "msg_1", model: "claude-3"}
	data := `{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Hello"}}`

	chunk, done, err := state.parseSSELine("content_block_delta", data)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if done {
		t.Error("done should be false")
	}
	if chunk == nil {
		t.Fatal("chunk should not be nil")
	}
	if chunk.Choices[0].Delta.Content == nil {
		t.Fatal("delta content should not be nil")
	}
	if *chunk.Choices[0].Delta.Content != "Hello" {
		t.Errorf("delta content = %q, want %q", *chunk.Choices[0].Delta.Content, "Hello")
	}
	if chunk.ID != "msg_1" {
		t.Errorf("chunk ID = %q, want %q (from state)", chunk.ID, "msg_1")
	}
}

func TestStreamParse_ContentBlockDelta_InputJSONDelta(t *testing.T) {
	// A real stream always opens the tool_use block first; blockIsToolUse is
	// what that content_block_start sets.
	state := &streamState{messageID: "msg_2", model: "claude-3", blockIsToolUse: true, toolCallIndex: 1}
	data := `{"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{\"loc"}}`

	chunk, done, err := state.parseSSELine("content_block_delta", data)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if done {
		t.Error("done should be false")
	}
	if chunk == nil {
		t.Fatal("chunk should not be nil")
	}
	if len(chunk.Choices[0].Delta.ToolCalls) != 1 {
		t.Fatalf("tool_calls length = %d, want 1", len(chunk.Choices[0].Delta.ToolCalls))
	}
	tc := chunk.Choices[0].Delta.ToolCalls[0]
	if tc.Index != 0 {
		t.Errorf("tool call index = %d, want 0", tc.Index)
	}
	if tc.Function == nil || tc.Function.Arguments != `{"loc` {
		t.Errorf("tool call args = %v, want %q", tc.Function, `{"loc`)
	}
}

func TestStreamParse_MessageDelta_StopReason(t *testing.T) {
	state := &streamState{messageID: "msg_3", model: "claude-3", usage: anthropicUsage{InputTokens: 10}}
	data := `{"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":20}}`

	chunk, done, err := state.parseSSELine("message_delta", data)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if done {
		t.Error("done should be false for message_delta")
	}
	if chunk == nil {
		t.Fatal("chunk should not be nil")
	}
	if chunk.Choices[0].FinishReason == nil {
		t.Fatal("finish_reason should not be nil")
	}
	if *chunk.Choices[0].FinishReason != "stop" {
		t.Errorf("finish_reason = %q, want %q", *chunk.Choices[0].FinishReason, "stop")
	}
	// Check usage.
	if chunk.Usage == nil {
		t.Fatal("usage should not be nil")
	}
	if chunk.Usage.PromptTokens != 10 {
		t.Errorf("prompt_tokens = %d, want 10", chunk.Usage.PromptTokens)
	}
	if chunk.Usage.CompletionTokens != 20 {
		t.Errorf("completion_tokens = %d, want 20", chunk.Usage.CompletionTokens)
	}
	if chunk.Usage.TotalTokens != 30 {
		t.Errorf("total_tokens = %d, want 30", chunk.Usage.TotalTokens)
	}
}

func TestStreamParse_MessageDelta_ToolUseStopReason(t *testing.T) {
	state := &streamState{messageID: "msg_4", model: "claude-3", usage: anthropicUsage{InputTokens: 5}}
	data := `{"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"output_tokens":15}}`

	chunk, done, err := state.parseSSELine("message_delta", data)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if done {
		t.Error("done should be false")
	}
	if chunk == nil {
		t.Fatal("chunk should not be nil")
	}
	if *chunk.Choices[0].FinishReason != "tool_calls" {
		t.Errorf("finish_reason = %q, want %q", *chunk.Choices[0].FinishReason, "tool_calls")
	}
}

func TestStreamParse_MessageStop(t *testing.T) {
	state := &streamState{messageID: "msg_5"}
	data := `{"type":"message_stop"}`

	chunk, done, err := state.parseSSELine("message_stop", data)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if !done {
		t.Error("done should be true for message_stop")
	}
	if chunk != nil {
		t.Error("chunk should be nil for message_stop")
	}
}

func TestStreamParse_Ping(t *testing.T) {
	state := &streamState{}
	data := `{"type":"ping"}`

	chunk, done, err := state.parseSSELine("ping", data)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if done {
		t.Error("done should be false for ping")
	}
	if chunk != nil {
		t.Error("chunk should be nil for ping (no data to emit)")
	}
}

func TestStreamParse_ContentBlockStop(t *testing.T) {
	state := &streamState{}
	data := `{"type":"content_block_stop","index":0}`

	chunk, done, err := state.parseSSELine("content_block_stop", data)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if done {
		t.Error("done should be false")
	}
	if chunk != nil {
		t.Error("chunk should be nil for content_block_stop")
	}
}

func TestStreamParse_EmptyData(t *testing.T) {
	state := &streamState{}

	chunk, done, err := state.parseSSELine("", "")
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if done {
		t.Error("done should be false for empty data")
	}
	if chunk != nil {
		t.Error("chunk should be nil for empty data")
	}
}

func TestStreamParse_InvalidJSON(t *testing.T) {
	state := &streamState{}
	data := `{not valid json`

	chunk, done, err := state.parseSSELine("content_block_delta", data)
	var syntaxErr *json.SyntaxError
	if !errors.As(err, &syntaxErr) {
		t.Fatalf("err = %T (%v), want *json.SyntaxError", err, err)
	}
	if done {
		t.Error("done should be false")
	}
	if chunk != nil {
		t.Error("chunk should be nil for invalid JSON")
	}
}

// ---------------------------------------------------------------------------
// parseSSELines tests
// ---------------------------------------------------------------------------

func TestParseSSELines_FullSequence(t *testing.T) {
	lines := []string{
		"event: message_start",
		`data: {"type":"message_start","message":{"id":"msg_seq","model":"claude-3","usage":{"input_tokens":10}}}`,
		"",
		"event: content_block_start",
		`data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}`,
		"",
		"event: ping",
		`data: {"type":"ping"}`,
		"",
		"event: content_block_delta",
		`data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Hi"}}`,
		"",
		"event: content_block_delta",
		`data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":" there"}}`,
		"",
		"event: content_block_stop",
		`data: {"type":"content_block_stop","index":0}`,
		"",
		"event: message_delta",
		`data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":5}}`,
		"",
		"event: message_stop",
		`data: {"type":"message_stop"}`,
		"",
	}

	state := &streamState{}
	chunks, done, err := parseSSELines(lines, state)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if !done {
		t.Error("expected done=true after message_stop")
	}

	// Expected chunks: message_start, text_delta "Hi", text_delta " there", message_delta
	// (content_block_start, ping, content_block_stop produce no chunks)
	if len(chunks) != 4 {
		t.Fatalf("chunks count = %d, want 4, got chunks: %+v", len(chunks), chunks)
	}

	// First chunk: message_start with role.
	if chunks[0].Choices[0].Delta.Role != "assistant" {
		t.Errorf("chunk[0] role = %q, want %q", chunks[0].Choices[0].Delta.Role, "assistant")
	}

	// Second chunk: text "Hi".
	if chunks[1].Choices[0].Delta.Content == nil || *chunks[1].Choices[0].Delta.Content != "Hi" {
		t.Errorf("chunk[1] content = %v, want %q", chunks[1].Choices[0].Delta.Content, "Hi")
	}

	// Third chunk: text " there".
	if chunks[2].Choices[0].Delta.Content == nil || *chunks[2].Choices[0].Delta.Content != " there" {
		t.Errorf("chunk[2] content = %v, want %q", chunks[2].Choices[0].Delta.Content, " there")
	}

	// Fourth chunk: message_delta with finish_reason.
	if chunks[3].Choices[0].FinishReason == nil || *chunks[3].Choices[0].FinishReason != "stop" {
		t.Errorf("chunk[3] finish_reason = %v, want %q", chunks[3].Choices[0].FinishReason, "stop")
	}
}

// ---------------------------------------------------------------------------
// parseAnthropicError tests
// ---------------------------------------------------------------------------

func TestParseAnthropicError_ValidJSON(t *testing.T) {
	tests := []struct {
		name       string
		status     int
		errorType  string
		message    string
		wantStatus int
		wantType   string
	}{
		{"invalid_request", 400, "invalid_request_error", "Bad request.", 400, models.ErrTypeInvalidRequest},
		{"authentication", 401, "authentication_error", "Invalid API key.", 401, models.ErrTypeAuthentication},
		{"permission", 403, "permission_error", "Not allowed.", 403, models.ErrTypePermission},
		{"not_found", 404, "not_found_error", "Model not found.", 404, models.ErrTypeNotFound},
		{"rate_limit", 429, "rate_limit_error", "Rate limited.", 429, models.ErrTypeRateLimit},
		{"overloaded", 529, "overloaded_error", "Overloaded.", 502, models.ErrTypeUpstream},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			body, _ := json.Marshal(anthropicErrorResponse{
				Type: "error",
				Error: anthropicErrorDetail{
					Type:    tt.errorType,
					Message: tt.message,
				},
			})
			apiErr := parseAnthropicError(tt.status, body)
			if apiErr.Status != tt.wantStatus {
				t.Errorf("status = %d, want %d", apiErr.Status, tt.wantStatus)
			}
			if apiErr.Type != tt.wantType {
				t.Errorf("type = %q, want %q", apiErr.Type, tt.wantType)
			}
			if apiErr.Message != tt.message {
				t.Errorf("message = %q, want %q", apiErr.Message, tt.message)
			}
			wantCode := "provider_" + tt.errorType
			if apiErr.Code != wantCode {
				t.Errorf("code = %q, want %q", apiErr.Code, wantCode)
			}
		})
	}
}

func TestParseAnthropicError_InvalidJSON(t *testing.T) {
	apiErr := parseAnthropicError(500, []byte("not json"))
	if apiErr.Status != 502 {
		t.Errorf("status = %d, want 502", apiErr.Status)
	}
	if !strings.Contains(apiErr.Message, "not json") {
		t.Errorf("message = %q, want it to contain the raw body", apiErr.Message)
	}
}

func TestParseAnthropicError_TruncatesLongBody(t *testing.T) {
	longBody := strings.Repeat("x", 600)
	apiErr := parseAnthropicError(500, []byte(longBody))
	if !strings.HasSuffix(apiErr.Message, "...") {
		t.Error("expected message to be truncated with '...'")
	}
}

// ---------------------------------------------------------------------------
// translateVisionContent tests
// ---------------------------------------------------------------------------

func TestTranslateVisionContent_WithImages(t *testing.T) {
	content := json.RawMessage(`[
		{"type":"text","text":"What is in this image?"},
		{"type":"image_url","image_url":{"url":"data:image/png;base64,iVBORw0KGgo="}}
	]`)

	blocks := translateVisionContent(content)
	if blocks == nil {
		t.Fatal("expected non-nil blocks for content with images")
	}
	if len(blocks) != 2 {
		t.Fatalf("blocks length = %d, want 2", len(blocks))
	}

	// First block: text.
	if blocks[0].Type != "text" {
		t.Errorf("blocks[0].Type = %q, want %q", blocks[0].Type, "text")
	}
	if blocks[0].Text != "What is in this image?" {
		t.Errorf("blocks[0].Text = %q, want %q", blocks[0].Text, "What is in this image?")
	}

	// Second block: image with base64 source.
	if blocks[1].Type != "image" {
		t.Errorf("blocks[1].Type = %q, want %q", blocks[1].Type, "image")
	}
	if blocks[1].Source == nil {
		t.Fatal("blocks[1].Source should not be nil")
	}
	if blocks[1].Source.Type != "base64" {
		t.Errorf("Source.Type = %q, want %q", blocks[1].Source.Type, "base64")
	}
	if blocks[1].Source.MediaType != "image/png" {
		t.Errorf("Source.MediaType = %q, want %q", blocks[1].Source.MediaType, "image/png")
	}
	if blocks[1].Source.Data != "iVBORw0KGgo=" {
		t.Errorf("Source.Data = %q, want %q", blocks[1].Source.Data, "iVBORw0KGgo=")
	}
}

func TestTranslateVisionContent_NoImages(t *testing.T) {
	// Content array with only text parts should return nil (falls through to text extraction).
	content := json.RawMessage(`[{"type":"text","text":"Just text, no images"}]`)

	blocks := translateVisionContent(content)
	if blocks != nil {
		t.Errorf("expected nil for text-only content array, got %d blocks", len(blocks))
	}
}

func TestTranslateVisionContent_DataURI(t *testing.T) {
	content := json.RawMessage(`[
		{"type":"image_url","image_url":{"url":"data:image/jpeg;base64,/9j/4AAQSkZJRg=="}}
	]`)

	blocks := translateVisionContent(content)
	if blocks == nil {
		t.Fatal("expected non-nil blocks")
	}
	if len(blocks) != 1 {
		t.Fatalf("blocks length = %d, want 1", len(blocks))
	}
	if blocks[0].Type != "image" {
		t.Errorf("Type = %q, want %q", blocks[0].Type, "image")
	}
	if blocks[0].Source == nil {
		t.Fatal("Source should not be nil")
	}
	if blocks[0].Source.Type != "base64" {
		t.Errorf("Source.Type = %q, want %q", blocks[0].Source.Type, "base64")
	}
	if blocks[0].Source.MediaType != "image/jpeg" {
		t.Errorf("Source.MediaType = %q, want %q", blocks[0].Source.MediaType, "image/jpeg")
	}
	if blocks[0].Source.Data != "/9j/4AAQSkZJRg==" {
		t.Errorf("Source.Data = %q, want %q", blocks[0].Source.Data, "/9j/4AAQSkZJRg==")
	}
}

func TestTranslateVisionContent_HTTPURL(t *testing.T) {
	content := json.RawMessage(`[
		{"type":"image_url","image_url":{"url":"https://example.com/image.png"}}
	]`)

	blocks := translateVisionContent(content)
	if blocks == nil {
		t.Fatal("expected non-nil blocks")
	}
	if len(blocks) != 1 {
		t.Fatalf("blocks length = %d, want 1", len(blocks))
	}
	if blocks[0].Type != "image" {
		t.Errorf("Type = %q, want %q", blocks[0].Type, "image")
	}
	if blocks[0].Source == nil {
		t.Fatal("Source should not be nil")
	}
	if blocks[0].Source.Type != "url" {
		t.Errorf("Source.Type = %q, want %q", blocks[0].Source.Type, "url")
	}
	if blocks[0].Source.URL != "https://example.com/image.png" {
		t.Errorf("Source.URL = %q, want %q", blocks[0].Source.URL, "https://example.com/image.png")
	}
}

func TestTranslateVisionContent_EmptyContent(t *testing.T) {
	blocks := translateVisionContent(nil)
	if blocks != nil {
		t.Errorf("expected nil for nil content, got %d blocks", len(blocks))
	}

	blocks = translateVisionContent(json.RawMessage(""))
	if blocks != nil {
		t.Errorf("expected nil for empty content, got %d blocks", len(blocks))
	}
}

func TestTranslateVisionContent_InvalidJSON(t *testing.T) {
	blocks := translateVisionContent(json.RawMessage(`{not valid`))
	if blocks != nil {
		t.Errorf("expected nil for invalid JSON, got %d blocks", len(blocks))
	}
}

func TestTranslateVisionContent_NilImageURL(t *testing.T) {
	// image_url part with null image_url field should be skipped.
	content := json.RawMessage(`[
		{"type":"text","text":"Hello"},
		{"type":"image_url","image_url":null}
	]`)

	// No valid image_url parts, so should return nil (hasImage is false).
	blocks := translateVisionContent(content)
	if blocks != nil {
		t.Errorf("expected nil for content with null image_url, got %d blocks", len(blocks))
	}
}

// ---------------------------------------------------------------------------
// convertImageToAnthropic tests
// ---------------------------------------------------------------------------

func TestConvertImageToAnthropic_DataURI(t *testing.T) {
	block := convertImageToAnthropic("data:image/png;base64,iVBORw0KGgo=")
	if block == nil {
		t.Fatal("expected non-nil block")
	}
	if block.Type != "image" {
		t.Errorf("Type = %q, want %q", block.Type, "image")
	}
	if block.Source == nil {
		t.Fatal("Source should not be nil")
	}
	if block.Source.Type != "base64" {
		t.Errorf("Source.Type = %q, want %q", block.Source.Type, "base64")
	}
	if block.Source.MediaType != "image/png" {
		t.Errorf("Source.MediaType = %q, want %q", block.Source.MediaType, "image/png")
	}
	if block.Source.Data != "iVBORw0KGgo=" {
		t.Errorf("Source.Data = %q, want %q", block.Source.Data, "iVBORw0KGgo=")
	}
}

func TestConvertImageToAnthropic_DataURI_JPEG(t *testing.T) {
	block := convertImageToAnthropic("data:image/jpeg;base64,/9j/4AAQSkZJRg==")
	if block == nil {
		t.Fatal("expected non-nil block")
	}
	if block.Source.MediaType != "image/jpeg" {
		t.Errorf("Source.MediaType = %q, want %q", block.Source.MediaType, "image/jpeg")
	}
	if block.Source.Data != "/9j/4AAQSkZJRg==" {
		t.Errorf("Source.Data = %q, want %q", block.Source.Data, "/9j/4AAQSkZJRg==")
	}
}

func TestConvertImageToAnthropic_HTTPURL(t *testing.T) {
	block := convertImageToAnthropic("https://example.com/photo.jpg")
	if block == nil {
		t.Fatal("expected non-nil block")
	}
	if block.Type != "image" {
		t.Errorf("Type = %q, want %q", block.Type, "image")
	}
	if block.Source == nil {
		t.Fatal("Source should not be nil")
	}
	if block.Source.Type != "url" {
		t.Errorf("Source.Type = %q, want %q", block.Source.Type, "url")
	}
	if block.Source.URL != "https://example.com/photo.jpg" {
		t.Errorf("Source.URL = %q, want %q", block.Source.URL, "https://example.com/photo.jpg")
	}
}

func TestConvertImageToAnthropic_InvalidDataURI(t *testing.T) {
	// No semicolon in data URI -> parseDataURI returns empty data -> nil block.
	block := convertImageToAnthropic("data:image/png")
	if block != nil {
		t.Errorf("expected nil for invalid data URI without semicolon, got %+v", block)
	}
}

// ---------------------------------------------------------------------------
// parseDataURI tests
// ---------------------------------------------------------------------------

func TestParseDataURI_PNG(t *testing.T) {
	mediaType, data := parseDataURI("data:image/png;base64,iVBORw0KGgo=")
	if mediaType != "image/png" {
		t.Errorf("mediaType = %q, want %q", mediaType, "image/png")
	}
	if data != "iVBORw0KGgo=" {
		t.Errorf("data = %q, want %q", data, "iVBORw0KGgo=")
	}
}

func TestParseDataURI_JPEG(t *testing.T) {
	mediaType, data := parseDataURI("data:image/jpeg;base64,/9j/4AAQ")
	if mediaType != "image/jpeg" {
		t.Errorf("mediaType = %q, want %q", mediaType, "image/jpeg")
	}
	if data != "/9j/4AAQ" {
		t.Errorf("data = %q, want %q", data, "/9j/4AAQ")
	}
}

func TestParseDataURI_WebP(t *testing.T) {
	mediaType, data := parseDataURI("data:image/webp;base64,UklGRl4=")
	if mediaType != "image/webp" {
		t.Errorf("mediaType = %q, want %q", mediaType, "image/webp")
	}
	if data != "UklGRl4=" {
		t.Errorf("data = %q, want %q", data, "UklGRl4=")
	}
}

func TestParseDataURI_NoSemicolon(t *testing.T) {
	mediaType, data := parseDataURI("data:image/png")
	if mediaType != "" {
		t.Errorf("mediaType = %q, want empty", mediaType)
	}
	if data != "" {
		t.Errorf("data = %q, want empty", data)
	}
}

func TestParseDataURI_NoBase64Prefix(t *testing.T) {
	mediaType, data := parseDataURI("data:image/png;charset=utf-8,notbase64")
	if mediaType != "image/png" {
		t.Errorf("mediaType = %q, want %q", mediaType, "image/png")
	}
	// No "base64," prefix, so data should be empty.
	if data != "" {
		t.Errorf("data = %q, want empty (no base64 prefix)", data)
	}
}

func TestParseDataURI_EmptyData(t *testing.T) {
	mediaType, data := parseDataURI("data:image/gif;base64,")
	if mediaType != "image/gif" {
		t.Errorf("mediaType = %q, want %q", mediaType, "image/gif")
	}
	if data != "" {
		t.Errorf("data = %q, want empty", data)
	}
}

// ---------------------------------------------------------------------------
// translateMessage with vision content tests
// ---------------------------------------------------------------------------

func TestTranslateMessage_VisionContent_ImageOnly(t *testing.T) {
	// When content has only image_url parts (no text), extractTextContent returns ""
	// and the vision path is taken via translateVisionContent.
	msg := models.Message{
		Role: "user",
		Content: json.RawMessage(`[
			{"type":"image_url","image_url":{"url":"data:image/png;base64,iVBORw0KGgo="}}
		]`),
	}

	am, err := translateMessage(msg)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if am.Role != "user" {
		t.Errorf("role = %q, want %q", am.Role, "user")
	}

	var blocks []anthropicContentBlock
	if err := json.Unmarshal(am.Content, &blocks); err != nil {
		t.Fatalf("failed to unmarshal content: %v", err)
	}
	if len(blocks) != 1 {
		t.Fatalf("blocks length = %d, want 1", len(blocks))
	}
	if blocks[0].Type != "image" {
		t.Errorf("blocks[0].Type = %q, want %q", blocks[0].Type, "image")
	}
	if blocks[0].Source == nil {
		t.Fatal("blocks[0].Source should not be nil")
	}
	if blocks[0].Source.Type != "base64" {
		t.Errorf("Source.Type = %q, want %q", blocks[0].Source.Type, "base64")
	}
	if blocks[0].Source.MediaType != "image/png" {
		t.Errorf("Source.MediaType = %q, want %q", blocks[0].Source.MediaType, "image/png")
	}
	if blocks[0].Source.Data != "iVBORw0KGgo=" {
		t.Errorf("Source.Data = %q, want %q", blocks[0].Source.Data, "iVBORw0KGgo=")
	}
}

func TestTranslateMessage_VisionContent_WithText(t *testing.T) {
	// When content has both text and image_url parts, the vision path handles both.
	msg := models.Message{
		Role: "user",
		Content: json.RawMessage(`[
			{"type":"text","text":"Describe this image"},
			{"type":"image_url","image_url":{"url":"data:image/png;base64,iVBORw0KGgo="}}
		]`),
	}

	am, err := translateMessage(msg)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if am.Role != "user" {
		t.Errorf("role = %q, want %q", am.Role, "user")
	}

	var blocks []anthropicContentBlock
	if err := json.Unmarshal(am.Content, &blocks); err != nil {
		t.Fatalf("failed to unmarshal content: %v", err)
	}
	// Vision path preserves both text and image parts.
	if len(blocks) != 2 {
		t.Fatalf("blocks length = %d, want 2 (text + image)", len(blocks))
	}
	if blocks[0].Type != "text" {
		t.Errorf("blocks[0].Type = %q, want %q", blocks[0].Type, "text")
	}
	if blocks[0].Text != "Describe this image" {
		t.Errorf("blocks[0].Text = %q, want %q", blocks[0].Text, "Describe this image")
	}
	if blocks[1].Type != "image" {
		t.Errorf("blocks[1].Type = %q, want %q", blocks[1].Type, "image")
	}
	if blocks[1].Source == nil {
		t.Fatal("blocks[1].Source is nil, want non-nil")
	}
	if blocks[1].Source.Type != "base64" {
		t.Errorf("blocks[1].Source.Type = %q, want %q", blocks[1].Source.Type, "base64")
	}
}

func TestTranslateMessage_VisionContent_HTTPUrl_ImageOnly(t *testing.T) {
	// Image-only content with HTTP URL (no text parts).
	msg := models.Message{
		Role: "user",
		Content: json.RawMessage(`[
			{"type":"image_url","image_url":{"url":"https://example.com/img.jpg"}}
		]`),
	}

	am, err := translateMessage(msg)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	var blocks []anthropicContentBlock
	if err := json.Unmarshal(am.Content, &blocks); err != nil {
		t.Fatalf("failed to unmarshal content: %v", err)
	}
	if len(blocks) != 1 {
		t.Fatalf("blocks length = %d, want 1", len(blocks))
	}
	if blocks[0].Source.Type != "url" {
		t.Errorf("Source.Type = %q, want %q", blocks[0].Source.Type, "url")
	}
	if blocks[0].Source.URL != "https://example.com/img.jpg" {
		t.Errorf("Source.URL = %q, want %q", blocks[0].Source.URL, "https://example.com/img.jpg")
	}
}

func TestTranslateMessage_VisionContent_TextOnlyFallback(t *testing.T) {
	// When content is a text-only array (no image_url parts), translateMessage
	// should fall through to extractTextContent, not translateVisionContent.
	msg := models.Message{
		Role:    "user",
		Content: json.RawMessage(`[{"type":"text","text":"Just text"}]`),
	}

	am, err := translateMessage(msg)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	// extractTextContent extracts "Just text" -> wrapped in text block.
	var blocks []anthropicContentBlock
	if err := json.Unmarshal(am.Content, &blocks); err != nil {
		t.Fatalf("failed to unmarshal content: %v", err)
	}
	if len(blocks) != 1 {
		t.Fatalf("blocks length = %d, want 1", len(blocks))
	}
	if blocks[0].Type != "text" {
		t.Errorf("blocks[0].Type = %q, want %q", blocks[0].Type, "text")
	}
	if blocks[0].Text != "Just text" {
		t.Errorf("blocks[0].Text = %q, want %q", blocks[0].Text, "Just text")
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
		{"claude-3-sonnet-20240229", "claude-3-sonnet-20240229"},
		{"anthropic/claude-3-sonnet-20240229", "claude-3-sonnet-20240229"},
		{"provider/model/variant", "model/variant"},
		{"", ""},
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
		name    string
		content json.RawMessage
		want    string
	}{
		{"empty", nil, ""},
		{"string", json.RawMessage(`"Hello"`), "Hello"},
		{"array_with_text", json.RawMessage(`[{"type":"text","text":"Hi there"}]`), "Hi there"},
		{"array_without_text_type", json.RawMessage(`[{"type":"image","url":"x"}]`), ""},
		{"invalid_json", json.RawMessage(`{invalid`), ""},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got := extractTextContent(tt.content)
			if got != tt.want {
				t.Errorf("extractTextContent() = %q, want %q", got, tt.want)
			}
		})
	}
}

// ---------------------------------------------------------------------------
// mapStopReason tests
// ---------------------------------------------------------------------------

func TestMapStopReason(t *testing.T) {
	tests := []struct {
		input string
		want  string
	}{
		{"end_turn", "stop"},
		{"max_tokens", "length"},
		{"stop_sequence", "stop"},
		{"tool_use", "tool_calls"},
		{"", "stop"},
		{"something_unknown", "stop"},
	}

	for _, tt := range tests {
		t.Run(tt.input, func(t *testing.T) {
			got := mapStopReason(tt.input)
			if got != tt.want {
				t.Errorf("mapStopReason(%q) = %q, want %q", tt.input, got, tt.want)
			}
		})
	}
}

// Web search answers are useless without their sources, and Anthropic requires
// citations be shown when its output is displayed to end users. They arrive on
// the text block; OpenAI carries them as url_citation annotations.
func TestTranslateResponse_CitationsBecomeURLCitationAnnotations(t *testing.T) {
	resp := &anthropicResponse{
		ID:    "msg_1",
		Model: "claude-sonnet-4-20250514",
		Content: []anthropicContentBlock{
			{Type: "text", Text: "Based on the search results, "},
			{
				Type: "text",
				Text: "Claude Shannon was born on April 30, 1916.",
				Citations: json.RawMessage(`[{"type":"web_search_result_location",
					"url":"https://en.wikipedia.org/wiki/Claude_Shannon",
					"title":"Claude Shannon - Wikipedia",
					"encrypted_index":"Eo8BCioIAhgBIiQyYjQ0OWJmZi1lNm..",
					"cited_text":"Claude Elwood Shannon (April 30, 1916 - February 24, 2001)"}]`),
			},
		},
		StopReason: "end_turn",
	}

	out := translateResponse(resp)
	msg := out.Choices[0].Message

	if len(msg.Annotations) == 0 {
		t.Fatal("no annotations: the citations were dropped")
	}
	var got []urlCitation
	if err := json.Unmarshal(msg.Annotations, &got); err != nil {
		t.Fatalf("decoding annotations: %v", err)
	}
	if len(got) != 1 {
		t.Fatalf("annotations = %d, want 1", len(got))
	}
	c := got[0]
	if c.Type != "url_citation" {
		t.Errorf("type = %q, want %q", c.Type, "url_citation")
	}
	if c.URLCitation.URL != "https://en.wikipedia.org/wiki/Claude_Shannon" {
		t.Errorf("url = %q", c.URLCitation.URL)
	}
	if c.URLCitation.Title != "Claude Shannon - Wikipedia" {
		t.Errorf("title = %q", c.URLCitation.Title)
	}

	// The span must index into the joined text, not the single block, or a
	// caller highlighting the citation underlines the wrong words.
	const firstBlock = "Based on the search results, "
	if c.URLCitation.StartIndex != len(firstBlock) {
		t.Errorf("start_index = %d, want %d (offset of the cited block in the joined text)",
			c.URLCitation.StartIndex, len(firstBlock))
	}
	wantEnd := len(firstBlock) + len("Claude Shannon was born on April 30, 1916.")
	if c.URLCitation.EndIndex != wantEnd {
		t.Errorf("end_index = %d, want %d", c.URLCitation.EndIndex, wantEnd)
	}

	var text string
	if err := json.Unmarshal(msg.Content, &text); err != nil {
		t.Fatalf("decoding content: %v", err)
	}
	if text[c.URLCitation.StartIndex:c.URLCitation.EndIndex] != "Claude Shannon was born on April 30, 1916." {
		t.Errorf("the span does not select the cited sentence: %q",
			text[c.URLCitation.StartIndex:c.URLCitation.EndIndex])
	}
}

// A server_tool_use block is a call Anthropic already ran. Turning it into an
// OpenAI tool_call would tell the client to execute a tool it does not have,
// and the client would hang waiting to answer a call nobody is expecting.
func TestTranslateResponse_ServerToolUseIsNotAClientToolCall(t *testing.T) {
	resp := &anthropicResponse{
		ID:    "msg_2",
		Model: "claude-sonnet-4-20250514",
		Content: []anthropicContentBlock{
			{Type: "server_tool_use", ID: "srvtoolu_01", Name: "web_search",
				Input: json.RawMessage(`{"query":"claude shannon birth date"}`)},
			{Type: "web_search_tool_result", ToolUseID: "srvtoolu_01",
				Content: json.RawMessage(`[{"type":"web_search_result","url":"https://example.com","title":"T"}]`)},
			{Type: "text", Text: "He was born in 1916."},
		},
		StopReason: "end_turn",
	}

	out := translateResponse(resp)
	if tc := out.Choices[0].Message.ToolCalls; len(tc) != 0 {
		t.Fatalf("server-executed tool surfaced as %d client tool_calls: %+v", len(tc), tc)
	}
	if got := out.Choices[0].FinishReason; got != "stop" {
		t.Errorf("finish_reason = %q, want %q", got, "stop")
	}
}

func TestTranslateMessage_AssistantToolCallWithEmptyArguments(t *testing.T) {
	tests := []struct {
		name      string
		arguments string
	}{
		{
			name:      "empty arguments",
			arguments: "",
		},
		{
			name:      "null arguments",
			arguments: "null",
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			msg := models.Message{
				Role: "assistant",
				ToolCalls: []models.ToolCall{
					{
						ID:   "toolu_empty",
						Type: "function",
						Function: models.FunctionCall{
							Name:      "ping",
							Arguments: tt.arguments,
						},
					},
				},
			}

			am, err := translateMessage(msg)
			if err != nil {
				t.Fatalf("unexpected error: %v", err)
			}

			var blocks []anthropicContentBlock
			if err := json.Unmarshal(am.Content, &blocks); err != nil {
				t.Fatalf("failed to unmarshal content: %v", err)
			}

			if len(blocks) != 1 {
				t.Fatalf("blocks length = %d, want 1", len(blocks))
			}

			if blocks[0].Type != "tool_use" {
				t.Fatalf("block type = %q, want %q", blocks[0].Type, "tool_use")
			}

			if string(blocks[0].Input) != `{}` {
				t.Errorf("tool_use input = %q, want %q", string(blocks[0].Input), `{}`)
			}
		})
	}
}

// Searches are billed per call on top of tokens, so a response reporting tokens
// alone understates the cost.
func TestTranslateResponse_CarriesServerToolUsage(t *testing.T) {
	resp := &anthropicResponse{
		ID:         "msg_3",
		Model:      "claude-sonnet-4-20250514",
		Content:    []anthropicContentBlock{{Type: "text", Text: "ok"}},
		StopReason: "end_turn",
		Usage: anthropicUsage{
			InputTokens:   6039,
			OutputTokens:  931,
			ServerToolUse: &anthropicServerTool{WebSearchRequests: 3},
		},
	}

	out := translateResponse(resp)
	if out.Usage.ServerToolUse == nil {
		t.Fatal("server_tool_use missing: the billable search count was dropped")
	}
	if got := out.Usage.ServerToolUse.WebSearchRequests; got != 3 {
		t.Errorf("web_search_requests = %d, want 3", got)
	}
}

func TestTranslateResponse_NoServerToolUsageWhenAbsent(t *testing.T) {
	resp := &anthropicResponse{
		ID:         "msg_4",
		Model:      "claude-sonnet-4-20250514",
		Content:    []anthropicContentBlock{{Type: "text", Text: "ok"}},
		StopReason: "end_turn",
		Usage:      anthropicUsage{InputTokens: 10, OutputTokens: 5},
	}
	if out := translateResponse(resp); out.Usage.ServerToolUse != nil {
		t.Errorf("server_tool_use = %+v, want nil for a request that ran no server tools", out.Usage.ServerToolUse)
	}
}

// input_tokens leaves out prompt-cache writes and reads; prompt_tokens must not.
func TestTranslateResponse_CountsPromptCache(t *testing.T) {
	var resp anthropicResponse
	body := `{"id":"msg_c","model":"claude-sonnet-4-20250514","content":[{"type":"text","text":"hi"}],"stop_reason":"end_turn",` +
		`"usage":{"input_tokens":10,"cache_creation_input_tokens":100,"cache_read_input_tokens":900,"output_tokens":5}}`
	if err := json.Unmarshal([]byte(body), &resp); err != nil {
		t.Fatal(err)
	}

	out := translateResponse(&resp)
	if out.Usage.PromptTokens != 1010 || out.Usage.TotalTokens != 1015 {
		t.Errorf("prompt_tokens=%d total_tokens=%d, want 1010/1015", out.Usage.PromptTokens, out.Usage.TotalTokens)
	}
	if out.Usage.PromptTokensDetails == nil || string(*out.Usage.PromptTokensDetails) != `{"cached_tokens":900}` {
		t.Errorf("prompt_tokens_details = %v, want the 900 cache reads", out.Usage.PromptTokensDetails)
	}

	db := modeldb.New(modeldb.BundledModels, nil)
	plugin := cost.New(true, func() *modeldb.ModelDB { return db }, nil, nil)
	for _, tc := range []struct{ lifetime, want string }{
		{"5m", "0.000750"}, {"1h", "0.000975"},
	} {
		wire := strings.Replace(body, `"output_tokens":5`, `"output_tokens":5,"cache_creation":{"ephemeral_`+tc.lifetime+`_input_tokens":100}`, 1)
		var response anthropicResponse
		if err := json.Unmarshal([]byte(wire), &response); err != nil {
			t.Fatal(err)
		}
		rc := &models.RequestContext{Model: resp.Model, Response: translateResponse(&response), Metadata: map[string]string{}}
		plugin.ProcessResponse(t.Context(), rc)
		if got := rc.Metadata["cost"]; got != tc.want {
			t.Errorf("%s writes: cost=%s, want %s", tc.lifetime, got, tc.want)
		}
	}

	plain := translateResponse(&anthropicResponse{Usage: anthropicUsage{InputTokens: 10, OutputTokens: 5}})
	if plain.Usage.PromptTokens != 10 || plain.Usage.PromptTokensDetails != nil {
		t.Errorf("uncached: prompt_tokens=%d details=%v, want 10 and none", plain.Usage.PromptTokens, plain.Usage.PromptTokensDetails)
	}
}

// pause_turn means Anthropic stopped a long search mid-turn and expects the
// message handed back. Reporting "stop" tells the caller the answer is complete
// when it is not.
func TestMapStopReason_PauseTurnIsNotStop(t *testing.T) {
	if got := mapStopReason("pause_turn"); got == "stop" {
		t.Error(`pause_turn maps to "stop" — an unfinished turn reads as a finished one`)
	}
	for reason, want := range map[string]string{
		"end_turn":      "stop",
		"max_tokens":    "length",
		"stop_sequence": "stop",
		"tool_use":      "tool_calls",
	} {
		if got := mapStopReason(reason); got != want {
			t.Errorf("mapStopReason(%q) = %q, want %q", reason, got, want)
		}
	}
}

func TestTranslateResponse_NoAnnotationsWhenNoCitations(t *testing.T) {
	resp := &anthropicResponse{
		ID:         "msg_5",
		Model:      "claude-sonnet-4-20250514",
		Content:    []anthropicContentBlock{{Type: "text", Text: "plain answer"}},
		StopReason: "end_turn",
	}
	if out := translateResponse(resp); len(out.Choices[0].Message.Annotations) != 0 {
		t.Errorf("annotations = %s, want none", out.Choices[0].Message.Annotations)
	}
}

// Anthropic streams a server tool's own input as input_json_delta, exactly like
// a client tool's arguments. It has already run the call, so forwarding those
// bytes as tool-call arguments invents a call the caller never saw start.
func TestStreamParse_ServerToolUseInputIsNotForwardedAsToolCallArgs(t *testing.T) {
	state := &streamState{messageID: "msg_ws", model: "claude-sonnet-4-20250514"}

	start := `{"type":"content_block_start","index":1,"content_block":` +
		`{"type":"server_tool_use","id":"srvtoolu_xyz789","name":"web_search"}}`
	chunk, _, err := state.parseSSELine("content_block_start", start)
	if err != nil {
		t.Fatalf("unexpected error on content_block_start: %v", err)
	}
	if chunk != nil {
		t.Fatalf("server_tool_use opened a client tool call: %+v", chunk.Choices[0].Delta.ToolCalls)
	}

	delta := `{"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta",` +
		`"partial_json":"{\"query\":\"latest quantum computing breakthroughs\"}"}}`
	chunk, _, err = state.parseSSELine("content_block_delta", delta)
	if err != nil {
		t.Fatalf("unexpected error on content_block_delta: %v", err)
	}
	if chunk != nil {
		t.Fatalf("the search query was forwarded as tool-call arguments: %+v", chunk.Choices[0].Delta.ToolCalls)
	}
}

// The corrupting case: a real client tool call is streaming when a server tool
// runs. Without the guard the search query is appended to that call's arguments
// and the caller unmarshals invalid JSON.
func TestStreamParse_ServerToolUseDoesNotCorruptAnInFlightToolCall(t *testing.T) {
	state := &streamState{messageID: "msg_mix", model: "claude-sonnet-4-20250514"}

	toolStart := `{"type":"content_block_start","index":0,"content_block":` +
		`{"type":"tool_use","id":"toolu_1","name":"get_weather"}}`
	if _, _, err := state.parseSSELine("content_block_start", toolStart); err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	args := `{"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{\"city\":"}}`
	chunk, _, err := state.parseSSELine("content_block_delta", args)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if chunk == nil || len(chunk.Choices[0].Delta.ToolCalls) != 1 {
		t.Fatal("the client tool call's own arguments must still stream")
	}

	// Anthropic now opens a server tool block and streams its query.
	srvStart := `{"type":"content_block_start","index":1,"content_block":` +
		`{"type":"server_tool_use","id":"srvtoolu_1","name":"web_search"}}`
	if _, _, err := state.parseSSELine("content_block_start", srvStart); err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	srvDelta := `{"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta",` +
		`"partial_json":"{\"query\":\"weather\"}"}}`
	chunk, _, err = state.parseSSELine("content_block_delta", srvDelta)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if chunk != nil {
		t.Fatalf("the search query was appended to get_weather's arguments: %+v",
			chunk.Choices[0].Delta.ToolCalls)
	}
}

// ---------------------------------------------------------------------------
// Inline file_data parts
// ---------------------------------------------------------------------------

func TestTranslateVisionContent_FileDataPDF(t *testing.T) {
	content := json.RawMessage(`[
		{"type":"text","text":"Summarize this PDF"},
		{"type":"file","file":{"file_data":"data:application/pdf;base64,JVBERi0x","filename":"sample.pdf"}}
	]`)

	blocks := translateVisionContent(content)
	if len(blocks) != 2 {
		t.Fatalf("blocks length = %d, want 2", len(blocks))
	}
	if blocks[0].Type != "text" || blocks[0].Text != "Summarize this PDF" {
		t.Errorf("blocks[0] = %+v, want preserved text block", blocks[0])
	}
	if blocks[1].Type != "document" {
		t.Errorf("blocks[1].Type = %q, want document", blocks[1].Type)
	}
	if blocks[1].Source == nil || blocks[1].Source.Type != "base64" ||
		blocks[1].Source.MediaType != "application/pdf" || blocks[1].Source.Data != "JVBERi0x" {
		t.Fatalf("unexpected source: %+v", blocks[1].Source)
	}
}

func TestTranslateVisionContent_FileDataImageMime(t *testing.T) {
	// An image/* file_data maps onto an image block, not a document block.
	content := json.RawMessage(`[
		{"type":"file","file":{"file_data":"data:image/png;base64,iVBORw0KGgo="}}
	]`)

	blocks := translateVisionContent(content)
	if len(blocks) != 1 || blocks[0].Type != "image" {
		t.Fatalf("blocks = %+v, want a single image block", blocks)
	}
	if blocks[0].Source == nil || blocks[0].Source.MediaType != "image/png" {
		t.Fatalf("unexpected source: %+v", blocks[0].Source)
	}
}

func TestTranslateVisionContent_MixedTextImageFilePreserved(t *testing.T) {
	content := json.RawMessage(`[
		{"type":"text","text":"Compare"},
		{"type":"image_url","image_url":{"url":"data:image/png;base64,iVBORw0KGgo="}},
		{"type":"file","file":{"file_data":"data:application/pdf;base64,JVBERi0x"}}
	]`)

	blocks := translateVisionContent(content)
	if len(blocks) != 3 {
		t.Fatalf("blocks length = %d, want 3", len(blocks))
	}
	if blocks[0].Type != "text" || blocks[1].Type != "image" || blocks[2].Type != "document" {
		t.Fatalf("block types = %q,%q,%q, want text,image,document", blocks[0].Type, blocks[1].Type, blocks[2].Type)
	}
}

func TestTranslateVisionContent_UnusableFileDataKeepsFileID(t *testing.T) {
	// file_data that is not a data: URI with data leaves the part to the
	// file_id handling, as when no file_data is sent.
	for name, fileData := range map[string]string{
		"not a data URI":  "JVBERi0x",
		"no data":         "data:application/pdf;base64,",
		"no media marker": "data:application/pdf",
	} {
		t.Run(name, func(t *testing.T) {
			content := json.RawMessage(`[
				{"type":"file","file":{"file_data":"` + fileData + `","file_id":"https://example.com/doc.pdf","format":"application/pdf"}}
			]`)
			blocks := translateVisionContent(content)
			if len(blocks) != 1 || blocks[0].Source == nil {
				t.Fatalf("blocks = %+v, want the file_id block", blocks)
			}
			if blocks[0].Source.Type != "url" || blocks[0].Source.URL != "https://example.com/doc.pdf" {
				t.Fatalf("source = %+v, want the file_id URL", blocks[0].Source)
			}
		})
	}
}

func TestTranslateVisionContent_InlineFileOtherThanPDFOrImageIsNotADocument(t *testing.T) {
	// Anthropic's base64 document block takes PDF, so other inline media
	// types are not sent as one; with no file_id the part is left out.
	content := json.RawMessage(`[
		{"type":"text","text":"Read this"},
		{"type":"file","file":{"file_data":"data:text/plain;base64,aGVsbG8="}}
	]`)
	blocks := translateVisionContent(content)
	if len(blocks) != 1 || blocks[0].Type != "text" {
		t.Fatalf("blocks = %+v, want only the text block", blocks)
	}
}

func TestTranslateVisionContent_InlineFileBlockValidatesMediaTypeAndBase64(t *testing.T) {
	// Uppercase DATA:/APPLICATION/PDF is normalized to lowercase.
	upper := json.RawMessage(`[
		{"type":"file","file":{"file_data":"DATA:APPLICATION/PDF;BASE64,JVBERi0x"}}
	]`)
	blocks := translateVisionContent(upper)
	if len(blocks) != 1 || blocks[0].Type != "document" || blocks[0].Source == nil || blocks[0].Source.MediaType != "application/pdf" {
		t.Fatalf("expected normalized document block, got %+v", blocks)
	}

	// Unsupported MIME types (e.g. image/svg+xml, image/png;foo=bar) or invalid base64
	// are not emitted as inline base64 blocks.
	for name, fileData := range map[string]string{
		"svg":            "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=",
		"invalid base64": "data:application/pdf;base64,!!!not-base64!!!",
		"mime params":    "data:image/png;foo=bar;base64,iVBORw0KGgo=",
	} {
		t.Run(name, func(t *testing.T) {
			if got := inlineFileBlock(fileData, ""); got != nil {
				t.Fatalf("inlineFileBlock(%q) = %+v, want nil", fileData, got)
			}
		})
	}
}
