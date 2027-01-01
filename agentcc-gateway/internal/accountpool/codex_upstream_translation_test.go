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
			name:   "json_schema without a schema is left out",
			req:    `{"model":"gpt-5.3-codex","response_format":{"type":"json_schema","json_schema":{"name":"answer"}},"messages":[{"role":"user","content":"hi"}]}`,
			want:   map[string]any{"input.0.content.0.text": "hi"},
			absent: []string{"text"},
		},
		{
			name:   "json_schema with a null schema is left out",
			req:    `{"model":"gpt-5.3-codex","response_format":{"type":"json_schema","json_schema":{"name":"answer","schema":null}},"messages":[{"role":"user","content":"hi"}]}`,
			want:   map[string]any{"input.0.content.0.text": "hi"},
			absent: []string{"text"},
		},
		{
			name:   "json_schema that cannot be read is left out",
			req:    `{"model":"gpt-5.3-codex","response_format":{"type":"json_schema","json_schema":["answer"]},"messages":[{"role":"user","content":"hi"}]}`,
			want:   map[string]any{"input.0.content.0.text": "hi"},
			absent: []string{"text"},
		},
		{
			name: "an image part without a url is left out",
			req:  `{"model":"gpt-5.3-codex","messages":[{"role":"user","content":[{"type":"image_url","image_url":{"url":""}}]},{"role":"user","content":[{"type":"text","text":"hi"},{"type":"image_url"}]}]}`,
			want: map[string]any{
				"input.0.content.0.type": "input_text",
				"input.0.content.0.text": "",
				"input.1.content.0.text": "hi",
			},
			absent: []string{"input.0.content.1", "input.1.content.1"},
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

// A format, an effort or an image that OpenAI refuses for the account is left out of a second
// request, which is answered, and the answer names it. Any other refusal is the answer.
func TestCodexUpstream_SendsAgainWithoutWhatIsRefused(t *testing.T) {
	allowInsecureLoopbackForTest.Store(true)
	defer allowInsecureLoopbackForTest.Store(false)

	const (
		jsonMode = `"response_format":{"type":"json_object"},`
		schema   = `"response_format":{"type":"json_schema","json_schema":{"schema":{"type":"object"},"strict":true}},`
		effort   = `"reasoning_effort":"minimal",`
		plain    = `"messages":[{"role":"system","content":"Answer in JSON"},{"role":"user","content":"hi"}]}`
		image    = `"messages":[{"role":"user","content":[{"type":"text","text":"hi"},{"type":"image_url","image_url":{"url":"https://example.com/pic.png"}}]}]}`
		onlyPic  = `"messages":[{"role":"user","content":[{"type":"image_url","image_url":{"url":"https://example.com/pic.png"}}]}]}`
	)
	settings := []string{`"text":{`, `"reasoning":{`}
	pictures := []string{`"input_image"`}
	for _, tc := range []struct {
		name, req string
		refuses   []string // the server answers status while one of these is in the body
		status    int
		calls     int32
		left      []string // what the answer names
		sent      []string // in the last request
	}{
		{name: "JSON mode", req: jsonMode + plain, refuses: settings, status: 400, calls: 2, left: []string{"response_format_unsupported"}, sent: []string{"Answer in JSON", `"text":"hi"`}},
		{name: "a schema", req: schema + plain, refuses: settings, status: 400, calls: 2, left: []string{"json_schema_unsupported"}},
		{name: "an effort", req: effort + plain, refuses: settings, status: 400, calls: 2, left: []string{"reasoning_effort_unsupported"}},
		{name: "an effort in a reasoning object", req: `"reasoning":{"effort":"minimal"},` + plain, refuses: settings, status: 400, calls: 2, left: []string{"reasoning_unsupported"}},
		{name: "a format beside an image", req: jsonMode + image, refuses: settings, status: 400, calls: 2, left: []string{"response_format_unsupported"}, sent: []string{"pic.png"}},
		{name: "an image", req: image, refuses: pictures, status: 400, calls: 2, left: []string{"image_unsupported"}, sent: []string{`[{"text":"hi","type":"input_text"}]`}},
		{name: "a message with an image only", req: onlyPic, refuses: pictures, status: 400, calls: 2, left: []string{"image_unsupported"}, sent: []string{`[{"text":"","type":"input_text"}]`}},
		{name: "an image beside a format", req: jsonMode + image, refuses: pictures, status: 400, calls: 3, left: []string{"response_format_unsupported", "image_unsupported"}},
		{name: "taken as it is", req: jsonMode + effort + image, status: 400, calls: 1, sent: []string{`"json_object"`, `"minimal"`, "pic.png"}},
		{name: "a plain request", req: plain, refuses: []string{`"input"`}, status: 400, calls: 1},
		{name: "a rate limit", req: jsonMode + plain, refuses: settings, status: 429, calls: 1},
		{name: "a refused sign-in", req: jsonMode + plain, refuses: settings, status: 401, calls: 1},
	} {
		for _, stream := range []bool{false, true} {
			t.Run(tc.name+"/stream="+strconv.FormatBool(stream), func(t *testing.T) {
				var calls atomic.Int32
				var last []byte
				refused := false
				srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					calls.Add(1)
					last, _ = io.ReadAll(r.Body)
					refused = slices.ContainsFunc(tc.refuses, func(part string) bool { return strings.Contains(string(last), part) })
					if refused {
						w.WriteHeader(tc.status)
						return
					}
					w.Header().Set("Content-Type", "text/event-stream")
					_, _ = io.WriteString(w, `data: {"type":"response.output_text.delta","delta":"ok"}`+"\n\n"+
						`data: {"type":"response.completed","response":{"id":"resp_1","model":"gpt-5.3-codex"}}`+"\n\n")
				}))
				defer srv.Close()
				provider := NewCodexUpstreamProvider("tok", "acct", srv.URL, srv.Client())
				req := codexChatRequest(t, `{"model":"gpt-5.3-codex",`+tc.req)
				forms := &models.SentForms{}
				forms.Set(models.SentForm{Request: req})
				ctx := models.WithSentForms(context.Background(), forms)

				var err error
				if stream {
					chunks, errs := provider.StreamChatCompletion(ctx, req)
					for range chunks {
					}
					err = <-errs
				} else {
					_, err = provider.ChatCompletion(ctx, req)
				}

				if calls.Load() != tc.calls {
					t.Errorf("%d requests, want %d", calls.Load(), tc.calls)
				}
				var apiErr *models.APIError
				if refused != (err != nil) || (refused && (!errors.As(err, &apiErr) || apiErr.UpstreamStatus != tc.status)) {
					t.Errorf("err = %v, refused at last = %v with %d", err, refused, tc.status)
				}
				if got := forms.Get().LeftOut; !slices.Equal(got, tc.left) {
					t.Errorf("the answer names %q, want %q", got, tc.left)
				}
				for _, part := range tc.sent {
					if !strings.Contains(string(last), part) {
						t.Errorf("the last request has no %s: %s", part, last)
					}
				}
			})
		}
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

