package eligibility

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// nativeSignedToolCallID is the id the native Gemini adapter writes for the
// call id "call_0123456789abcdef" and the signature "Zm9vYmFy"
// (TestPackToolCallIDFormIsSigned in the gemini package pins it).
const nativeSignedToolCallID = "call_0123456789abcdef-sig-Zm9vYmFy"

// J31-01: a conversation returned by OpenRouter must be accepted for the next
// turn on both BYOK and opted-in managed routes. Without native thought
// signature fallback enabled (e.g. Auto routing or non-fallback adapters),
// Rule 10 still requires the signature representation the adapter restores.
func TestW2B3OpenRouterToolHistory(t *testing.T) {
	const call = `{"id":"call_weather","type":"function","function":{"name":"weather","arguments":"{}"}}`
	const signedCall = `{"id":"call_weather","type":"function","function":{"name":"weather","arguments":"{}"},"extra_content":{"google":{"thought_signature":"synthetic-signature"}}}`
	const encrypted = `[{"type":"reasoning.encrypted","data":"synthetic-signature","format":"google-gemini-v1","index":0}]`
	cases := []struct {
		name       string
		calls      string
		details    string
		aggregator bool
		wantOK     bool
	}{
		{"openrouter extra content", signedCall, `null`, true, true},
		{"openrouter encrypted reasoning", call, encrypted, true, true},
		{"openrouter both representations", signedCall, encrypted, true, true},
		{"openrouter parallel calls with message reasoning", call + `,{"id":"call_time","type":"function","function":{"name":"time","arguments":"{}"}}`, encrypted, true, true},
		{"openrouter unsigned", call, `null`, true, false},
		{"openrouter summary is not signature", call, `[{"type":"reasoning.text","text":"Check weather","format":"google-gemini-v1"}]`, true, false},
		{"openrouter empty encrypted data", call, `[{"type":"reasoning.encrypted","data":"","format":"google-gemini-v1"}]`, true, false},
		{"openrouter other provider reasoning", call, `[{"type":"reasoning.encrypted","data":"opaque","format":"openai-responses-v1"}]`, true, false},
		{"openrouter empty extra content", `{"id":"call_weather","extra_content":{"google":{"thought_signature":""}}}`, `null`, true, false},
		{"openrouter other extra content", `{"id":"call_weather","extra_content":{"other":{"thought_signature":"opaque"}}}`, `null`, true, false},
		{"openrouter native marker alone is not translated", `{"id":"call_weather::sig::c2ln","type":"function"}`, `null`, true, false},
		{"native marker", `{"id":"call_weather::sig::c2ln","type":"function"}`, `null`, false, true},
		// The id form the native adapter writes today (packToolCallID; its
		// gemini test pins this exact id for this call and signature).
		{"native signed id", `{"id":"` + nativeSignedToolCallID + `","type":"function"}`, `null`, false, true},
		{"openrouter native signed id alone is not translated", `{"id":"` + nativeSignedToolCallID + `","type":"function"}`, `null`, true, false},
		{"native look-alike id is unsigned", `{"id":"toolu_01-sig-abcd","type":"function"}`, `null`, false, false},
		{"native cannot restore extra content", signedCall, `null`, false, false},
		{"native cannot restore reasoning details", call, encrypted, false, false},
	}
	for _, tc := range cases {
		for _, managed := range []bool{false, true} {
			mode := "byok"
			if managed {
				mode = "managed"
			}
			t.Run(tc.name+"/"+mode, func(t *testing.T) {
				var req models.ChatCompletionRequest
				body := `{"model":"google/gemini-3.5-flash","messages":[{"role":"user","content":"Weather?"},{"role":"assistant","tool_calls":[` + tc.calls + `],"reasoning_details":` + tc.details + `},{"role":"tool","tool_call_id":"call_weather","content":"Sunny"}]}`
				if err := json.Unmarshal([]byte(body), &req); err != nil {
					t.Fatal(err)
				}
				in := byokIn(nil)
				if managed {
					in = managedIn(nil, nil)
					// Native controls have no catalog endpoint in this fixture;
					// opt into collection so rule 5 does not mask rule 10.
					in.Org.ManagedModels.AllowDataCollection = !tc.aggregator
				}
				in.Model, in.Request, in.Aggregator = req.Model, &req, tc.aggregator
				in.ProviderID = "custom-provider-id"
				got := Check(&in)
				if got.OK != tc.wantOK {
					t.Fatalf("continuation allowed = %t, want %t; code=%s reason=%s", got.OK, tc.wantOK, got.Code, got.Reason)
				}
				if !tc.wantOK && got.Code != CodeToolHistoryIncompatible {
					t.Fatalf("refused for %s, want %s", got.Code, CodeToolHistoryIncompatible)
				}
			})
		}
	}
}

