package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

type extractedMessage struct {
	role string
	name string
	text string
}

func decodeExtractedMessages(t *testing.T, req *models.ChatCompletionRequest) []extractedMessage {
	t.Helper()
	got := make([]extractedMessage, 0, len(req.Messages))
	for _, m := range req.Messages {
		var text string
		if err := json.Unmarshal(m.Content, &text); err != nil {
			t.Fatalf("message content %s is not a JSON string: %v", m.Content, err)
		}
		got = append(got, extractedMessage{role: m.Role, name: m.Name, text: text})
	}
	return got
}

func assertExtractedMessages(t *testing.T, inputJSON string, want []extractedMessage) {
	t.Helper()
	for _, mode := range []struct {
		name string
		fn   func(*models.ResponsesRequest) *models.ChatCompletionRequest
	}{
		{"legacy", responsesGuardrailRequest},
		{"selected", selectedResponsesGuardrailRequest},
	} {
		t.Run(mode.name, func(t *testing.T) {
			req := &models.ResponsesRequest{
				Model: "gpt-5.5",
				Input: json.RawMessage(inputJSON),
			}
			got := decodeExtractedMessages(t, mode.fn(req))
			if len(got) != len(want) {
				t.Fatalf("got %d messages %+v, want %d %+v", len(got), got, len(want), want)
			}
			for i := range want {
				if got[i] != want[i] {
					t.Fatalf("message[%d] = %+v, want %+v", i, got[i], want[i])
				}
			}
		})
	}
}

func TestResponsesNamedItemsKeepContent(t *testing.T) {
	for _, kind := range []string{
		"custom_tool_call", "custom_tool_call_output",
		"local_shell_call", "local_shell_call_output",
		"shell_call", "shell_call_output", "apply_patch_call_output",
		"mcp_call", "mcp_call_output", "mcp_approval_request",
		"mcp_approval_response", "mcp_list_tools", "code_interpreter_call",
	} {
		t.Run(kind, func(t *testing.T) {
			input := fmt.Sprintf(`[
				{"type":%q,"role":"developer","content":[{"type":"input_text","text":"metric units"}]},
				{"type":%q,"content":"daily summary"}
			]`, kind, kind)
			assertExtractedMessages(t, input, []extractedMessage{
				{role: "developer", text: "metric units"},
				{role: "user", text: "daily summary"},
			})
		})
	}
}

func TestResponsesToolTextAndItemContentStaySeparate(t *testing.T) {
	assertExtractedMessages(t, `[
		{"type":"mcp_call","name":"forecast","arguments":"Paris","output":"sunny","content":"weekend"},
		{"type":"custom_tool_call_output","output":"18 degrees","role":"assistant","content":"Celsius"}
	]`, []extractedMessage{
		{role: "assistant", text: "Paris"},
		{role: "tool", name: "forecast", text: "sunny"},
		{role: "user", text: "weekend"},
		{role: "tool", text: "18 degrees"},
		{role: "assistant", text: "Celsius"},
	})
}

func TestResponsesStructuredToolOutputStringLeaves(t *testing.T) {
	assertExtractedMessages(t, `[
		{"type":"custom_tool_call_output","output":{
			"rows":[{"caption":"Lake","data":{"label":"North"}},{"caption":"Forest"}],
			"details":{"type":"itinerary","duration":2,"available":true},
			"media":{"type":"image","data":"iVBORw0KGgo=","mimeType":"image/png","caption":"Map"},
			"attachments":[{"file_data":"iVBORw0KGgo=","title":"Guide"}]
		}},
		{"type":"mcp_call_output","output":[[[[[[[["deep note"]]]]]]]]}
	]`, []extractedMessage{
		{role: "tool", text: "Guide\nitinerary\nMap\nLake\nNorth\nForest"},
		{role: "tool", text: "deep note"},
	})
}

func TestResponsesMCPListIncludesToolNamesAndInputSchema(t *testing.T) {
	assertExtractedMessages(t, `[
		{"type":"mcp_list_tools","tools":[
			{"name":"forecast","description":"Daily weather","input_schema":{
				"type":"object","properties":{"city":{"type":"string","description":"City name"}},
				"required":["city"]
			}},
			{"name":"units","input_schema":{"enum":["metric","imperial"]}}
		]}
	]`, []extractedMessage{
		{role: "tool", text: "forecast\nDaily weather\nCity name\nstring\ncity\nobject\nunits\nmetric\nimperial"},
	})
}