const codexHelloRequest = `{"model":"gpt-5.3-codex","messages":[{"role":"user","content":"Hello"}]}`

// codexProviderAnswering returns a provider whose upstream answers with body and then
// closes the stream cleanly. atEnd, when set, runs at the close and gives its error.
func codexProviderAnswering(body string, atEnd func() error) *CodexUpstreamProvider {
	return NewCodexUpstreamProvider("tok", "acct", "", &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
		return &http.Response{
			StatusCode: http.StatusOK,
			Header:     http.Header{"Content-Type": {"text/event-stream"}},
			Body:       io.NopCloser(&codexBody{text: strings.NewReader(body), atEnd: atEnd}),
			Request:    r,
		}, nil
	})})
}

type codexBody struct {
	text  *strings.Reader
	atEnd func() error
}

func (b *codexBody) Read(p []byte) (int, error) {
	n, err := b.text.Read(p)
	if err == io.EOF && b.atEnd != nil {
		err = b.atEnd()
	}
	return n, err
}

// codexStreamed reads a stream to its end: its text, its finish_reason and its error.
func codexStreamed(ctx context.Context, t *testing.T, provider *CodexUpstreamProvider) (text, finish string, err error) {
	t.Helper()
	chunks, errs := provider.StreamChatCompletion(ctx, codexChatRequest(t, codexHelloRequest))
	for c := range chunks {
		for _, ch := range c.Choices {
			if ch.Delta.Content != nil {
				text += *ch.Delta.Content
			}
			if ch.FinishReason != nil {
				finish += *ch.FinishReason
			}
		}
	}
	return text, finish, <-errs
}

// A stream that closes without its terminal event may lack a part of the answer, so the
// call fails, whole and as a stream.
func TestCodexUpstream_AStreamWithoutATerminalEventFails(t *testing.T) {
	const created = "data: {\"type\":\"response.created\",\"response\":{\"id\":\"resp_eof\",\"model\":\"gpt-5.3-codex\"}}\n\n"
	const text = "data: {\"type\":\"response.output_text.delta\",\"delta\":\"partial answer\"}\n\n"
	const call = "data: {\"type\":\"response.output_item.added\",\"item\":{\"id\":\"f\",\"type\":\"function_call\",\"call_id\":\"c\",\"name\":\"f\"}}\n\n"
	const done = "data: [DONE]\n\n"
	for _, tc := range []struct{ name, body, text string }{
		{"empty", "", ""},
		{"accepted only", created, ""},
		{"after text", created + text, "partial answer"},
		{"after text and a done marker", created + text + done, "partial answer"},
		{"after a call", created + call, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			check := func(err error) {
				t.Helper()
				var apiErr *models.APIError
				if !errors.As(err, &apiErr) || !apiErr.StreamEnded() || apiErr.Status != http.StatusBadGateway {
					t.Fatalf("error = %v, want a 502 of a stream that ended early", err)
				}
			}
			provider := codexProviderAnswering(tc.body, nil)
			resp, err := provider.ChatCompletion(t.Context(), codexChatRequest(t, codexHelloRequest))
			if resp != nil {
				t.Fatalf("response = %+v, want none", resp)
			}
			check(err)

			got, finish, err := codexStreamed(t.Context(), t, provider)
			if got != tc.text || finish != "" {
				t.Fatalf("stream = %q with finish_reason %q, want %q without one", got, finish, tc.text)
			}
			check(err)
		})
	}
}

