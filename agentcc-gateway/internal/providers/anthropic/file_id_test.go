package anthropic

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// fileIDRequest is a chat request with the given messages.
func fileIDRequest(t *testing.T, model, messages string) *models.ChatCompletionRequest {
	t.Helper()
	var req models.ChatCompletionRequest
	if err := json.Unmarshal([]byte(`{"model":"`+model+`","messages":[`+messages+`]}`), &req); err != nil {
		t.Fatal(err)
	}
	return &req
}

// checkFileIDRefusal checks that err tells the caller what to send instead, and does
// not repeat the id.
func checkFileIDRefusal(t *testing.T, id string, err error) {
	t.Helper()
	var refusal *models.APIError
	if !errors.As(err, &refusal) {
		t.Fatalf("error = %v, want a refusal", err)
	}
	if refusal.Status != http.StatusBadRequest || refusal.Code != "unsupported_content" || refusal.Type != models.ErrTypeInvalidRequest {
		t.Errorf("refusal = %d %q %q, want 400 unsupported_content", refusal.Status, refusal.Type, refusal.Code)
	}
	const want = "a file part with an OpenAI file_id cannot be forwarded to this provider; send file_data or file_url instead"
	if refusal.Message != want || strings.Contains(refusal.Message, id) {
		t.Errorf("message = %q, want %q", refusal.Message, want)
	}
}

// MiniMax gets the same form as Anthropic: the refusal does not name another provider.
func TestOpaqueFileIDToMiniMaxIsRefused(t *testing.T) {
	var sent atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		sent.Add(1)
		w.WriteHeader(http.StatusTeapot)
	}))
	defer upstream.Close()
	p, err := New("minimax", config.ProviderConfig{Type: "minimax", BaseURL: upstream.URL, APIKey: "test-api-key", MaxConcurrent: 10, ConnPoolSize: 5})
	if err != nil {
		t.Fatal(err)
	}
	defer p.Close()

	const messages = `{"role":"user","content":[{"type":"file","file":{"file_id":"file-abc"}}]}`
	_, err = p.ChatCompletion(context.Background(), fileIDRequest(t, "MiniMax-M2", messages))
	checkFileIDRefusal(t, "file-abc", err)

	req := fileIDRequest(t, "MiniMax-M2", messages)
	req.Stream = true
	chunks, errs := p.StreamChatCompletion(context.Background(), req)
	for range chunks {
		t.Error("the stream has a chunk")
	}
	checkFileIDRefusal(t, "file-abc", <-errs)
	if n := sent.Load(); n != 0 {
		t.Errorf("%d requests were sent, want none", n)
	}
}

// An id of the caller's OpenAI account is no address that Anthropic can load. The request
// is refused before anything is sent, wherever the file stands in it.
func TestOpaqueFileIDIsRefused(t *testing.T) {
	var sent atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		sent.Add(1)
		w.WriteHeader(http.StatusTeapot)
	}))
	defer upstream.Close()
	p := newTestProvider(t, upstream.URL)
	defer p.Close()

	const (
		model = "claude-sonnet-4-5"
		ask   = `{"role":"user","content":"read it"}`
		text  = `{"type":"text","text":"here"}`
		calls = `"tool_calls":[{"id":"call_1","type":"function","function":{"name":"read","arguments":"{}"}}]`
	)
	for _, tc := range []struct{ id, data string }{
		{"file-abc", ""},
		{"file-123", ""},
		{"ftp://example.com/a.pdf", ""},
		{"file:///etc/passwd", ""},
		{"gs://bucket/a.pdf", ""},
		// The file_data is none that can be sent.
		{"file-abc", "JVBERi0x"},
		{"file-abc", "data:application/pdf"},
		{"file-abc", "data:application/pdf;base64,"},
		{"file-abc", "data:application/pdf;base64,***"},
	} {
		file := `{"type":"file","file":{"file_id":"` + tc.id + `","file_data":"` + tc.data + `"}}`
		for name, messages := range map[string]string{
			"alone":                               `{"role":"user","content":[` + file + `]}`,
			"beside a text":                       `{"role":"user","content":[` + text + `,` + file + `]}`,
			"in the leading system message":       `{"role":"system","content":[` + text + `,` + file + `]},` + ask,
			"in the leading developer message":    `{"role":"developer","content":[` + text + `,` + file + `]},` + ask,
			"in a later system message":           ask + `,{"role":"system","content":[` + text + `,` + file + `]}`,
			"in a later developer message":        ask + `,{"role":"developer","content":[` + text + `,` + file + `]}`,
			"in an assistant message":             ask + `,{"role":"assistant","content":[` + text + `,` + file + `]},` + ask,
			"in an assistant message with a call": ask + `,{"role":"assistant","content":[` + text + `,` + file + `],` + calls + `},{"role":"tool","tool_call_id":"call_1","content":"done"}`,
			"in a tool result":                    ask + `,{"role":"assistant",` + calls + `},{"role":"tool","tool_call_id":"call_1","content":[` + text + `,` + file + `]}`,
		} {
			t.Run(name+" "+tc.id+" "+tc.data, func(t *testing.T) {
				_, err := p.ChatCompletion(context.Background(), fileIDRequest(t, model, messages))
				checkFileIDRefusal(t, tc.id, err)

				// The form without the files of tool results is no way around it.
				req := fileIDRequest(t, model, messages)
				req.AsBefore = true
				_, err = p.ChatCompletion(context.Background(), req)
				checkFileIDRefusal(t, tc.id, err)

				req = fileIDRequest(t, model, messages)
				req.Stream = true
				chunks, errs := p.StreamChatCompletion(context.Background(), req)
				for range chunks {
					t.Error("the stream has a chunk")
				}
				checkFileIDRefusal(t, tc.id, <-errs)
			})
		}
	}
	if n := sent.Load(); n != 0 {
		t.Errorf("%d requests were sent, want none", n)
	}
}

