package accountpool

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// codexCaptureServer answers like the ChatGPT Codex backend and records the
// last request body it received.
func codexCaptureServer(t *testing.T, calls *atomic.Int32, body *[]byte) *httptest.Server {
	t.Helper()
	return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		b, err := io.ReadAll(r.Body)
		if err != nil {
			http.Error(w, "bad body", http.StatusBadRequest)
			return
		}
		*body = b
		w.Header().Set("Content-Type", "text/event-stream")
		for _, ev := range []string{
			`{"type":"response.created","response":{"id":"resp_1","model":"gpt-5.3-codex"}}`,
			`{"type":"response.output_text.delta","delta":"{}"}`,
			`{"type":"response.completed","response":{"id":"resp_1","model":"gpt-5.3-codex","usage":{"input_tokens":3,"output_tokens":1,"total_tokens":4}}}`,
		} {
			_, _ = w.Write([]byte("data: " + ev + "\n\n"))
		}
	}))
}

func codexChatRequest(t *testing.T, raw string) *models.ChatCompletionRequest {
	t.Helper()
	var req models.ChatCompletionRequest
	if err := json.Unmarshal([]byte(raw), &req); err != nil {
		t.Fatalf("unmarshal chat request: %v", err)
	}
	return &req
}

func jsonPath(t *testing.T, doc map[string]any, path string) (any, bool) {
	t.Helper()
	var cur any = doc
	for _, key := range strings.Split(path, ".") {
		switch node := cur.(type) {
		case map[string]any:
			v, ok := node[key]
			if !ok {
				return nil, false
			}
			cur = v
		case []any:
			idx, err := strconv.Atoi(key)
			if err != nil || idx < 0 || idx >= len(node) {
				return nil, false
			}
			cur = node[idx]
		default:
			return nil, false
		}
	}
	return cur, true
}

