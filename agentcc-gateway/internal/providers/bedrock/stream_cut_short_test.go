package bedrock

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"
	"testing/iotest"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Only an end between two messages is the end of the stream.
func TestReadEventStreamMessage_CutConnection(t *testing.T) {
	if msg, err := readEventStreamMessage(bytes.NewReader(nil)); msg != nil || err != nil {
		t.Errorf("a clean end = %v, %v, want nothing", msg, err)
	}
	if _, err := readEventStreamMessage(iotest.ErrReader(io.ErrUnexpectedEOF)); err == nil {
		t.Error("a connection that broke between two messages reads as a clean end")
	}
	if _, err := readEventStreamMessage(bytes.NewReader([]byte{0, 0, 1})); err == nil {
		t.Error("a connection that broke in a prelude reads as a clean end")
	}
}

// An answer that stops before its end must not read as a finished one, on
// either of Bedrock's APIs.
func TestBedrockStream_EndWithoutAStop(t *testing.T) {
	invoke := func(events ...string) (out []byte) {
		for _, e := range events {
			out = append(out, buildTestEventStreamFrame("chunk", []byte(`{"bytes":"`+base64.StdEncoding.EncodeToString([]byte(e))+`"}`))...)
		}
		return out
	}
	converse := func(events ...[2]string) (out []byte) {
		for _, e := range events {
			out = append(out, buildTestEventStreamFrame(e[0], []byte(e[1]))...)
		}
		return out
	}
	const invokeModel, converseModel = "bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0", "bedrock/us.anthropic.claude-3-5-sonnet-20240620-v1:0"
	const start, text = `{"type":"message_start","message":{"id":"m"}}`, `{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"The answer is"}}`
	begin, words := [2]string{"messageStart", `{"role":"assistant"}`}, [2]string{"contentBlockDelta", `{"delta":{"text":"The answer is"}}`}
	for _, tc := range []struct {
		name, model string
		body        []byte
		cut         bool
	}{
		{"invoke, cut in the text", invokeModel, invoke(start, text), true},
		{"invoke, whole", invokeModel, invoke(start, text, `{"type":"message_delta","delta":{"stop_reason":"end_turn"}}`, `{"type":"message_stop"}`), false},
		{"converse, cut in the text", converseModel, converse(begin, words), true},
		{"converse, whole", converseModel, converse(begin, words, [2]string{"messageStop", `{"stopReason":"end_turn"}`}, [2]string{"metadata", `{"usage":{"inputTokens":1,"outputTokens":1}}`}), false},
		{"converse, only the usage is missing", converseModel, converse(begin, words, [2]string{"messageStop", `{"stopReason":"end_turn"}`}), false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", "application/vnd.amazon.eventstream")
				w.Write(tc.body)
			}))
			defer srv.Close()
			p, err := New("test-bedrock", withTestAWSCredentials(config.ProviderConfig{BaseURL: srv.URL, APIFormat: "bedrock"}))
			if err != nil {
				t.Fatal(err)
			}
			defer p.Close()
			chunks, errs := p.StreamChatCompletion(context.Background(), &models.ChatCompletionRequest{
				Model: tc.model, Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
			})
			got := 0
			for range chunks {
				got++
			}
			if got == 0 {
				t.Error("no chunk arrived")
			}
			if err := <-errs; (err != nil) != tc.cut {
				t.Errorf("error = %v, want one: %v", err, tc.cut)
			}
		})
	}
}
