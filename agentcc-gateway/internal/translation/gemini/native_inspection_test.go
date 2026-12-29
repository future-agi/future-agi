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
	// text parts keep separate word boundaries while also appending the joined
	// run for split-token inspection.
	if len(view.Messages) == 0 || view.Messages[0].Role != "system" {
		t.Fatalf("expected leading system message, got %+v", view.Messages)
	}
	var sysParts []map[string]string
	if err := json.Unmarshal(view.Messages[0].Content, &sysParts); err != nil || len(sysParts) != 4 {
		t.Fatalf("system content = %s, want 4 multipart text blocks (3 parts + 1 joined run)", view.Messages[0].Content)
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

// Adjacent text runs in the native inspection view emit both the individual
// text blocks (preserving word boundaries) and one joined block per run of 2+
// text parts so tokens split across parts are still visible.
func TestNativeInspectionAdjacentTextRunJoined(t *testing.T) {
	png := base64.StdEncoding.EncodeToString([]byte{0x89, 'P', 'N', 'G', 0x0d, 0x0a, 0x1a, 0x0a})
	body := `{"systemInstruction":{"parts":[{"text":"AKIAIOSF"},{"text":"ODNN7EXAMPLE"}]},"contents":[{"role":"user","parts":[{"text":"AKIAIOSF"},{"text":"ODNN7EXAMPLE"},{"inlineData":{"mimeType":"image/png","data":"` + png + `"}},{"text":"ghp_1234567890"},{"text":"abcdefghijklmnopqrstuvwxyz"}]}]}`

	view, err := gemini.NativeInspectionRequest([]byte(body))
	if err != nil {
		t.Fatalf("NativeInspectionRequest: %v", err)
	}
	if len(view.Messages) != 2 {
		t.Fatalf("messages = %d, want 2", len(view.Messages))
	}

	var sysParts []map[string]any
	if err := json.Unmarshal(view.Messages[0].Content, &sysParts); err != nil {
		t.Fatalf("unmarshal system parts: %v", err)
	}
	if len(sysParts) != 3 || sysParts[2]["text"] != testAWSKey {
		t.Fatalf("system parts = %s, want 3 blocks ending with joined %q", view.Messages[0].Content, testAWSKey)
	}

	var userParts []map[string]any
	if err := json.Unmarshal(view.Messages[1].Content, &userParts); err != nil {
		t.Fatalf("unmarshal user parts: %v", err)
	}
	// Run 1 (2 text + 1 joined) + 1 image + Run 2 (2 text + 1 joined) = 7 blocks.
	if len(userParts) != 7 {
		t.Fatalf("user parts = %d (%s), want 7", len(userParts), view.Messages[1].Content)
	}
	if userParts[2]["text"] != testAWSKey {
		t.Errorf("first joined block = %v, want %q", userParts[2]["text"], testAWSKey)
	}
	if userParts[3]["type"] != "image_url" {
		t.Errorf("middle block = %v, want image_url", userParts[3])
	}
	if userParts[6]["text"] != "ghp_1234567890abcdefghijklmnopqrstuvwxyz" {
		t.Errorf("second joined block = %v, want joined github token", userParts[6]["text"])
	}
}

// ProtoJSON integer enums, unknown top-level fields, and charset-tagged
// inlineData are handled cleanly by NativeInspectionRequest.
func TestNativeInspectionProtoEnumsExtraFieldsAndCharsets(t *testing.T) {
	// UTF-16LE with BOM encoding of "key AKIAIOSFODNN7EXAMPLE".
	plain := "key " + testAWSKey
	utf16le := []byte{0xFF, 0xFE}
	for i := 0; i < len(plain); i++ {
		utf16le = append(utf16le, plain[i], 0x00)
	}
	utf16B64 := base64.StdEncoding.EncodeToString(utf16le)

	body := `{
		"contents": [
			{"role":"model","parts":[{"executableCode":{"language":1,"code":"print(1)"}}]},
			{"role":"user","parts":[
				{"codeExecutionResult":{"outcome":1,"output":"ok"}},
				{"inlineData":{"mimeType":"text/plain; charset=utf-16le","data":"` + utf16B64 + `"}}
			]}
		],
		"labels": {"owner": "` + testAWSKey + `"}
	}`

	view, err := gemini.NativeInspectionRequest([]byte(body))
	if err != nil {
		t.Fatalf("NativeInspectionRequest rejected integer enums/charset: %v", err)
	}
	all, _ := json.Marshal(view.Messages)
	if !strings.Contains(string(all), testAWSKey) {
		t.Errorf("UTF-16LE inlineData text not decoded into messages: %s", all)
	}
	if raw := string(view.Extra["gemini_extra_fields"]); !strings.Contains(raw, testAWSKey) {
		t.Errorf("view.Extra[gemini_extra_fields] = %q, want %q", raw, testAWSKey)
	}
}

func nativeInlineContent(t *testing.T, mime, data string) json.RawMessage {
	t.Helper()
	body := `{"contents":[{"role":"user","parts":[{"inlineData":{"mimeType":"` + mime + `","data":"` + data + `"}}]}]}`
	view, err := gemini.NativeInspectionRequest([]byte(body))
	if err != nil {
		t.Fatalf("NativeInspectionRequest: %v", err)
	}
	if len(view.Messages) != 1 {
		t.Fatalf("got %d messages, want one", len(view.Messages))
	}
	return view.Messages[0].Content
}

func TestNativeInlineTextAtAndAboveDecodeLimit(t *testing.T) {
	page := strings.Repeat("page", 1<<18) // Exactly 1 MiB.
	for _, tc := range []struct {
		name string
		enc  *base64.Encoding
	}{
		{"padded", base64.StdEncoding},
		{"unpadded", base64.RawStdEncoding},
	} {
		t.Run(tc.name, func(t *testing.T) {
			full := nativeInlineContent(t, "text/plain", tc.enc.EncodeToString([]byte(page)))
			if got := contentStr(t, full); got != page {
				t.Fatalf("at 1MiB: got %d bytes, want the complete %d-byte page", len(got), len(page))
			}

			// Text-bearing inlineData above 1 MiB remains decoded and inspectable.
			extended := page + "." + testAWSKey
			textOver1M := nativeInlineContent(t, "text/plain", tc.enc.EncodeToString([]byte(extended)))
			if got := contentStr(t, textOver1M); got != extended {
				t.Fatalf("text above 1MiB: got %d bytes, want complete %d bytes", len(got), len(extended))
			}

			// Non-text MIME above 1 MiB keeps the 1 MiB prefix plus fallback URL.
			data := tc.enc.EncodeToString([]byte(page + "."))
			partial := nativeInlineContent(t, "application/octet-stream", data)
			var parts []struct {
				Type     string `json:"type"`
				Text     string `json:"text"`
				ImageURL struct {
					URL string `json:"url"`
				} `json:"image_url"`
			}
			if err := json.Unmarshal(partial, &parts); err != nil {
				t.Fatalf("above non-text limit: expected multipart fallback: %v", err)
			}
			if len(parts) != 2 || parts[0].Type != "text" || parts[0].Text != page {
				t.Fatal("above non-text limit: expected the bounded printable prefix")
			}
			wantURL := "data:application/octet-stream;base64," + data
			if parts[1].Type != "image_url" || parts[1].ImageURL.URL != wantURL {
				t.Fatal("above non-text limit: expected the complete original inline data in the fallback")
			}
		})
	}
}

func TestNativeInlineTextControlBytesAndCharsetsStayInspectable(t *testing.T) {
	utf32le := []byte{0xFF, 0xFE, 0x00, 0x00}
	for _, r := range "key " + testAWSKey {
		utf32le = append(utf32le, byte(r), byte(r>>8), byte(r>>16), byte(r>>24))
	}
	utf16le := []byte{0xFF, 0xFE}
	for _, r := range "key " + testAWSKey {
		utf16le = append(utf16le, byte(r), byte(r>>8))
	}

	cases := []struct {
		name string
		mime string
		raw  []byte
	}{
		{"control_x01", "text/plain", []byte("prefix\x01" + testAWSKey)},
		{"control_x07", "text/plain", []byte("prefix\x07" + testAWSKey)},
		{"control_ansi_esc", "text/plain", []byte("\x1b[31m" + testAWSKey + "\x1b[0m")},
		{"windows_1252", "text/plain; charset=windows-1252", []byte("note " + testAWSKey)},
		{"utf32le", "text/plain; charset=utf-32le", utf32le},
		{"unlisted_charset", "text/plain; charset=x-custom-text", []byte("note " + testAWSKey)},
		{"non_text_mime_utf16le", "application/octet-stream; charset=utf-16le", utf16le},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			content := nativeInlineContent(t, tc.mime, base64.StdEncoding.EncodeToString(tc.raw))
			if !strings.Contains(string(content), testAWSKey) {
				t.Fatalf("inlineData (%s) text did not include %q: %s", tc.mime, testAWSKey, content)
			}
		})
	}
}