func TestCodexUpstream_OutboundBodyMapsChatFields(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	defer allowInsecureLoopbackForTest.Store(false)

	cases := []struct {
		name   string
		req    string
		want   map[string]any // dotted path -> expected JSON value
		absent []string       // dotted paths that must not be sent
	}{
		{
			name: "image_url object becomes input_image",
			req:  `{"model":"gpt-5.3-codex","messages":[{"role":"user","content":[{"type":"text","text":"Describe this image"},{"type":"image_url","image_url":{"url":"https://example.com/pic.png","detail":"high"}}]}]}`,
			want: map[string]any{
				"input.0.content.0.type":      "input_text",
				"input.0.content.0.text":      "Describe this image",
				"input.0.content.1.type":      "input_image",
				"input.0.content.1.image_url": "https://example.com/pic.png",
				"input.0.content.1.detail":    "high",
			},
		},
		{
			name: "image_url string becomes input_image",
			req:  `{"model":"gpt-5.3-codex","messages":[{"role":"user","content":[{"type":"image_url","image_url":"data:image/png;base64,AAAA"}]}]}`,
			want: map[string]any{
				"input.0.content.0.type":      "input_image",
				"input.0.content.0.image_url": "data:image/png;base64,AAAA",
			},
		},
		{
			name: "response_format json_object maps to text.format",
			req:  `{"model":"gpt-5.3-codex","response_format":{"type":"json_object"},"messages":[{"role":"user","content":"hi"}]}`,
			want: map[string]any{"text.format.type": "json_object"},
		},
		{
			name: "response_format json_schema maps to text.format",
			req:  `{"model":"gpt-5.3-codex","response_format":{"type":"json_schema","json_schema":{"name":"answer","strict":true,"schema":{"type":"object","properties":{"ok":{"type":"boolean"}}}}},"messages":[{"role":"user","content":"hi"}]}`,
			want: map[string]any{
				"text.format.type":        "json_schema",
				"text.format.name":        "answer",
				"text.format.strict":      true,
				"text.format.schema.type": "object",
			},
		},
		{
			name:   "an output token limit is left out, not refused",
			req:    `{"model":"gpt-5.3-codex","max_tokens":20,"max_completion_tokens":300,"messages":[{"role":"user","content":"hi"}]}`,
			want:   map[string]any{"input.0.content.0.text": "hi"},
			absent: []string{"max_output_tokens", "max_tokens", "max_completion_tokens"},
		},
		{
			name: "reasoning_effort maps to reasoning.effort",
			req:  `{"model":"gpt-5.3-codex","reasoning_effort":"high","messages":[{"role":"user","content":"hi"}]}`,
			want: map[string]any{"reasoning.effort": "high"},
		},
		{
			name: "reasoning object maps to reasoning.effort",
			req:  `{"model":"gpt-5.3-codex","reasoning":{"effort":"low"},"messages":[{"role":"user","content":"hi"}]}`,
			want: map[string]any{"reasoning.effort": "low"},
		},
		{
			name:   "temperature 1 is not sent",
			req:    `{"model":"gpt-5.3-codex","temperature":1,"messages":[{"role":"user","content":"hi"}]}`,
			want:   map[string]any{"model": "gpt-5.3-codex"},
			absent: []string{"temperature"},
		},
		{
			name:   "temperature 0 is left out, not refused",
			req:    `{"model":"gpt-5.3-codex","temperature":0,"messages":[{"role":"user","content":"hi"}]}`,
			want:   map[string]any{"input.0.content.0.text": "hi"},
			absent: []string{"temperature"},
		},
		{
			name:   "temperature 0.7 is left out, not refused",
			req:    `{"model":"gpt-5.3-codex","temperature":0.7,"messages":[{"role":"user","content":"hi"}]}`,
			want:   map[string]any{"input.0.content.0.text": "hi"},
			absent: []string{"temperature"},
		},
		{
			name:   "audio output is left out",
			req:    `{"model":"gpt-5.3-codex","modalities":["text","audio"],"audio":{"voice":"alloy","format":"wav"},"messages":[{"role":"user","content":"hi"}]}`,
			want:   map[string]any{"input.0.content.0.text": "hi"},
			absent: []string{"audio", "modalities"},
		},
		{
			name: "file and audio parts are skipped, text and images are kept",
			req:  `{"model":"gpt-5.3-codex","messages":[{"role":"user","content":[{"type":"file","file":{"filename":"a.pdf","file_data":"AAAA"}},{"type":"text","text":"Summarize"},{"type":"input_audio","input_audio":{"data":"abc","format":"wav"}},{"type":"image_url","image_url":{"url":"https://example.com/pic.png"}}]}]}`,
			want: map[string]any{
				"input.0.content.0.type": "input_text",
				"input.0.content.0.text": "Summarize",
				"input.0.content.1.type": "input_image",
			},
			absent: []string{"input.0.content.2"},
		},
		{
			name: "text of an unknown part type is kept",
			req:  `{"model":"gpt-5.3-codex","messages":[{"role":"user","content":[{"type":"output_text","text":"earlier answer"}]}]}`,
			want: map[string]any{
				"input.0.content.0.type": "input_text",
				"input.0.content.0.text": "earlier answer",
			},
		},
		{
			name: "a message with only an audio part is sent with empty text",
			req:  `{"model":"gpt-5.3-codex","messages":[{"role":"user","content":[{"type":"input_audio","input_audio":{"data":"abc","format":"wav"}}]}]}`,
			want: map[string]any{
				"input.0.content.0.type": "input_text",
				"input.0.content.0.text": "",
			},
			absent: []string{"input.0.content.1"},
		},
		{
			name: "audio part in an assistant message is skipped",
			req:  `{"model":"gpt-5.3-codex","messages":[{"role":"user","content":"hi"},{"role":"assistant","content":[{"type":"input_audio","input_audio":{"data":"abc","format":"wav"}},{"type":"text","text":"hello"}]}]}`,
			want: map[string]any{
				"input.1.role":           "assistant",
				"input.1.content.0.text": "hello",
			},
			absent: []string{"input.1.content.1"},
		},
		{
			name:   "unknown response_format type is left out",
			req:    `{"model":"gpt-5.3-codex","response_format":{"type":"grammar"},"messages":[{"role":"user","content":"hi"}]}`,
			want:   map[string]any{"input.0.content.0.text": "hi"},
			absent: []string{"text", "response_format"},
		},
		{
			name: "system prompt becomes instructions; provider prefix stripped",
			req:  `{"model":"openai/gpt-5.3-codex","messages":[{"role":"system","content":"Be terse."},{"role":"user","content":"hi"}]}`,
			want: map[string]any{"model": "gpt-5.3-codex", "instructions": "Be terse."},
		},
		{
			name:   "plain request sends no optional fields",
			req:    `{"model":"gpt-5.3-codex","messages":[{"role":"user","content":"hi"}]}`,
			want:   map[string]any{"input.0.content.0.text": "hi", "store": false, "stream": true},
			absent: []string{"max_output_tokens", "text", "reasoning", "temperature"},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var calls atomic.Int32
			var body []byte
			srv := codexCaptureServer(t, &calls, &body)
			defer srv.Close()
			provider := NewCodexUpstreamProvider("tok", "acct", srv.URL, srv.Client())

			if _, err := provider.ChatCompletion(context.Background(), codexChatRequest(t, tc.req)); err != nil {
				t.Fatalf("ChatCompletion: %v", err)
			}
			if calls.Load() != 1 {
				t.Fatalf("upstream calls = %d, want 1", calls.Load())
			}
			var sent map[string]any
			if err := json.Unmarshal(body, &sent); err != nil {
				t.Fatalf("decode sent body: %v (%s)", err, body)
			}
			for path, want := range tc.want {
				got, ok := jsonPath(t, sent, path)
				if !ok {
					t.Errorf("sent body has no %s: %s", path, body)
					continue
				}
				if !reflect.DeepEqual(got, want) {
					t.Errorf("sent %s = %#v, want %#v", path, got, want)
				}
			}
			for _, path := range tc.absent {
				if got, ok := jsonPath(t, sent, path); ok {
					t.Errorf("sent body has %s = %#v, want it absent", path, got)
				}
			}
		})
	}
}

