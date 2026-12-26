package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	anthropicprov "github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
)

// A Claude answer that never matched its schema does not read as a finished one, and the
// next request for the same thing is not answered with it from the cache.
func TestAnAnswerThatMissedItsSchema(t *testing.T) {
	const (
		start = `{"id":"msg_1","type":"message","role":"assistant","model":"claude-opus-5-6","content":[],"stop_reason":null,"usage":{"input_tokens":3,"output_tokens":1}}`
		whole = `{"id":"msg_1","type":"message","role":"assistant","model":"claude-opus-5-6","content":[{"type":"text","text":"{\"name\":"}],"stop_reason":"schema_enforcement_failed","stop_details":null,"usage":{"input_tokens":3,"output_tokens":9}}`
		good  = `{"id":"msg_2","type":"message","role":"assistant","model":"claude-opus-5-6","content":[{"type":"text","text":"{\"name\":\"Ann\"}"}],"stop_reason":"end_turn","usage":{"input_tokens":3,"output_tokens":9}}`
	)
	event := func(name, data string) string { return "event: " + name + "\ndata: " + data + "\n\n" }
	stream := event("message_start", `{"type":"message_start","message":`+start+`}`) +
		event("content_block_start", `{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}`) +
		event("content_block_delta", `{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"{\"name\":"}}`) +
		event("content_block_stop", `{"type":"content_block_stop","index":0}`) +
		event("message_delta", `{"type":"message_delta","delta":{"stop_reason":"schema_enforcement_failed","stop_sequence":null},"usage":{"output_tokens":9}}`) +
		event("message_stop", `{"type":"message_stop"}`)
	answers := []string{}
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		if strings.Contains(string(raw), `"stream":true`) {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, stream)
			return
		}
		if len(answers) == 0 {
			t.Error("a call that was not expected")
			answers = []string{good}
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, answers[0])
		answers = answers[1:]
	}))
	t.Cleanup(upstream.Close)
	p, err := anthropicprov.New("anthropic", config.ProviderConfig{BaseURL: upstream.URL, APIKey: "test-key", APIFormat: "anthropic"})
	if err != nil {
		t.Fatal(err)
	}
	srv, _ := newCachedResponsesBridgeServer(t)
	srv.registry.RegisterProvider(p.ID(), p, []string{"claude-opus-5-6"})
	ask := func(path, body string) string {
		req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Authorization", "Bearer "+cachedBridgeKey)
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		if w.Code != http.StatusOK {
			t.Fatalf("%s: status %d: %s", path, w.Code, w.Body)
		}
		return w.Body.String()
	}
	const format = `"response_format":{"type":"json_schema","json_schema":{"name":"n","schema":{"type":"object","properties":{"name":{"type":"string"}},"required":["name"],"additionalProperties":false}}}`
	const chat, contents = `{"model":"claude-opus-5-6",` + format + `,"messages":[{"role":"user","content":"Who?"}]`, `{"contents":[{"role":"user","parts":[{"text":"Who is it?"}]}]}`

	answers = []string{whole, good}
	for _, want := range []string{`"finish_reason":"length"`, `"finish_reason":"stop"`, `"finish_reason":"stop"`} { // the last from the cache
		if got := ask("/v1/chat/completions", chat+`}`); !strings.Contains(got, want) {
			t.Errorf("chat: no %s in %s", want, got)
		}
	}
	if got := ask("/v1/chat/completions", chat+`,"stream":true}`); !strings.Contains(got, `"finish_reason":"length"`) || strings.Contains(got, `"finish_reason":"stop"`) {
		t.Errorf("chat stream: %s", got)
	}
	answers = []string{whole}
	if got := ask("/v1beta/models/claude-opus-5-6:generateContent", contents); !strings.Contains(got, `"finishReason":"MAX_TOKENS"`) {
		t.Errorf("Gemini: %s", got)
	}
	answers = []string{whole}
	if got := ask("/v1/messages", `{"model":"claude-opus-5-6","max_tokens":99,"messages":[{"role":"user","content":"Who?"}]}`); !strings.Contains(got, `"stop_reason":"schema_enforcement_failed"`) {
		t.Errorf("Messages: %s", got)
	}
}