func TestResponsesGuardrailRequestExtractsCustomToolOutputs(t *testing.T) {
	t.Run("string output", func(t *testing.T) {
		assertExtractedMessages(t, `[
			{"type":"custom_tool_call","call_id":"call_1","name":"sql","input":"SELECT 1"},
			{"type":"custom_tool_call_output","call_id":"call_1","output":"custom tool payload"}
		]`, []extractedMessage{
			{role: "assistant", text: "SELECT 1"},
			{role: "tool", text: "custom tool payload"},
		})
	})

	t.Run("content parts output ignores image payload", func(t *testing.T) {
		assertExtractedMessages(t, `[
			{"type":"custom_tool_call_output","call_id":"call_2","role":"system","output":[
				{"type":"input_text","text":"first part"},
				{"type":"input_image","image_url":"data:image/png;base64,iVBORw0KGgo="},
				{"type":"input_text","text":"second part"}
			]}
		]`, []extractedMessage{
			{role: "tool", text: "first part\nsecond part"},
		})
	})
}

func TestResponsesGuardrailRequestExtractsMCPOutputs(t *testing.T) {
	t.Run("arguments and string output", func(t *testing.T) {
		assertExtractedMessages(t, `[
			{"type":"mcp_call","id":"mcp_1","server_label":"docs","name":"search_docs","arguments":"{\"q\":\"auth\"}","output":"mcp document body","error":null}
		]`, []extractedMessage{
			{role: "assistant", text: `{"q":"auth"}`},
			{role: "tool", name: "search_docs", text: "mcp document body"},
		})
	})

	t.Run("structured output content ignores image data", func(t *testing.T) {
		assertExtractedMessages(t, `[
			{"type":"mcp_call","id":"mcp_2","name":"read_file","output":{"content":[
				{"type":"text","text":"mcp structured line"},
				{"type":"image","data":"iVBORw0KGgo=","mimeType":"image/png"}
			]}}
		]`, []extractedMessage{
			{role: "tool", name: "read_file", text: "mcp structured line"},
		})
	})

	t.Run("string and structured error", func(t *testing.T) {
		assertExtractedMessages(t, `[
			{"type":"mcp_call","id":"mcp_3","name":"fetch","output":null,"error":"mcp error text"},
			{"type":"mcp_call","id":"mcp_4","name":"fetch","error":{"type":"mcp_tool_error","message":"structured mcp error"}}
		]`, []extractedMessage{
			{role: "tool", name: "fetch", text: "mcp error text"},
			{role: "tool", name: "fetch", text: "structured mcp error"},
		})
	})

	t.Run("mcp_call_output and ancillary mcp items", func(t *testing.T) {
		assertExtractedMessages(t, `[
			{"type":"mcp_call_output","call_id":"mc_1","name":"lookup","output":"explicit mcp output"},
			{"type":"mcp_list_tools","server_label":"docs","tools":[{"name":"read","description":"tool description text"}],"error":"list warning"},
			{"type":"mcp_approval_request","name":"delete","arguments":"{\"id\":1}"},
			{"type":"mcp_approval_response","approval_request_id":"req_1","approve":true,"reason":"approved note"}
		]`, []extractedMessage{
			{role: "tool", name: "lookup", text: "explicit mcp output"},
			{role: "tool", text: "read\ntool description text\nlist warning"},
			{role: "assistant", text: `{"id":1}`},
			{role: "user", text: "approved note"},
		})
	})
}

func TestResponsesGuardrailRequestExtractsShellOutputs(t *testing.T) {
	t.Run("local_shell_call and local_shell_call_output string", func(t *testing.T) {
		assertExtractedMessages(t, `[
			{"type":"local_shell_call","call_id":"sh_1","action":{"type":"exec","command":["cat","README.md"]}},
			{"type":"local_shell_call_output","call_id":"sh_1","output":"{\"output\":\"shell stdout\",\"metadata\":{\"exit_code\":0}}"}
		]`, []extractedMessage{
			{role: "assistant", text: "cat README.md"},
			{role: "tool", text: `{"output":"shell stdout","metadata":{"exit_code":0}}`},
		})
	})

	t.Run("local_shell_call_output object", func(t *testing.T) {
		assertExtractedMessages(t, `[
			{"type":"local_shell_call_output","call_id":"sh_2","output":{"stdout":"local out","stderr":"local err"}}
		]`, []extractedMessage{
			{role: "tool", text: "local out\nlocal err"},
		})
	})

	t.Run("shell_call and shell_call_output chunks", func(t *testing.T) {
		assertExtractedMessages(t, `[
			{"type":"shell_call","call_id":"sh_3","action":{"commands":["ls -la","cat .env"]}},
			{"type":"shell_call_output","call_id":"sh_3","output":[
				{"stdout":"chunk1 out","stderr":"chunk1 err","outcome":{"type":"exit","exit_code":0}},
				{"stdout":"","stderr":"chunk2 err","outcome":{"type":"exit","exit_code":1}}
			]}
		]`, []extractedMessage{
			{role: "assistant", text: "ls -la\ncat .env"},
			{role: "tool", text: "chunk1 out\nchunk1 err\nchunk2 err"},
		})
	})

	t.Run("empty shell_call_output chunk emits no message", func(t *testing.T) {
		assertExtractedMessages(t, `[
			{"type":"shell_call_output","call_id":"sh_4","output":[
				{"stdout":"","stderr":"","outcome":{"type":"exit","exit_code":0}}
			]}
		]`, []extractedMessage{})
	})

	t.Run("apply_patch_call_output and code_interpreter_call", func(t *testing.T) {
		assertExtractedMessages(t, `[
			{"type":"apply_patch_call_output","call_id":"ap_1","status":"completed","output":"applied patch"},
			{"type":"code_interpreter_call","id":"ci_1","code":"print(42)","outputs":[{"type":"logs","logs":"42"}]}
		]`, []extractedMessage{
			{role: "tool", text: "applied patch"},
			{role: "assistant", text: "print(42)"},
			{role: "tool", text: "42"},
		})
	})
}