func TestNativeInspectionPreservesResidualSubfields(t *testing.T) {
	body := `{
		"contents": [
			{"role":"model","parts":[
				{"executableCode":{"language":"LANG_` + testAWSKey + `","code":"print(1)"}},
				{"thoughtSignature":"SIG_` + testAWSKey + `"},
				{"inlineData":{"mimeType":"image/png","data":"iVBORw0KGgo=","displayName":"DISP_` + testAWSKey + `"}}
			]},
			{"role":"user","parts":[
				{"codeExecutionResult":{"outcome":"OUT_` + testAWSKey + `","output":"ok"}}
			]}
		],
		"tools": [{
			"functionDeclarations": [{
				"name": "lookup",
				"description": "lookup item",
				"response": {"type": "OBJECT", "description": "RESP_` + testAWSKey + `"},
				"responseJsonSchema": {"type": "object", "description": "RJS_` + testAWSKey + `"}
			}]
		}],
		"generationConfig": {
			"responseMimeType": "text/plain; note=MIME_` + testAWSKey + `",
			"speechConfig": {"voice": "VOICE_` + testAWSKey + `"},
			"thinkingConfig": {"note": "THINK_` + testAWSKey + `"}
		},
		"toolConfig": {
			"functionCallingConfig": {"mode": "MODE_` + testAWSKey + `"},
			"retrievalConfig": {"note": "RET_` + testAWSKey + `"}
		}
	}`

	view, err := gemini.NativeInspectionRequest([]byte(body))
	if err != nil {
		t.Fatalf("NativeInspectionRequest: %v", err)
	}
	checks := map[string][]string{
		"gemini_function_declarations_extra": {"RESP_" + testAWSKey, "RJS_" + testAWSKey},
		"gemini_generation_config_extra":     {"MIME_" + testAWSKey, "VOICE_" + testAWSKey, "THINK_" + testAWSKey},
		"gemini_tool_config_extra":           {"MODE_" + testAWSKey, "RET_" + testAWSKey},
		"gemini_part_extras":                 {"LANG_" + testAWSKey, "SIG_" + testAWSKey, "DISP_" + testAWSKey, "OUT_" + testAWSKey},
	}
	for extraKey, wants := range checks {
		raw := string(view.Extra[extraKey])
		for _, want := range wants {
			if !strings.Contains(raw, want) {
				t.Errorf("view.Extra[%q] = %q, missing %q", extraKey, raw, want)
			}
		}
	}
	if strings.Contains(string(view.Extra["gemini_part_extras"]), "iVBORw0KGgo=") {
		t.Error("gemini_part_extras unexpectedly duplicated binary inlineData.data")
	}
}