func TestCodexUpstream_RefusesMalformedRequestsWithoutCallingUpstream(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	defer allowInsecureLoopbackForTest.Store(false)

	cases := []struct {
		name     string
		req      string
		wantCode string
	}{
		{
			name:     "missing model",
			req:      `{"model":"  ","messages":[{"role":"user","content":"hi"}]}`,
			wantCode: "missing_model",
		},
		{
			name:     "json_schema without a schema",
			req:      `{"model":"gpt-5.3-codex","response_format":{"type":"json_schema","json_schema":{"name":"answer"}},"messages":[{"role":"user","content":"hi"}]}`,
			wantCode: "invalid_response_format",
		},
		{
			name:     "image part without a url",
			req:      `{"model":"gpt-5.3-codex","messages":[{"role":"user","content":[{"type":"image_url","image_url":{"url":""}}]}]}`,
			wantCode: "invalid_image_url",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var calls atomic.Int32
			var body []byte
			srv := codexCaptureServer(t, &calls, &body)
			defer srv.Close()
			provider := NewCodexUpstreamProvider("tok", "acct", srv.URL, srv.Client())

			_, err := provider.ChatCompletion(context.Background(), codexChatRequest(t, tc.req))
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) {
				t.Fatalf("err = %T %v, want *models.APIError", err, err)
			}
			if apiErr.Status != http.StatusBadRequest || apiErr.Code != tc.wantCode {
				t.Fatalf("APIError = (%d, %q), want (400, %q)", apiErr.Status, apiErr.Code, tc.wantCode)
			}
			if calls.Load() != 0 {
				t.Fatalf("upstream calls = %d, want 0 for a refused request", calls.Load())
			}
		})
	}
}

