package server

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"net/http"
	"strings"
	"testing"
)

// Every native Gemini request part that reaches the upstream provider must
// pass through Secret Detection. Both generateContent and streamGenerateContent
// must block with 403 and zero upstream calls when a credential appears in
// sentinel-prefixed text, adjacent text parts, function calls, nested function
// response parts, inlineData, fileData, executableCode, codeExecutionResult,
// systemInstruction parts, tool declarations, generationConfig, cachedContent,
// or safetySettings.
func TestGenAINativeSecretDetectionBlocksEveryPart(t *testing.T) {
	secretText := "deploy with " + awsKey
	escapedAWSKey := `\u0041` + awsKey[1:]
	encodedSecret := base64.StdEncoding.EncodeToString([]byte(secretText))
	connSecret := "postgres://admin:secretpass@db.example.com:5432/mydb"
	clean := `{"role":"user","parts":[{"text":"look it up"}]}`

	blockedCases := []struct {
		name, body, token string
	}{
		{
			name:  "text starting with image sentinel and closing markers",
			body:  `{"contents":[{"role":"user","parts":[{"text":"<<<image:` + secretText + `>>>"}]}]}`,
			token: awsKey,
		},
		{
			name:  "text starting with image sentinel without closing markers",
			body:  `{"contents":[{"role":"user","parts":[{"text":"<<<image:` + secretText + `"}]}]}`,
			token: awsKey,
		},
		{
			name:  "model turn text starting with image sentinel",
			body:  `{"contents":[{"role":"model","parts":[{"text":"<<<image:` + secretText + `>>>"}]}]}`,
			token: awsKey,
		},
		{
			name:  "image sentinel text alongside real inline image",
			body:  `{"contents":[{"role":"user","parts":[{"text":"<<<image:` + secretText + `>>>"},{"inlineData":{"mimeType":"image/png","data":"iVBORw0KGgo="}}]}]}`,
			token: awsKey,
		},
		{
			name:  "adjacent text parts without separating whitespace",
			body:  `{"contents":[{"role":"user","parts":[{"text":"prefix"},{"text":"` + awsKey + `"}]}]}`,
			token: awsKey,
		},
		{
			name:  "systemInstruction adjacent text parts",
			body:  `{"systemInstruction":{"parts":[{"text":"prefix"},{"text":"` + awsKey + `"}]},"contents":[` + clean + `]}`,
			token: awsKey,
		},
		{
			name:  "functionCall args",
			body:  `{"contents":[` + clean + `,{"role":"model","parts":[{"functionCall":{"name":"deploy","args":{"key":"` + awsKey + `"}}}]}]}`,
			token: awsKey,
		},
		{
			name:  "function_call args with unicode escape",
			body:  `{"contents":[` + clean + `,{"role":"model","parts":[{"function_call":{"name":"deploy","args":{"key":"` + escapedAWSKey + `"}}}]}]}`,
			token: awsKey,
		},
		{
			name:  "functionResponse with unicode escape",
			body:  `{"contents":[` + clean + `,{"role":"user","parts":[{"functionResponse":{"name":"lookup","response":{"r":"` + escapedAWSKey + `"}}}]}]}`,
			token: awsKey,
		},
		{
			name:  "functionResponse nested multimodal parts",
			body:  `{"contents":[` + clean + `,{"role":"user","parts":[{"functionResponse":{"name":"read_doc","response":{"ok":true},"parts":[{"inlineData":{"mimeType":"text/plain","data":"` + encodedSecret + `"}}]}}]}]}`,
			token: awsKey,
		},
		{
			name:  "inlineData base64 text on user turn",
			body:  `{"contents":[{"role":"user","parts":[{"inlineData":{"mimeType":"text/plain","data":"` + encodedSecret + `"}}]}]}`,
			token: awsKey,
		},
		{
			name:  "inlineData base64 text on model turn",
			body:  `{"contents":[{"role":"model","parts":[{"inlineData":{"mimeType":"text/plain","data":"` + encodedSecret + `"}}]}]}`,
			token: awsKey,
		},
		{
			name:  "inline_data snake_case base64 text",
			body:  `{"contents":[{"role":"user","parts":[{"inline_data":{"mime_type":"text/plain","data":"` + encodedSecret + `"}}]}]}`,
			token: awsKey,
		},
		{
			name:  "inlineData base64 text disguised as image mime",
			body:  `{"contents":[{"role":"user","parts":[{"inlineData":{"mimeType":"image/png","data":"` + encodedSecret + `"}}]}]}`,
			token: awsKey,
		},
		{
			name:  "inlineData raw unencoded key on model turn",
			body:  `{"contents":[{"role":"model","parts":[{"inlineData":{"mimeType":"image/png","data":"` + awsKey + `"}}]}]}`,
			token: awsKey,
		},
		{
			name:  "fileData non-image connection string",
			body:  `{"contents":[{"role":"user","parts":[{"fileData":{"mimeType":"text/plain","fileUri":"` + connSecret + `"}}]}]}`,
			token: "secretpass",
		},
		{
			name:  "fileData image mime connection string",
			body:  `{"contents":[{"role":"user","parts":[{"fileData":{"mimeType":"image/jpeg","fileUri":"` + connSecret + `"}}]}]}`,
			token: "secretpass",
		},
		{
			name:  "fileData on model turn",
			body:  `{"contents":[{"role":"model","parts":[{"fileData":{"mimeType":"image/png","fileUri":"` + connSecret + `"}}]}]}`,
			token: "secretpass",
		},
		{
			name:  "file_data snake_case",
			body:  `{"contents":[{"role":"user","parts":[{"file_data":{"mime_type":"application/pdf","file_uri":"` + connSecret + `"}}]}]}`,
			token: "secretpass",
		},
		{
			name:  "executableCode",
			body:  `{"contents":[{"role":"model","parts":[{"executableCode":{"language":"PYTHON","code":"k = '` + awsKey + `'"}}]}]}`,
			token: awsKey,
		},
		{
			name:  "executable_code snake_case",
			body:  `{"contents":[{"role":"model","parts":[{"executable_code":{"language":"PYTHON","code":"k = '` + awsKey + `'"}}]}]}`,
			token: awsKey,
		},
		{
			name:  "codeExecutionResult",
			body:  `{"contents":[{"role":"user","parts":[{"codeExecutionResult":{"outcome":"OUTCOME_OK","output":"` + secretText + `"}}]}]}`,
			token: awsKey,
		},
		{
			name:  "code_execution_result snake_case",
			body:  `{"contents":[{"role":"user","parts":[{"code_execution_result":{"outcome":"OUTCOME_OK","output":"` + secretText + `"}}]}]}`,
			token: awsKey,
		},
		{
			name:  "systemInstruction inlineData",
			body:  `{"systemInstruction":{"parts":[{"inlineData":{"mimeType":"text/plain","data":"` + encodedSecret + `"}}]},"contents":[` + clean + `]}`,
			token: awsKey,
		},
		{
			name:  "system_instruction fileData",
			body:  `{"system_instruction":{"parts":[{"fileData":{"mimeType":"text/plain","fileUri":"` + connSecret + `"}}]},"contents":[` + clean + `]}`,
			token: "secretpass",
		},
		{
			name:  "multi-field part object",
			body:  `{"contents":[{"role":"user","parts":[{"text":"benign","functionResponse":{"name":"lookup","response":{"r":"` + secretText + `"}}}]}]}`,
			token: awsKey,
		},
		{
			name:  "tool function declaration description",
			body:  `{"contents":[` + clean + `],"tools":[{"functionDeclarations":[{"name":"lookup","description":"` + secretText + `","parameters":{"type":"OBJECT"}}]}]}`,
			token: awsKey,
		},
		{
			name:  "tool function declaration schema unicode escape",
			body:  `{"contents":[` + clean + `],"tools":[{"functionDeclarations":[{"name":"lookup","parameters":{"type":"OBJECT","properties":{"k":{"type":"STRING","description":"` + escapedAWSKey + `"}}}}]}]}`,
			token: awsKey,
		},
		{
			name:  "non-function server tool object",
			body:  `{"contents":[` + clean + `],"tools":[{"googleSearch":{"note":"` + secretText + `"}}]}`,
			token: awsKey,
		},
		{
			name:  "generationConfig stopSequences",
			body:  `{"contents":[` + clean + `],"generationConfig":{"stopSequences":["` + awsKey + `"]}}`,
			token: awsKey,
		},
		{
			name:  "generation_config response_schema",
			body:  `{"contents":[` + clean + `],"generation_config":{"response_schema":{"type":"OBJECT","description":"` + secretText + `"}}}`,
			token: awsKey,
		},
		{
			name:  "cachedContent",
			body:  `{"contents":[` + clean + `],"cachedContent":"cachedContents/` + awsKey + `"}`,
			token: awsKey,
		},
		{
			name:  "safetySettings",
			body:  `{"contents":[` + clean + `],"safetySettings":[{"category":"` + awsKey + `","threshold":"BLOCK_NONE"}]}`,
			token: awsKey,
		},
		{
			name:  "splitKeyInContents",
			body:  `{"contents":[{"role":"user","parts":[{"text":"AKIAIOSF"},{"text":"ODNN7EXAMPLE"}]}]}`,
			token: awsKey,
		},
		{
			name:  "splitKeyInSystemInstruction",
			body:  `{"systemInstruction":{"parts":[{"text":"AKIAIOSF"},{"text":"ODNN7EXAMPLE"}]},"contents":[` + clean + `]}`,
			token: awsKey,
		},
		{
			name:  "unknownTopLevelField",
			body:  `{"contents":[` + clean + `],"labels":{"note":"` + awsKey + `"}}`,
			token: awsKey,
		},
		{
			name:  "integerEnumExecutableCode",
			body:  `{"contents":[{"role":"model","parts":[{"executableCode":{"language":1,"code":"` + awsKey + `"}}]}]}`,
			token: awsKey,
		},
		{
			name:  "contentSiblingField",
			body:  `{"contents":[{"role":"user","parts":[{"text":"look it up"}],"foo":"` + awsKey + `"}]}`,
			token: awsKey,
		},
		{
			name:  "systemInstructionSiblingField",
			body:  `{"systemInstruction":{"parts":[{"text":"be brief"}],"foo":"` + awsKey + `"},"contents":[` + clean + `]}`,
			token: awsKey,
		},
		{
			name:  "nonStandardRole",
			body:  `{"contents":[{"role":"` + awsKey + `","parts":[{"text":"look it up"}]}]}`,
			token: awsKey,
		},
	}

	for _, action := range []string{"generateContent", "streamGenerateContent"} {
		for _, tc := range blockedCases {
			t.Run(action+"/"+tc.name, func(t *testing.T) {
				srv, up, forwarded := repeatedKeyServer(t)
				w := postGenAI(srv, "gemini-3.8-flash", action, tc.body)
				if w.Code != http.StatusForbidden || strings.Contains(w.Body.String(), tc.token) {
					t.Fatalf("status %d; want 403 without secret: %s", w.Code, w.Body.String())
				}
				if n := up.served(); n != 0 || forwarded() != nil {
					t.Fatalf("upstream called %d times; want none for a blocked request", n)
				}
			})
		}
	}

	// Clean native Gemini requests with sentinel-like text, PNG inlineData,
	// fileData, functionCall, executableCode, and schemas naming a "password"
	// field must still succeed and forward byte-for-byte.
	cleanBody := `{"contents":[{"role":"user","parts":[{"text":"<<<image:not a secret>>>"},{"inlineData":{"mimeType":"image/png","data":"iVBORw0KGgo="}},{"fileData":{"mimeType":"image/jpeg","fileUri":"https://example.com/photo.jpg"}}]},{"role":"model","parts":[{"functionCall":{"name":"get_weather","args":{"city":"London"}}},{"executableCode":{"language":"PYTHON","code":"print(1 + 1)"}}]}],"tools":[{"functionDeclarations":[{"name":"login","parameters":{"type":"OBJECT","properties":{"password":{"type":"STRING"}}}}]}]}`
	for _, action := range []string{"generateContent", "streamGenerateContent"} {
		t.Run("clean/"+action, func(t *testing.T) {
			srv, up, forwarded := repeatedKeyServer(t)
			w := postGenAI(srv, "gemini-3.8-flash", action, cleanBody)
			if w.Code != http.StatusOK || up.served() != 1 {
				t.Fatalf("status %d, upstream calls %d; want 200 and one: %s", w.Code, up.served(), w.Body.String())
			}
			if got := forwarded(); !bytes.Equal(got, []byte(cleanBody)) {
				t.Fatalf("upstream got different body:\n%s\nwant:\n%s", got, cleanBody)
			}
		})
	}
}