func TestNativeInlineTextKeepsDistinctCharsetReadings(t *testing.T) {
	for _, tc := range []struct {
		charset string
		plain   string
		want    string
	}{
		{"utf-16", "blue", "blue\n\u6c62\u6575"},
		{"utf-16be", "blue", "blue\n\u626c\u7565"},
		{"latin-1", "café", "café\ncaf\u00c3\u00a9"},
		{"iso-8859-1", "coffee", "coffee"},
		{"utf-8", "coffee", "coffee"},
	} {
		t.Run(tc.charset, func(t *testing.T) {
			params := "charset=" + tc.charset
			data := base64.StdEncoding.EncodeToString([]byte(tc.plain))
			raw := nativeInlineContent(t, "text/plain; "+params, data)
			if got, want := contentStr(t, raw), params+"\n"+tc.want; got != want {
				t.Fatalf("inline text = %q, want %q", got, want)
			}
		})
	}
}

func TestNativeInspectionPreservesContentLevelFields(t *testing.T) {
	body := `{
		"systemInstruction": {"parts":[{"text":"be brief"}], "foo": "SYS_` + testAWSKey + `"},
		"contents": [
			{"role":"user","parts":[{"text":"hi"}],"foo":{"note":"CONTENT_` + testAWSKey + `"}},
			{"role":"ROLE_` + testAWSKey + `","parts":[{"text":"hello"}]},
			{"role":"model","parts":[{"text":"ok"}],"bar":"MODEL_` + testAWSKey + `"}
		]
	}`

	view, err := gemini.NativeInspectionRequest([]byte(body))
	if err != nil {
		t.Fatalf("NativeInspectionRequest: %v", err)
	}
	raw := string(view.Extra["gemini_content_extras"])
	for _, want := range []string{"SYS_" + testAWSKey, "CONTENT_" + testAWSKey, "ROLE_" + testAWSKey, "MODEL_" + testAWSKey} {
		if !strings.Contains(raw, want) {
			t.Errorf("view.Extra[%q] = %q, missing %q", "gemini_content_extras", raw, want)
		}
	}
	if strings.Contains(raw, `"user"`) || strings.Contains(raw, `"model"`) || strings.Contains(raw, "be brief") {
		t.Errorf("gemini_content_extras = %q; standard roles and projected parts should not be retained", raw)
	}

	clean := `{"systemInstruction":{"parts":[{"text":"be brief"}]},"contents":[{"role":"user","parts":[{"text":"hi"}]},{"role":"model","parts":[{"text":"ok"}]}]}`
	view, err = gemini.NativeInspectionRequest([]byte(clean))
	if err != nil {
		t.Fatalf("NativeInspectionRequest(clean): %v", err)
	}
	if raw, ok := view.Extra["gemini_content_extras"]; ok {
		t.Errorf("view.Extra[gemini_content_extras] = %q; want absent for a request without content-level residual fields", raw)
	}
}

