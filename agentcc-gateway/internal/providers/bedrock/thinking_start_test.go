package bedrock

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A model that thinks has begun its stream, although the caller gets nothing of
// it. The start of the message says nothing yet.
func TestThinkingBeginsTheStream(t *testing.T) {
	invoke := func(event string) []byte {
		payload, err := json.Marshal(map[string][]byte{"bytes": []byte(event)})
		if err != nil {
			t.Fatal(err)
		}
		return encodeEventStreamMessage(map[string]string{":message-type": "event", ":event-type": "chunk"}, payload)
	}
	converse := func(kind, event string) []byte {
		return encodeEventStreamMessage(map[string]string{":message-type": "event", ":event-type": kind}, []byte(event))
	}
	for _, tt := range []struct {
		name, model     string
		start, thinking []byte
	}{
		{"invoke", "anthropic.claude-3-5-sonnet-20241022-v2:0",
			invoke(`{"type":"message_start","message":{"id":"msg_1"}}`),
			invoke(`{"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"so"}}`)},
		{"converse", "us.anthropic.claude-3-5-sonnet-20241022-v2:0",
			converse("messageStart", `{"role":"assistant"}`),
			converse("contentBlockDelta", `{"delta":{"reasoningContent":{"text":"so"}},"contentBlockIndex":0}`)},
	} {
		for name, body := range map[string][]byte{"start only": tt.start, "thinking": append(tt.start[:len(tt.start):len(tt.start)], tt.thinking...)} {
			t.Run(tt.name+"/"+name, func(t *testing.T) {
				server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if want := tt.name == "converse"; strings.Contains(r.URL.Path, "converse") != want {
						t.Errorf("called %s", r.URL.Path)
					}
					w.Header().Set("Content-Type", "application/vnd.amazon.eventstream")
					_, _ = w.Write(body)
				}))
				defer server.Close()
				p := newTestProvider(t, server.URL)
				defer p.Close()
				ctx, cancel := models.WithStreamLimit(t.Context(), time.Minute)
				defer cancel()
				chunks, errs := p.StreamChatCompletion(ctx, &models.ChatCompletionRequest{
					Model: tt.model, Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}}, Stream: true,
				})
				for range chunks {
				}
				for err := range errs {
					t.Log(err)
				}
				if _, waits := models.StreamStartDeadline(ctx); waits != (name == "start only") {
					t.Errorf("the stream still has to begin: %v", waits)
				}
			})
		}
	}
}
