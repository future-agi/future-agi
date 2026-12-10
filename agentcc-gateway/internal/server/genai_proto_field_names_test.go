package server

import (
	"encoding/json"
	"net/http"
	"strings"
	"testing"
)

// GenAI takes a field under its protobuf name (system_instruction) as well as
// its JSON name (systemInstruction). Text under either is inspected: a secret
// there is blocked before anything reaches the upstream, on the native path and
// the translated one. The JSON-name rows are the control.
func TestGenAIInspectsTextUnderProtobufFieldNames(t *testing.T) {
	secret := "deploy with " + awsKey
	clean := `{"role":"user","parts":[{"text":"look it up"}]}`
	functionTurns := func(call, response string) string {
		return `{"contents":[` + clean + `,{"role":"model","parts":[{"` + call + `":{"name":"lookup","args":{"q":"weather"}}}]},{"role":"user","parts":[{"` + response + `":{"name":"lookup","response":{"r":"` + secret + `"}}}]}]}`
	}
	cases := []struct{ name, body string }{
		{"systemInstruction", `{"systemInstruction":{"parts":[{"text":"` + secret + `"}]},"contents":[` + clean + `]}`},
		{"system_instruction", `{"system_instruction":{"parts":[{"text":"` + secret + `"}]},"contents":[` + clean + `]}`},
		{"functionResponse", functionTurns("functionCall", "functionResponse")},
		{"function_response", functionTurns("function_call", "function_response")},
	}
	srv, up, forwarded := repeatedKeyServer(t)
	for _, model := range []string{"gemini-3.8-flash", "gpt-5.5"} {
		for _, action := range []string{"generateContent", "streamGenerateContent"} {
			for _, tc := range cases {
				t.Run(model+"/"+action+"/"+tc.name, func(t *testing.T) {
					w := postGenAI(srv, model, action, tc.body)
					if w.Code != http.StatusForbidden || strings.Contains(w.Body.String(), awsKey) {
						t.Fatalf("status %d; want 403 without the secret: %s", w.Code, w.Body.String())
					}
					if n := up.served(); n != 0 || forwarded() != nil {
						t.Fatalf("upstream called %d times; want none for a blocked request", n)
					}
				})
			}
		}
	}
}

// A body that sets one field under both of its names is refused with 400, on
// both paths: which value the provider would act on is not known. The value
// under the protobuf name holds a secret, so a gateway reading only the JSON
// name would dispatch it.
func TestGenAIRefusesAFieldUnderBothNames(t *testing.T) {
	secret := "deploy with " + awsKey
	clean := `{"role":"user","parts":[{"text":"look it up"}]}`
	cases := []struct{ name, body string }{
		{"system instruction",
			`{"systemInstruction":{"parts":[{"text":"be brief"}]},"system_instruction":{"parts":[{"text":"` + secret + `"}]},"contents":[` + clean + `]}`},
		{"function call",
			`{"contents":[` + clean + `,{"role":"model","parts":[{"functionCall":{"name":"lookup","args":{"q":"weather"}},"function_call":{"name":"lookup","args":{"q":"` + secret + `"}}}]},{"role":"user","parts":[{"functionResponse":{"name":"lookup","response":{"r":"sunny"}}}]}]}`},
		{"function response",
			`{"contents":[` + clean + `,{"role":"model","parts":[{"functionCall":{"name":"lookup","args":{"q":"weather"}}}]},{"role":"user","parts":[{"functionResponse":{"name":"lookup","response":{"r":"sunny"}},"function_response":{"name":"lookup","response":{"r":"` + secret + `"}}}]}]}`},
	}
	srv, up, forwarded := repeatedKeyServer(t)
	for _, model := range []string{"gemini-3.8-flash", "gpt-5.5"} {
		for _, action := range []string{"generateContent", "streamGenerateContent"} {
			for _, tc := range cases {
				t.Run(model+"/"+action+"/"+tc.name, func(t *testing.T) {
					w := postGenAI(srv, model, action, tc.body)
					got := decodeGenAIError(t, w)
					if w.Code != http.StatusBadRequest || got.Error.Status != "INVALID_ARGUMENT" || strings.Contains(w.Body.String(), awsKey) {
						t.Fatalf("status %d, %s %q; want 400 INVALID_ARGUMENT without the secret", w.Code, got.Error.Status, got.Error.Message)
					}
					if n := up.served(); n != 0 || forwarded() != nil {
						t.Fatalf("upstream called %d times; want none for a refused request", n)
					}
				})
			}
		}
	}
}