func TestCodexUpstream_IncompleteReplyEndsWithLengthAndKeepsUsage(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	defer allowInsecureLoopbackForTest.Store(false)

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		for _, ev := range []string{
			`{"type":"response.created","response":{"id":"resp_2","model":"gpt-5.3-codex"}}`,
			`{"type":"response.output_text.delta","delta":"The image shows"}`,
			`{"type":"response.incomplete","response":{"id":"resp_2","model":"gpt-5.3-codex","incomplete_details":{"reason":"max_output_tokens"},"usage":{"input_tokens":50,"output_tokens":20,"total_tokens":70}}}`,
		} {
			_, _ = w.Write([]byte("data: " + ev + "\n\n"))
		}
	}))
	defer srv.Close()
	provider := NewCodexUpstreamProvider("tok", "acct", srv.URL, srv.Client())
	raw := `{"model":"gpt-5.3-codex","max_tokens":20,"messages":[{"role":"user","content":"Describe this image"}]}`

	resp, err := provider.ChatCompletion(context.Background(), codexChatRequest(t, raw))
	if err != nil {
		t.Fatalf("ChatCompletion: %v", err)
	}
	if len(resp.Choices) != 1 || resp.Choices[0].FinishReason != "length" {
		t.Fatalf("choices = %+v, want one choice with finish_reason length", resp.Choices)
	}
	if resp.Usage == nil || resp.Usage.CompletionTokens != 20 || resp.Usage.PromptTokens != 50 {
		t.Fatalf("usage = %+v, want prompt 50 / completion 20", resp.Usage)
	}

	chunks, errs := provider.StreamChatCompletion(context.Background(), codexChatRequest(t, raw))
	var finish string
	var streamUsage *models.Usage
	for c := range chunks {
		for _, ch := range c.Choices {
			if ch.FinishReason != nil {
				finish = *ch.FinishReason
			}
		}
		if c.Usage != nil {
			streamUsage = c.Usage
		}
	}
	if err := <-errs; err != nil {
		t.Fatalf("StreamChatCompletion: %v", err)
	}
	if finish != "length" {
		t.Fatalf("stream finish_reason = %q, want length", finish)
	}
	if streamUsage == nil || streamUsage.CompletionTokens != 20 {
		t.Fatalf("stream usage = %+v, want completion 20", streamUsage)
	}
}

func TestCodexUpstream_EarlyStreamEOFDoesNotReturnStop(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	defer allowInsecureLoopbackForTest.Store(false)

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		for _, ev := range []string{
			`{"type":"response.created","response":{"id":"resp_eof","model":"gpt-5.3-codex"}}`,
			`{"type":"response.output_text.delta","delta":"partial answer"}`,
		} {
			_, _ = w.Write([]byte("data: " + ev + "\n\n"))
		}
	}))
	defer srv.Close()

	provider := NewCodexUpstreamProvider("tok", "acct", srv.URL, srv.Client())
	raw := `{"model":"gpt-5.3-codex","messages":[{"role":"user","content":"Hello"}]}`

	resp, err := provider.ChatCompletion(context.Background(), codexChatRequest(t, raw))
	if err != nil {
		t.Fatalf("ChatCompletion: %v", err)
	}
	if len(resp.Choices) != 1 || resp.Choices[0].FinishReason == "stop" || resp.Choices[0].FinishReason != "" {
		t.Fatalf("choices = %+v, want empty finish_reason (not stop) on early EOF", resp.Choices)
	}
}