func TestResponsesGuardrailRequestMalformedSiblingItemDoesNotDropOutputs(t *testing.T) {
	assertExtractedMessages(t, `[
		{"type":123,"content":"ignored"},
		{"type":"function_call","arguments":{"nested":"arg"}},
		{"type":"custom_tool_call_output","call_id":"c1","role":123,"name":{},"output":"still extracted"},
		{"type":"shell_call_output","call_id":"s1","name":{},"output":[{"stdout":"shell survives"}]},
		{"type":"mcp_call","id":"m1","name":123,"output":"mcp survives"},
		{"type":"mcp_list_tools","tools":[{"description":123},{"description":"sibling description"}]},
		{"type":"shell_call","action":{"command":123,"commands":[456,"cat .env"]}}
	]`, []extractedMessage{
		{role: "assistant", text: `{"nested":"arg"}`},
		{role: "tool", text: "still extracted"},
		{role: "tool", text: "shell survives"},
		{role: "tool", text: "mcp survives"},
		{role: "tool", text: "sibling description"},
		{role: "assistant", text: "cat .env"},
	})
}

func TestResponsesPreStageGuardrailBlocksToolMCPAndShellOutputs(t *testing.T) {
	cases := []struct {
		name      string
		inputTmpl string
	}{
		{
			name:      "custom_tool_call_output string",
			inputTmpl: `[{"type":"custom_tool_call_output","call_id":"c1","output":%q}]`,
		},
		{
			name:      "custom_tool_call_output parts",
			inputTmpl: `[{"type":"custom_tool_call_output","call_id":"c2","output":[{"type":"input_text","text":%q}]}]`,
		},
		{
			name:      "mcp_call output",
			inputTmpl: `[{"type":"mcp_call","id":"m1","server_label":"docs","name":"fetch","arguments":"{}","output":%q}]`,
		},
		{
			name:      "mcp_call structured output",
			inputTmpl: `[{"type":"mcp_call","id":"m1b","server_label":"docs","name":"fetch","output":{"content":[{"type":"text","text":%q}]}}]`,
		},
		{
			name:      "mcp_call error",
			inputTmpl: `[{"type":"mcp_call","id":"m2","server_label":"docs","name":"fetch","arguments":"{}","output":null,"error":%q}]`,
		},
		{
			name:      "local_shell_call_output string",
			inputTmpl: `[{"type":"local_shell_call_output","call_id":"s1","output":%q}]`,
		},
		{
			name:      "shell_call_output stdout",
			inputTmpl: `[{"type":"shell_call_output","call_id":"s2","output":[{"stdout":%q,"stderr":"","outcome":{"type":"exit","exit_code":0}}]}]`,
		},
		{
			name:      "shell_call_output stderr",
			inputTmpl: `[{"type":"shell_call_output","call_id":"s3","output":[{"stdout":"","stderr":%q,"outcome":{"type":"exit","exit_code":1}}]}]`,
		},
	}

	for _, tc := range cases {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%v", tc.name, stream), func(t *testing.T) {
				up := &dialectUpstream{reply: "ok"}
				upSrv := httptest.NewServer(up)
				defer upSrv.Close()
				srv := guardrailServer(t, upSrv, "pre")

				send := func(payload string) *httptest.ResponseRecorder {
					body := fmt.Sprintf(`{"model":"gpt-5.5","stream":%v,"input":%s}`, stream, fmt.Sprintf(tc.inputTmpl, payload))
					req := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(body))
					req.Header.Set("Content-Type", "application/json")
					w := httptest.NewRecorder()
					srv.httpServer.Handler.ServeHTTP(w, req)
					return w
				}

				blocked := send("tool returned " + awsKey)
				if blocked.Code != http.StatusForbidden || up.served() != 0 {
					t.Fatalf("blocked request: status %d, upstream calls %d; want 403 and 0: %s", blocked.Code, up.served(), blocked.Body.String())
				}

				clean := send("tool returned ok")
				if clean.Code != http.StatusOK || up.served() != 1 {
					t.Fatalf("clean request: status %d, upstream calls %d; want 200 and 1: %s", clean.Code, up.served(), clean.Body.String())
				}
			})
		}
	}
}