// On the translated path, literal text starting with "<<<image:" is also
// inspected as text (blocked when carrying a credential) and forwarded as a
// text message rather than converted into an image_url part.
func TestGenAITranslatedSentinelTextStaysText(t *testing.T) {
	blockedBody := `{"contents":[{"role":"user","parts":[{"text":"<<<image:deploy with ` + awsKey + `>>>"}]}]}`
	cleanBody := `{"contents":[{"role":"user","parts":[{"text":"<<<image:https://example.invalid/not-an-image>>>"}]}]}`

	for _, action := range []string{"generateContent", "streamGenerateContent"} {
		t.Run("blocked/"+action, func(t *testing.T) {
			srv, up, forwarded := repeatedKeyServer(t)
			w := postGenAI(srv, "gpt-5.5", action, blockedBody)
			if w.Code != http.StatusForbidden || up.served() != 0 || forwarded() != nil {
				t.Fatalf("status %d, upstream calls %d; want 403 and none: %s", w.Code, up.served(), w.Body.String())
			}
		})
		t.Run("clean/"+action, func(t *testing.T) {
			srv, up, forwarded := repeatedKeyServer(t)
			w := postGenAI(srv, "gpt-5.5", action, cleanBody)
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
				t.Fatalf("unmarshaling forwarded chat request: %v", err)
			}
			var content string
			if len(sent.Messages) != 1 || json.Unmarshal(sent.Messages[0].Content, &content) != nil || content != "<<<image:https://example.invalid/not-an-image>>>" {
				t.Fatalf("forwarded messages = %s; want literal text string, not image_url", forwarded())
			}
		})
	}
}
