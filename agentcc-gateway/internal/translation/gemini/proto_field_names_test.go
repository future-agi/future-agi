package gemini_test

import (
	"slices"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/translation/gemini"
)

// GenAI takes a system instruction under its protobuf name as well as its JSON
// name. Either becomes the same leading system message, in the translated
// request and in the native inspection view.
func TestSystemInstructionUnderEitherName(t *testing.T) {
	const want = "You are a helpful assistant."
	for _, field := range []string{"systemInstruction", "system_instruction"} {
		t.Run(field, func(t *testing.T) {
			body := []byte(`{"` + field + `":{"parts":[{"text":"` + want + `"}]},"contents":[{"role":"user","parts":[{"text":"Hi"}]}]}`)
			translated, drops, err := translator().RequestToCanonical(body)
			if err != nil || len(drops) != 0 {
				t.Fatalf("RequestToCanonical: drops %v, err %v", drops, err)
			}
			native, err := gemini.NativeInspectionRequest(body)
			if err != nil {
				t.Fatalf("NativeInspectionRequest: %v", err)
			}
			for _, view := range []*models.ChatCompletionRequest{translated, native} {
				m := view.Messages
				if len(m) != 2 || m[0].Role != "system" || contentStr(t, m[0].Content) != want || m[1].Role != "user" || contentStr(t, m[1].Content) != "Hi" {
					t.Fatalf("messages = %s; want the system instruction, then the user turn", mustMarshal(t, m))
				}
			}
		})
	}
}

// A function call and its response under their protobuf names translate as
// they do under their JSON names: an assistant tool call, then a tool message
// bound to it by one id. The response text is in the native inspection view.
func TestFunctionPartsUnderProtobufNames(t *testing.T) {
	for _, names := range [][2]string{{"functionCall", "functionResponse"}, {"function_call", "function_response"}} {
		t.Run(names[1], func(t *testing.T) {
			body := []byte(`{"contents":[{"role":"user","parts":[{"text":"weather?"}]},{"role":"model","parts":[{"` + names[0] + `":{"name":"lookup","args":{"q":"London"}}}]},{"role":"user","parts":[{"` + names[1] + `":{"name":"lookup","response":{"r":"sunny"}}}]}]}`)
			translated, drops, err := translator().RequestToCanonical(body)
			if err != nil || len(drops) != 0 {
				t.Fatalf("RequestToCanonical: drops %v, err %v", drops, err)
			}
			native, err := gemini.NativeInspectionRequest(body)
			if err != nil {
				t.Fatalf("NativeInspectionRequest: %v", err)
			}
			for _, view := range []*models.ChatCompletionRequest{translated, native} {
				m := view.Messages
				if len(m) != 3 || m[1].Role != "assistant" || len(m[1].ToolCalls) != 1 || m[2].Role != "tool" {
					t.Fatalf("messages = %s; want user, assistant tool call, tool result", mustMarshal(t, m))
				}
				call := m[1].ToolCalls[0]
				if call.Function.Name != "lookup" || call.Function.Arguments != `{"q":"London"}` || m[2].ToolCallID != call.ID || m[2].Name != "lookup" || contentStr(t, m[2].Content) != `{"r":"sunny"}` {
					t.Fatalf("messages = %s; want the call and its result bound by one id", mustMarshal(t, m))
				}
			}
		})
	}
}

// A field set under both names is refused by the translation and by the native
// inspection view: which of the two the provider would act on is not known.
func TestFieldUnderBothNamesIsRefused(t *testing.T) {
	user := `{"role":"user","parts":[{"text":"look it up"}]}`
	for _, tc := range []struct{ name, body, want string }{
		{"system instruction",
			`{"systemInstruction":{"parts":[{"text":"be brief"}]},"system_instruction":{"parts":[{"text":"be long"}]},"contents":[` + user + `]}`,
			"gemini inbound: duplicate systemInstruction"},
		{"function call",
			`{"contents":[` + user + `,{"role":"model","parts":[{"functionCall":{"name":"lookup","args":{}},"function_call":{"name":"lookup","args":{}}}]}]}`,
			"gemini inbound: duplicate functionCall"},
		{"function response",
			`{"contents":[` + user + `,{"role":"user","parts":[{"functionResponse":{"name":"lookup","response":{}},"function_response":{"name":"lookup","response":{}}}]}]}`,
			"gemini inbound: duplicate functionResponse"},
		{"output cap",
			`{"generationConfig":{"maxOutputTokens":5,"max_output_tokens":9},"contents":[` + user + `]}`,
			"gemini inbound: duplicate maxOutputTokens"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if req, _, err := translator().RequestToCanonical([]byte(tc.body)); err == nil || err.Error() != tc.want {
				t.Fatalf("RequestToCanonical = %v, %v; want error %q", req, err, tc.want)
			}
			if view, err := gemini.NativeInspectionRequest([]byte(tc.body)); err == nil || err.Error() != tc.want {
				t.Fatalf("NativeInspectionRequest = %v, %v; want error %q", view, err, tc.want)
			}
		})
	}
}

// The generation settings under their protobuf names take effect as under their
// JSON names, in the translated request and in the native inspection view.
func TestGenerationConfigUnderProtobufNames(t *testing.T) {
	body := []byte(`{"generation_config":{"max_output_tokens":3,"top_p":0.5,"top_k":4,"candidate_count":2,"response_modalities":["TEXT"]},"contents":[{"role":"user","parts":[{"text":"Hi"}]}]}`)
	translated, drops, err := translator().RequestToCanonical(body)
	if err != nil {
		t.Fatalf("RequestToCanonical: %v", err)
	}
	if want := []string{"top_k_unsupported", "response_modalities_unsupported"}; !slices.Equal(drops, want) {
		t.Errorf("drops = %v, want %v", drops, want)
	}
	native, err := gemini.NativeInspectionRequest(body)
	if err != nil {
		t.Fatalf("NativeInspectionRequest: %v", err)
	}
	for _, view := range []*models.ChatCompletionRequest{translated, native} {
		if view.MaxTokens == nil || *view.MaxTokens != 3 || view.TopP == nil || *view.TopP != 0.5 || view.N == nil || *view.N != 2 {
			t.Errorf("request = %s; want max_tokens 3, top_p 0.5, n 2", mustMarshal(t, view))
		}
	}
}