// Google gets a Gemini client's own body. The view has the schema in another
// dialect, so what the rewriting leaves out or changes must be there as well.
func TestEveryFieldOfAnAnswerSchemaIsInspected(t *testing.T) {
	for _, field := range []string{
		`"type":"SECRET"`, `"format":"SECRET"`, `"title":"SECRET"`, `"description":"SECRET"`, `"nullable":"SECRET"`, `"enum":["SECRET"]`,
		`"type":"INTEGER","enum":["1","SECRET"]`, `"example":"SECRET"`, `"default":"SECRET"`, `"pattern":"SECRET"`, `"minItems":"SECRET"`,
		`"propertyOrdering":["SECRET"]`, `"property_ordering":["SECRET"]`, `"required":["SECRET"]`, `"properties":{"SECRET":{"type":"STRING"}}`,
		`"properties":{"a":{"type":"SECRET"}}`, `"properties":{"a":{"type":"OBJECT","propertyOrdering":["SECRET"]}}`,
		`"items":{"type":"SECRET"}`, `"anyOf":[{"type":"SECRET"}]`, `"any_of":[{"title":"SECRET"}]`, `"x-note":"SECRET"`, `"SECRET":null`,
	} {
		for _, place := range []string{"responseSchema", "response_schema", "responseJsonSchema"} {
			field := strings.ReplaceAll(field, "SECRET", testAWSKey)
			view, err := gemini.NativeInspectionRequest([]byte(`{"contents":[{"role":"user","parts":[{"text":"hi"}]}],"generationConfig":{"responseMimeType":"application/json","` + place + `":{` + field + `}}}`))
			if err != nil {
				t.Fatalf("%s: %v", field, err)
			}
			if !strings.Contains(string(mustMarshal(t, view)), testAWSKey) {
				t.Errorf("%s: %s is sent on and not in the view", place, field)
			}
		}
	}
}