// A custom tool is left out, as before, and the answer names it.
func TestACustomToolOfAnAccountIsLeftOutAndNamed(t *testing.T) {
	req := &models.ChatCompletionRequest{}
	if err := json.Unmarshal([]byte(`{"model":"gpt-5.3-codex","tools":[{"type":"function","function":{"name":"lookup"}},{"type":"custom","custom":{"name":"run_code"}}],"messages":[{"role":"user","content":"hi"}]}`), req); err != nil {
		t.Fatal(err)
	}
	out, err := TranslateChatToCodexResponses(req)
	if sent, _ := json.Marshal(out); err != nil || strings.Contains(string(sent), "run_code") || !strings.Contains(string(sent), "lookup") {
		t.Errorf("%v, sent %s", err, sent)
	}
	if route, drops := (&CodexUpstreamProvider{}).ChatRouteDrops(req); route != models.RouteAccount || !slices.Equal(drops, []string{"custom_tools"}) {
		t.Errorf("%s leaves out %q", route, drops)
	}
}

// A call of one in the history goes out with its name and its text, and its result as the
// result of such a call: beside function calls, whole and as a stream.
func TestACustomCallInTheHistoryReachesAnAccount(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	defer allowInsecureLoopbackForTest.Store(false)

	const history = `{"model":"gpt-5.3-codex","messages":[{"role":"user","content":"hi"},
		{"role":"assistant","tool_calls":[
			{"id":"c1","type":"custom","custom":{"name":"run_code","input":"print(\"a\")\n"}},
			{"id":"c2","type":"function","function":{"name":"lookup","arguments":"{\"q\":1}"}},
			{"id":"c3","type":"custom","custom":{"name":"run_code","input":""}}]},
		{"role":"tool","tool_call_id":"c3","content":""},
		{"role":"tool","tool_call_id":"c2","content":"found"},
		{"role":"tool","tool_call_id":"c1","content":"a"},
		{"role":"assistant","tool_calls":[{"id":"c1","type":"function","function":{"name":"lookup","arguments":"{}"}}]},
		{"role":"tool","tool_call_id":"c1","content":"again"}]}`
	want := []any{
		map[string]any{"type": "message", "role": "user", "content": []any{map[string]any{"type": "input_text", "text": "hi"}}},
		map[string]any{"type": "custom_tool_call", "call_id": "c1", "name": "run_code", "input": "print(\"a\")\n"},
		map[string]any{"type": "function_call", "call_id": "c2", "name": "lookup", "arguments": `{"q":1}`},
		map[string]any{"type": "custom_tool_call", "call_id": "c3", "name": "run_code", "input": ""},
		map[string]any{"type": "custom_tool_call_output", "call_id": "c3", "output": ""},
		map[string]any{"type": "function_call_output", "call_id": "c2", "output": "found"},
		map[string]any{"type": "custom_tool_call_output", "call_id": "c1", "output": "a"},
		map[string]any{"type": "function_call", "call_id": "c1", "name": "lookup", "arguments": "{}"}, // the id again, for a function
		map[string]any{"type": "function_call_output", "call_id": "c1", "output": "again"},
	}
	for _, stream := range []bool{false, true} {
		var calls atomic.Int32
		var body []byte
		srv := codexCaptureServer(t, &calls, &body)
		provider := NewCodexUpstreamProvider("tok", "acct", srv.URL, srv.Client())
		var err error
		if stream {
			chunks, errs := provider.StreamChatCompletion(context.Background(), codexChatRequest(t, history))
			for range chunks {
			}
			err = <-errs
		} else {
			_, err = provider.ChatCompletion(context.Background(), codexChatRequest(t, history))
		}
		srv.Close()
		if err != nil || calls.Load() != 1 {
			t.Fatalf("stream %v: %d calls, %v", stream, calls.Load(), err)
		}
		var sent map[string]any
		if err := json.Unmarshal(body, &sent); err != nil {
			t.Fatal(err)
		}
		if !reflect.DeepEqual(sent["input"], want) {
			t.Errorf("stream %v: sent %s", stream, body)
		}
	}
}