func TestW2B3OpenRouterSignatureDoesNotCoverOtherMessages(t *testing.T) {
	var req models.ChatCompletionRequest
	if err := json.Unmarshal([]byte(`{"messages":[
		{"role":"assistant","tool_calls":[{"id":"call_old"}]},
		{"role":"tool","tool_call_id":"call_old","content":"Done"},
		{"role":"assistant","tool_calls":[{"id":"call_new"}],"reasoning_details":[{"type":"reasoning.encrypted","data":"synthetic-signature","format":"google-gemini-v1"}]}
	]}`), &req); err != nil {
		t.Fatal(err)
	}
	in := byokIn(nil)
	in.Model, in.Request, in.Aggregator = "google/gemini-3.5-flash", &req, true
	if got := Check(&in); got.OK || got.Code != CodeToolHistoryIncompatible {
		t.Fatalf("unsigned earlier assistant was accepted: %+v", got)
	}
}

func TestNativeGeminiThoughtSignatureFallback(t *testing.T) {
	unsignedReq := &models.ChatCompletionRequest{
		Model: "google/gemini-3.8-flash",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"Check weather"`)},
			{Role: "assistant", ToolCalls: []models.ToolCall{
				{ID: "call_plain_1", Type: "function", Function: models.FunctionCall{Name: "get_weather", Arguments: `{"city":"Paris"}`}},
			}},
			{Role: "tool", ToolCallID: "call_plain_1", Content: json.RawMessage(`"Sunny"`)},
		},
	}

	t.Run("explicit native gemini with fallback allows unsigned history", func(t *testing.T) {
		in := byokIn(nil)
		in.Model = unsignedReq.Model
		in.Request = unsignedReq
		in.Auto = false
		in.Aggregator = false
		in.SupportsThoughtSignatureFallback = true
		if got := Check(&in); !got.OK {
			t.Fatalf("explicit native gemini refused: %+v", got)
		}
	})

	t.Run("explicit native gemini without fallback capability still refused", func(t *testing.T) {
		in := byokIn(nil)
		in.Model = unsignedReq.Model
		in.Request = unsignedReq
		in.Auto = false
		in.Aggregator = false
		in.SupportsThoughtSignatureFallback = false
		if got := Check(&in); got.OK || got.Code != CodeToolHistoryIncompatible {
			t.Fatalf("explicit route without fallback should be refused, got %+v", got)
		}
	})

	t.Run("auto routing still refuses unsigned history even with fallback", func(t *testing.T) {
		in := byokIn(nil)
		in.Model = unsignedReq.Model
		in.Request = unsignedReq
		in.Auto = true
		in.Aggregator = false
		in.SupportsThoughtSignatureFallback = true
		if got := Check(&in); got.OK || got.Code != CodeToolHistoryIncompatible {
			t.Fatalf("auto candidate with unsigned history should be refused, got %+v", got)
		}
	})

	t.Run("aggregator still refuses unsigned history even if fallback flag set", func(t *testing.T) {
		in := byokIn(nil)
		in.Model = unsignedReq.Model
		in.Request = unsignedReq
		in.Auto = false
		in.Aggregator = true
		in.SupportsThoughtSignatureFallback = true
		if got := Check(&in); got.OK || got.Code != CodeToolHistoryIncompatible {
			t.Fatalf("aggregator with unsigned history should be refused, got %+v", got)
		}
	})

	t.Run("native parallel tool calls signed on call 0 only allowed under auto", func(t *testing.T) {
		req := &models.ChatCompletionRequest{
			Model: "google/gemini-3.8-flash",
			Messages: []models.Message{
				{Role: "user", Content: json.RawMessage(`"Check weather and time"`)},
				{Role: "assistant", ToolCalls: []models.ToolCall{
					{ID: nativeSignedToolCallID, Type: "function", Function: models.FunctionCall{Name: "weather", Arguments: `{}`}},
					{ID: "call_sibling_plain", Type: "function", Function: models.FunctionCall{Name: "time", Arguments: `{}`}},
				}},
				{Role: "tool", ToolCallID: nativeSignedToolCallID, Content: json.RawMessage(`"Sunny"`)},
				{Role: "tool", ToolCallID: "call_sibling_plain", Content: json.RawMessage(`"12:00"`)},
			},
		}
		in := byokIn(nil)
		in.Model = req.Model
		in.Request = req
		in.Auto = true
		in.Aggregator = false
		in.SupportsThoughtSignatureFallback = true
		if got := Check(&in); !got.OK {
			t.Fatalf("parallel native turn signed on call 0 refused under auto: %+v", got)
		}
	})

	t.Run("native parallel tool calls with no signed sibling refused under auto", func(t *testing.T) {
		req := &models.ChatCompletionRequest{
			Model: "google/gemini-3.8-flash",
			Messages: []models.Message{
				{Role: "user", Content: json.RawMessage(`"Check weather and time"`)},
				{Role: "assistant", ToolCalls: []models.ToolCall{
					{ID: "call_sibling_plain_0", Type: "function", Function: models.FunctionCall{Name: "weather", Arguments: `{}`}},
					{ID: "call_sibling_plain_1", Type: "function", Function: models.FunctionCall{Name: "time", Arguments: `{}`}},
				}},
				{Role: "tool", ToolCallID: "call_sibling_plain_0", Content: json.RawMessage(`"Sunny"`)},
				{Role: "tool", ToolCallID: "call_sibling_plain_1", Content: json.RawMessage(`"12:00"`)},
			},
		}
		in := byokIn(nil)
		in.Model = req.Model
		in.Request = req
		in.Auto = true
		in.Aggregator = false
		in.SupportsThoughtSignatureFallback = true
		if got := Check(&in); got.OK || got.Code != CodeToolHistoryIncompatible {
			t.Fatalf("parallel native turn with no signed sibling accepted under auto: %+v", got)
		}
	})

	t.Run("separate unsigned assistant turn refused under auto", func(t *testing.T) {
		req := &models.ChatCompletionRequest{
			Model: "google/gemini-3.8-flash",
			Messages: []models.Message{
				{Role: "user", Content: json.RawMessage(`"hi"`)},
				{Role: "assistant", ToolCalls: []models.ToolCall{
					{ID: "call_old_unsigned", Type: "function", Function: models.FunctionCall{Name: "a", Arguments: `{}`}},
				}},
				{Role: "tool", ToolCallID: "call_old_unsigned", Content: json.RawMessage(`"ok"`)},
				{Role: "assistant", ToolCalls: []models.ToolCall{
					{ID: nativeSignedToolCallID, Type: "function", Function: models.FunctionCall{Name: "b", Arguments: `{}`}},
				}},
				{Role: "tool", ToolCallID: nativeSignedToolCallID, Content: json.RawMessage(`"ok"`)},
			},
		}
		in := byokIn(nil)
		in.Model = req.Model
		in.Request = req
		in.Auto = true
		in.Aggregator = false
		in.SupportsThoughtSignatureFallback = true
		if got := Check(&in); got.OK || got.Code != CodeToolHistoryIncompatible {
			t.Fatalf("separate unsigned assistant turn accepted under auto: %+v", got)
		}
	})
}