func TestResponsesStructuredToolOutputPreservesTextInMediaNamedFields(t *testing.T) {
	assertExtractedMessages(t, `[
		{"type":"custom_tool_call_output","output":{
			"image_url":"https://example.com/resource?token=note-1",
			"file_data":"plain file text",
			"b64_json":"plain json text",
			"image_base64":"plain image text",
			"audio_base64":"plain audio text",
			"media":{"type":"image","data":"non-binary data text","mimeType":"image/png"},
			"real_media":{"type":"image","data":"iVBORw0KGgo=","mimeType":"image/png","caption":"keep-caption"}
		}}
	]`, []extractedMessage{
		{
			role: "tool",
			text: strings.Join([]string{
				"plain audio text",
				"plain json text",
				"plain file text",
				"plain image text",
				"https://example.com/resource?token=note-1",
				"non-binary data text",
				"image/png",
				"image",
				"keep-caption",
			}, "\n"),
		},
	})
}

func TestResponsesGuardrailRequestExtractsShellEnvAndApplyPatchCall(t *testing.T) {
	assertExtractedMessages(t, `[
		{"type":"local_shell_call","call_id":"sh_env","action":{
			"type":"exec",
			"command":["env"],
			"working_directory":"/srv/app",
			"user":"runner",
			"env":{"APP_TOKEN":"sample-token","REGION":"us-east"}
		}},
		{"type":"apply_patch_call","call_id":"ap_call","operation":{
			"type":"update_file",
			"path":"config.yaml",
			"diff":"+api_key: sample-value"
		}}
	]`, []extractedMessage{
		{role: "assistant", text: "env\n/srv/app\nrunner\nAPP_TOKEN=sample-token\nREGION=us-east"},
		{role: "assistant", text: "config.yaml\n+api_key: sample-value"},
	})
}

func TestResponsesPreStageGuardrailBlocksTextInMediaNamedFields(t *testing.T) {
	cases := []struct {
		name      string
		inputTmpl string
	}{
		{
			name:      "file_data plain token",
			inputTmpl: `[{"type":"custom_tool_call_output","call_id":"m1","output":{"file_data":%q}}]`,
		},
		{
			name:      "image_url plain token",
			inputTmpl: `[{"type":"custom_tool_call_output","call_id":"m2","output":{"image_url":%q}}]`,
		},
		{
			name:      "b64_json plain token",
			inputTmpl: `[{"type":"custom_tool_call_output","call_id":"m3","output":{"b64_json":%q}}]`,
		},
		{
			name:      "image_base64 plain token",
			inputTmpl: `[{"type":"custom_tool_call_output","call_id":"m4","output":{"image_base64":%q}}]`,
		},
		{
			name:      "audio_base64 plain token",
			inputTmpl: `[{"type":"custom_tool_call_output","call_id":"m5","output":{"audio_base64":%q}}]`,
		},
		{
			name:      "typed image data plain token",
			inputTmpl: `[{"type":"custom_tool_call_output","call_id":"m6","output":{"type":"image","mimeType":"image/png","data":%q}}]`,
		},
		{
			name:      "local_shell_call env token",
			inputTmpl: `[{"type":"local_shell_call","call_id":"m7","action":{"command":["echo","ok"],"env":{"AWS_KEY":%q}}}]`,
		},
		{
			name:      "apply_patch_call diff token",
			inputTmpl: `[{"type":"apply_patch_call","call_id":"m8","operation":{"type":"update_file","path":"a.txt","diff":%q}}]`,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			up := &dialectUpstream{reply: "ok"}
			upSrv := httptest.NewServer(up)
			defer upSrv.Close()
			srv := guardrailServer(t, upSrv, "pre")

			body := fmt.Sprintf(`{"model":"gpt-5.5","input":%s}`, fmt.Sprintf(tc.inputTmpl, awsKey))
			req := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(body))
			req.Header.Set("Content-Type", "application/json")
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)
			if w.Code != http.StatusForbidden || up.served() != 0 {
				t.Fatalf("blocked request: status %d, upstream calls %d; want 403 and 0: %s", w.Code, up.served(), w.Body.String())
			}
		})
	}
}