// Each terminal event ends the answer with its own finish_reason and without an error.
func TestCodexUpstream_ATerminalEventEndsTheAnswer(t *testing.T) {
	const text = "data: {\"type\":\"response.output_text.delta\",\"delta\":\"answer\"}\n\n"
	for _, tc := range []struct{ name, last, finish string }{
		{"completed", `{"type":"response.completed","response":{"id":"resp_1"}}`, "stop"},
		{"completed without a response", `{"type":"response.completed"}`, "stop"},
		{"incomplete", `{"type":"response.incomplete","response":{"id":"resp_1","incomplete_details":{"reason":"max_output_tokens"}}}`, "length"},
		{"filtered", `{"type":"response.incomplete","response":{"id":"resp_1","incomplete_details":{"reason":"content_filter"}}}`, "content_filter"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			provider := codexProviderAnswering(text+"data: "+tc.last+"\n\n", nil)
			resp, err := provider.ChatCompletion(t.Context(), codexChatRequest(t, codexHelloRequest))
			if err != nil {
				t.Fatalf("ChatCompletion: %v", err)
			}
			if len(resp.Choices) != 1 || resp.Choices[0].FinishReason != tc.finish {
				t.Fatalf("choices = %+v, want one with finish_reason %q", resp.Choices, tc.finish)
			}

			got, finish, err := codexStreamed(t.Context(), t, provider)
			if err != nil || got != "answer" || finish != tc.finish {
				t.Fatalf("stream = %q with finish_reason %q and error %v, want %q and no error", got, finish, err, tc.finish)
			}
		})
	}
}

// A connection that breaks after the terminal event does not fail the complete answer. One
// that breaks before it does.
func TestCodexUpstream_AReadErrorAfterTheTerminalEventIsIgnored(t *testing.T) {
	const text = "data: {\"type\":\"response.output_text.delta\",\"delta\":\"answer\"}\n\n"
	reset := errors.New("connection reset by peer")
	for _, tc := range []struct {
		name, last, finish string
		want               error
	}{
		{"completed", "data: {\"type\":\"response.completed\"}\n\n", "stop", nil},
		{"incomplete", "data: {\"type\":\"response.incomplete\",\"response\":{\"incomplete_details\":{\"reason\":\"max_output_tokens\"}}}\n\n", "length", nil},
		{"no terminal event", "", "", reset},
	} {
		t.Run(tc.name, func(t *testing.T) {
			provider := codexProviderAnswering(text+tc.last, func() error { return reset })
			resp, err := provider.ChatCompletion(t.Context(), codexChatRequest(t, codexHelloRequest))
			if !errors.Is(err, tc.want) {
				t.Fatalf("ChatCompletion: %v, want %v", err, tc.want)
			}
			if tc.want == nil && (len(resp.Choices) != 1 || string(resp.Choices[0].Message.Content) != `"answer"` || resp.Choices[0].FinishReason != tc.finish) {
				t.Fatalf("choices = %+v, want the answer with finish_reason %q", resp.Choices, tc.finish)
			}

			got, finish, err := codexStreamed(t.Context(), t, provider)
			if !errors.Is(err, tc.want) || got != "answer" || finish != tc.finish {
				t.Fatalf("stream = %q with finish_reason %q and error %v, want %q and %v", got, finish, err, tc.finish, tc.want)
			}
		})
	}
}

// A call that its caller ended is not reported as a failure of the upstream.
func TestCodexUpstream_ACancelledCallIsNotAStreamCutShort(t *testing.T) {
	const text = "data: {\"type\":\"response.output_text.delta\",\"delta\":\"partial answer\"}\n\n"
	closing := func(cancel context.CancelFunc) func() error {
		return func() error {
			cancel()
			return io.EOF
		}
	}

	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	resp, err := codexProviderAnswering(text, closing(cancel)).ChatCompletion(ctx, codexChatRequest(t, codexHelloRequest))
	if resp != nil || !errors.Is(err, context.Canceled) {
		t.Fatalf("ChatCompletion = %+v, %v, want context.Canceled", resp, err)
	}

	streamCtx, cancelStream := context.WithCancel(t.Context())
	defer cancelStream()
	_, finish, err := codexStreamed(streamCtx, t, codexProviderAnswering(text, closing(cancelStream)))
	if err != nil || finish != "" {
		t.Fatalf("stream ended with finish_reason %q and error %v, want neither", finish, err)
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