// On the translated path the system instruction reaches the provider as the
// first message, a system one, under either name.
func TestGenAITranslatedSendsProtobufNamedSystemInstruction(t *testing.T) {
	for _, field := range []string{"systemInstruction", "system_instruction"} {
		for _, action := range []string{"generateContent", "streamGenerateContent"} {
			t.Run(field+"/"+action, func(t *testing.T) {
				srv, up, forwarded := repeatedKeyServer(t)
				body := `{"` + field + `":{"parts":[{"text":"answer in French"}]},"contents":[{"role":"user","parts":[{"text":"deploy it"}]}]}`
				w := postGenAI(srv, "gpt-5.5", action, body)
				if w.Code != http.StatusOK || up.served() != 1 {
					t.Fatalf("status %d, upstream calls %d; want 200 and one: %s", w.Code, up.served(), w.Body.String())
				}
				var sent struct {
					Messages []struct {
						Role    string          `json:"role"`
						Content json.RawMessage `json:"content"`
					} `json:"messages"`
				}
				if err := json.Unmarshal(forwarded(), &sent); err != nil {
					t.Fatalf("upstream body is not a chat request (%v): %s", err, forwarded())
				}
				var system string
				if len(sent.Messages) != 2 || sent.Messages[0].Role != "system" || json.Unmarshal(sent.Messages[0].Content, &system) != nil || system != "answer in French" || sent.Messages[1].Role != "user" {
					t.Fatalf("upstream messages: %s; want the system instruction, then the user turn", forwarded())
				}
			})
		}
	}
}

// A selected key policy counts a system instruction under either name as
// complete text input: safe text is served, and text the policy blocks is
// blocked as content, not refused as uninspectable.
func TestGenAISelectedPolicyInspectsProtobufNamedSystemInstruction(t *testing.T) {
	for _, field := range []string{"systemInstruction", "system_instruction"} {
		for _, action := range []string{"generateContent", "streamGenerateContent"} {
			for _, tc := range []struct {
				name, text string
				status     int
				calls      int32
			}{
				{"safe", "be brief", http.StatusOK, 1},
				{"pii", routeR2Prompt, http.StatusForbidden, 0},
			} {
				t.Run(field+"/"+action+"/"+tc.name, func(t *testing.T) {
					srv, calls := projectionR3Server(t, "pre", "enforce", "")
					path := "/v1beta/models/gemini-3.8-flash:" + action
					if action == "streamGenerateContent" {
						path += "?alt=sse"
					}
					body := `{"` + field + `":{"parts":[{"text":"` + tc.text + `"}]},"contents":[{"role":"user","parts":[{"text":"safe text"}]}]}`
					w := routeR2Send(srv, path, body, "a")
					if w.Code != tc.status || calls.Load() != tc.calls {
						t.Fatalf("status %d, upstream calls %d; want %d and %d: %s", w.Code, calls.Load(), tc.status, tc.calls, w.Body.String())
					}
					if tc.status == http.StatusForbidden && !strings.Contains(w.Body.String(), "content_blocked") {
						t.Fatalf("refused, but not as blocked content: %s", w.Body.String())
					}
				})
			}
		}
	}
}

// completeNativeInput accepts a system instruction under either name when it
// holds only text, the shape the inspection view projects in full.
func TestCompleteNativeInputReadsSystemInstructionUnderEitherName(t *testing.T) {
	contents := `"contents":[{"role":"user","parts":[{"text":"deploy it"}]}]`
	for _, tc := range []struct {
		name, body string
		want       bool
	}{
		{"systemInstruction text", `{` + contents + `,"systemInstruction":{"parts":[{"text":"be brief"}]}}`, true},
		{"system_instruction text", `{` + contents + `,"system_instruction":{"role":"system","parts":[{"text":"be brief"}]}}`, true},
		{"system_instruction with an image", `{` + contents + `,"system_instruction":{"parts":[{"text":"be brief"},{"inlineData":{"mimeType":"image/png","data":"eA=="}}]}}`, false},
		{"system_instruction with an unknown field", `{` + contents + `,"system_instruction":{"parts":[{"text":"be brief"}],"hidden":"text"}}`, false},
		{"system_instruction as a string", `{` + contents + `,"system_instruction":"be brief"}`, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := completeNativeInput("google", []byte(tc.body)); got != tc.want {
				t.Fatalf("completeNativeInput = %v, want %v", got, tc.want)
			}
		})
	}
}
