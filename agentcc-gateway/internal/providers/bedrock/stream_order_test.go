package bedrock

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A stream that breaks off after many events at once gives every word that came before the
// error: whoever ends the answer at the error, with what is there by then, loses none.
func TestABrokenStreamGivesEveryWordBeforeTheError(t *testing.T) {
	// So many that some wait in each queue on the way, the error behind them.
	const words = 120
	event := map[string]string{":message-type": "event"}
	frame := func(kind string, payload any) []byte {
		event[":event-type"] = kind
		b, _ := json.Marshal(payload)
		return encodeEventStreamMessage(event, b)
	}
	type obj = map[string]any
	for name, tc := range map[string]struct {
		model       string
		first, word []byte
	}{
		"invoke": {"anthropic.claude-x", frame("chunk", obj{"type": "message_start", "message": obj{"id": "m"}}),
			frame("chunk", obj{"type": "content_block_delta", "index": 0, "delta": obj{"type": "text_delta", "text": "word "}})},
		"converse": {"us.anthropic.claude-x", frame("messageStart", obj{"role": "assistant"}),
			frame("contentBlockDelta", obj{"contentBlockIndex": 0, "delta": obj{"text": "word "}})},
	} {
		for _, reset := range []bool{false, true} {
			up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/vnd.amazon.eventstream")
				_, _ = w.Write(append(bytes.Clone(tc.first), bytes.Repeat(tc.word, words)...))
				if reset {
					w.(http.Flusher).Flush()
					panic(http.ErrAbortHandler)
				}
			}))
			p, err := New("b", withTestAWSCredentials(config.ProviderConfig{BaseURL: up.URL, AWSRegion: "us-east-1"}))
			if err != nil {
				t.Fatal(err)
			}
			for range 5 {
				chunks, errs := p.StreamChatCompletion(t.Context(), &models.ChatCompletionRequest{Model: tc.model, Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}})
				for wait := time.Now(); len(chunks) < cap(chunks) && time.Since(wait) < 5*time.Second; {
					time.Sleep(time.Millisecond)
				}
				time.Sleep(20 * time.Millisecond)
				got, broken := 0, error(nil)
				take := func(chunk models.StreamChunk) {
					for _, c := range chunk.Choices {
						if c.Delta.Content != nil && *c.Delta.Content != "" {
							got++
						}
					}
				}
				for broken == nil {
					select { // the error first, as soon as it is there
					case broken = <-errs:
						continue
					default:
					}
					select {
					case broken = <-errs:
					case chunk, ok := <-chunks:
						if !ok {
							t.Fatalf("%s, reset %t: the stream ended without an error after %d words", name, reset, got)
						}
						take(chunk)
						time.Sleep(50 * time.Microsecond) // a client that takes the words as they come
					}
				}
				for range len(chunks) { // what is there by then
					take(<-chunks)
				}
				if got != words {
					t.Errorf("%s, reset %t: %d of %d words came before the error %v", name, reset, got, words, broken)
					break
				}
			}
			up.Close()
			_ = p.Close()
		}
	}
}
