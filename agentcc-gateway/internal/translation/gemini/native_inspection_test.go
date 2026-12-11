package gemini_test

import (
	"encoding/base64"
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/translation/gemini"
)

const testAWSKey = "AKIAIOSFODNN7EXAMPLE"

// Literal text beginning with "<<<image:" must stay text in both the native
// inspection view and the canonical translation, never turning into an
// image_url block.
func TestLiteralImageSentinelTextStaysText(t *testing.T) {
	cases := []struct {
		name      string
		body      string
		wantText  string
		wantImage bool
	}{
		{
			name:     "user text with closing markers",
			body:     `{"contents":[{"role":"user","parts":[{"text":"<<<image:deploy with ` + testAWSKey + `>>>"}]}]}`,
			wantText: "<<<image:deploy with " + testAWSKey + ">>>",
		},
		{
			name:     "user text without closing markers",
			body:     `{"contents":[{"role":"user","parts":[{"text":"<<<image:deploy with ` + testAWSKey + `"}]}]}`,
			wantText: "<<<image:deploy with " + testAWSKey,
		},
		{
			name:     "model turn sentinel text",
			body:     `{"contents":[{"role":"model","parts":[{"text":"<<<image:` + testAWSKey + `>>>"}]}]}`,
			wantText: "<<<image:" + testAWSKey + ">>>",
		},
		{
			name:      "sentinel text alongside a real inline image",
			body:      `{"contents":[{"role":"user","parts":[{"text":"<<<image:` + testAWSKey + `>>>"},{"inlineData":{"mimeType":"image/png","data":"iVBORw0KGgo="}}]}]}`,
			wantText:  "<<<image:" + testAWSKey + ">>>",
			wantImage: true,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			native, err := gemini.NativeInspectionRequest([]byte(tc.body))
			if err != nil {
				t.Fatalf("NativeInspectionRequest: %v", err)
			}
			translated, _, err := translator().RequestToCanonical([]byte(tc.body))
			if err != nil {
				t.Fatalf("RequestToCanonical: %v", err)
			}
			for _, view := range []*models.ChatCompletionRequest{native, translated} {
				if len(view.Messages) != 1 {
					t.Fatalf("messages = %d, want 1", len(view.Messages))
				}
				raw := view.Messages[0].Content
				if !tc.wantImage {
					if got := contentStr(t, raw); got != tc.wantText {
						t.Fatalf("content = %q, want plain text %q", got, tc.wantText)
					}
					continue
				}
				var parts []struct {
					Type     string `json:"type"`
					Text     string `json:"text"`
					ImageURL *struct {
						URL string `json:"url"`
					} `json:"image_url"`
				}
				if err := json.Unmarshal(raw, &parts); err != nil {
					t.Fatalf("expected multipart content: %v (%s)", err, raw)
				}
				if len(parts) != 2 {
					t.Fatalf("parts = %d, want 2: %s", len(parts), raw)
				}
				if parts[0].Type != "text" || parts[0].Text != tc.wantText {
					t.Errorf("parts[0] = %+v, want text %q", parts[0], tc.wantText)
				}
				if parts[1].Type != "image_url" || parts[1].ImageURL == nil || !strings.HasPrefix(parts[1].ImageURL.URL, "data:image/png;base64,") {
					t.Errorf("parts[1] = %+v, want PNG image_url", parts[1])
				}
			}
		})
	}
}

// NativeInspectionRequest projects every native Gemini request part that
// reaches Google — across contents, systemInstruction, multimodal
// functionResponse parts, executableCode, codeExecutionResult, inlineData,
// fileData, and top-level config/tool fields — without turning valid binary
// PNGs into garbage text.
func TestNativeInspectionProjectsEveryPartType(t *testing.T) {
	encodedSecret := base64.StdEncoding.EncodeToString([]byte("deploy with " + testAWSKey))
	body := `{
		"systemInstruction": {"parts": [
			{"text": "prefix"},
			{"text": "` + testAWSKey + `"},
			{"executableCode": {"language": "PYTHON", "code": "sys_code = '` + testAWSKey + `'"}}
		]},
		"contents": [
			{"role": "user", "parts": [
				{"inline_data": {"mime_type": "text/plain", "data": "` + encodedSecret + `"}},
				{"file_data": {"mime_type": "application/pdf", "file_uri": "postgres://admin:secretpass@db.example.com:5432/mydb"}}
			]},
			{"role": "model", "parts": [
				{"inlineData": {"mimeType": "image/png", "data": "iVBORw0KGgo="}},
				{"executable_code": {"language": "PYTHON", "code": "model_code = '` + testAWSKey + `'"}}
			]},
			{"role": "user", "parts": [
				{"code_execution_result": {"outcome": "OUTCOME_OK", "output": "out:` + testAWSKey + `"}},
				{"functionResponse": {
					"name": "read_doc",
					"response": {"status": "ok"},
					"parts": [{"inlineData": {"mimeType": "text/plain", "data": "` + encodedSecret + `"}}]
				}}
			]}
		],
		"tools": [{"googleSearch": {"note": "` + testAWSKey + `"}}],
		"toolConfig": {"functionCallingConfig": {"mode": "AUTO", "allowedFunctionNames": ["fn_` + testAWSKey + `"]}},
		"generation_config": {
			"stop_sequences": ["stop_` + testAWSKey + `"],
			"response_schema": {"type": "OBJECT", "description": "schema_` + testAWSKey + `"},
			"response_json_schema": {"type": "object", "description": "jschema_` + testAWSKey + `"}
		},
		"safety_settings": [{"category": "cat_` + testAWSKey + `", "threshold": "BLOCK_NONE"}],
		"cached_content": "cachedContents/` + testAWSKey + `"
	}`

	view, err := gemini.NativeInspectionRequest([]byte(body))
	if err != nil {
		t.Fatalf("NativeInspectionRequest: %v", err)
	}
	marshaled := string(mustMarshal(t, view))
	for _, want := range []string{
		"sys_code = '" + testAWSKey + "'",
		"deploy with " + testAWSKey,
		"postgres://admin:secretpass@db.example.com:5432/mydb",
		"model_code = '" + testAWSKey + "'",
		"out:" + testAWSKey,
		"data:image/png;base64,iVBORw0KGgo=",
		"stop_" + testAWSKey,
	} {
		if !strings.Contains(marshaled, want) {
			t.Errorf("native inspection view missing %q", want)
		}
	}
	for _, key := range []string{
		"gemini_tools",
		"gemini_allowed_functions",
		"gemini_response_schema",
		"gemini_response_json_schema",
		"gemini_safety_settings",
		"gemini_cached_content",
	} {
		if raw := string(view.Extra[key]); !strings.Contains(raw, testAWSKey) {
			t.Errorf("view.Extra[%q] = %q, want %q", key, raw, testAWSKey)
		}
	}
	// System instruction with multiple text parts uses multipart so adjacent
	// text parts do not glue word characters together.
	if len(view.Messages) == 0 || view.Messages[0].Role != "system" {
		t.Fatalf("expected leading system message, got %+v", view.Messages)
	}
	var sysParts []map[string]string
	if err := json.Unmarshal(view.Messages[0].Content, &sysParts); err != nil || len(sysParts) != 3 {
		t.Fatalf("system content = %s, want 3 multipart text blocks", view.Messages[0].Content)
	}
}