// Only the text of these messages is sent, as before. A file that is no opaque id is no
// reason to refuse them.
func TestReadableFileInATextOnlyMessageIsNoRefusal(t *testing.T) {
	const content = `"content":[{"type":"text","text":"here"},{"type":"file","file":{"file_id":"https://example.com/a.pdf"}},{"type":"file","file":{"file_id":"file-abc","file_data":"data:application/pdf;base64,JVBERi0x"}}]`
	ar, err := translateRequest(fileIDRequest(t, "claude-sonnet-4-5", `{"role":"system",`+content+`},{"role":"user","content":"read it"},{"role":"assistant",`+content+`,"tool_calls":[{"id":"call_1","type":"function","function":{"name":"read","arguments":"{}"}}]}`))
	if err != nil {
		t.Fatal(err)
	}
	if ar.System != "here" {
		t.Errorf("system = %v, want its text", ar.System)
	}
	const want = `[{"type":"text","text":"here"},{"type":"tool_use","id":"call_1","name":"read","input":{}}]`
	if len(ar.Messages) != 2 || string(ar.Messages[1].Content) != want {
		t.Errorf("messages = %+v, want the last one with %s", ar.Messages, want)
	}
}

// What Anthropic can be sent goes out as before, also beside an id that it cannot read.
func TestFileWithReadableContentIsSent(t *testing.T) {
	for _, tc := range []struct{ name, file, want string }{
		{"file_id with an address", `{"file_id":"https://example.com/video.mp4","format":"video/mp4"}`, `[{"type":"image","source":{"type":"url","url":"https://example.com/video.mp4"}}]`},
		{"file_data", `{"file_data":"data:application/pdf;base64,JVBERi0x"}`, `[{"type":"document","source":{"type":"base64","media_type":"application/pdf","data":"JVBERi0x"}}]`},
		{"file_url", `{"file_url":"https://example.com/a.pdf"}`, `[{"type":"document","source":{"type":"url","url":"https://example.com/a.pdf"}}]`},
		{"file_data beside an opaque file_id", `{"file_data":"data:application/pdf;base64,JVBERi0x","file_id":"file-abc"}`, `[{"type":"document","source":{"type":"base64","media_type":"application/pdf","data":"JVBERi0x"}}]`},
		{"file_url beside an opaque file_id", `{"file_url":"https://example.com/a.pdf","file_id":"file-abc"}`, `[{"type":"document","source":{"type":"url","url":"https://example.com/a.pdf"}}]`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ar, err := translateRequest(fileIDRequest(t, "claude-sonnet-4-5", `{"role":"user","content":[{"type":"file","file":`+tc.file+`}]}`))
			if err != nil {
				t.Fatal(err)
			}
			if len(ar.Messages) != 1 || string(ar.Messages[0].Content) != tc.want {
				t.Errorf("messages = %+v, want one with %s", ar.Messages, tc.want)
			}
		})
	}
}