// Duplicate camelCase and snake_case spellings are refused for every newly
// folded Gemini field, matching the existing protobuf-name rule.
func TestDuplicatePartAndConfigFieldSpellingsRefused(t *testing.T) {
	clean := `{"role":"user","parts":[{"text":"hi"}]}`
	cases := []struct {
		name, body, want string
	}{
		{
			"inlineData",
			`{"contents":[{"role":"user","parts":[{"inlineData":{"mimeType":"text/plain","data":"YQ=="},"inline_data":{"mime_type":"text/plain","data":"Yg=="}}]}]}`,
			"gemini inbound: duplicate inlineData",
		},
		{
			"inlineData mimeType",
			`{"contents":[{"role":"user","parts":[{"inlineData":{"mimeType":"text/plain","mime_type":"text/html","data":"YQ=="}}]}]}`,
			"gemini inbound: duplicate mimeType",
		},
		{
			"fileData",
			`{"contents":[{"role":"user","parts":[{"fileData":{"mimeType":"text/plain","fileUri":"gs://a"},"file_data":{"mime_type":"text/plain","file_uri":"gs://b"}}]}]}`,
			"gemini inbound: duplicate fileData",
		},
		{
			"fileData fileUri",
			`{"contents":[{"role":"user","parts":[{"fileData":{"mimeType":"text/plain","fileUri":"gs://a","file_uri":"gs://b"}}]}]}`,
			"gemini inbound: duplicate fileUri",
		},
		{
			"executableCode",
			`{"contents":[{"role":"model","parts":[{"executableCode":{"code":"a"},"executable_code":{"code":"b"}}]}]}`,
			"gemini inbound: duplicate executableCode",
		},
		{
			"codeExecutionResult",
			`{"contents":[{"role":"user","parts":[{"codeExecutionResult":{"output":"a"},"code_execution_result":{"output":"b"}}]}]}`,
			"gemini inbound: duplicate codeExecutionResult",
		},
		{
			"generationConfig",
			`{"contents":[` + clean + `],"generationConfig":{},"generation_config":{}}`,
			"gemini inbound: duplicate generationConfig",
		},
		{
			"stopSequences",
			`{"contents":[` + clean + `],"generationConfig":{"stopSequences":["a"],"stop_sequences":["b"]}}`,
			"gemini inbound: duplicate stopSequences",
		},
		{
			"safetySettings",
			`{"contents":[` + clean + `],"safetySettings":[],"safety_settings":[]}`,
			"gemini inbound: duplicate safetySettings",
		},
		{
			"cachedContent",
			`{"contents":[` + clean + `],"cachedContent":"cachedContents/a","cached_content":"cachedContents/b"}`,
			"gemini inbound: duplicate cachedContent",
		},
		{
			"systemInstruction duplicate part field",
			`{"systemInstruction":{"parts":[{"executableCode":{"code":"a"},"executable_code":{"code":"b"}}]},"contents":[` + clean + `]}`,
			"gemini inbound: duplicate executableCode",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if view, err := gemini.NativeInspectionRequest([]byte(tc.body)); err == nil || err.Error() != tc.want {
				t.Fatalf("NativeInspectionRequest = %v, %v; want error %q", view, err, tc.want)
			}
			if req, _, err := translator().RequestToCanonical([]byte(tc.body)); err == nil || err.Error() != tc.want {
				t.Fatalf("RequestToCanonical = %v, %v; want error %q", req, err, tc.want)
			}
		})
	}
}
