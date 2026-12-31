package gemini

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A chat that ends with a turn of the assistant goes to the model as it is. Only a model
// that refuses it gets it once more, with a user turn at the end, and from then on it
// gets that turn at once. Any other refusal is the caller's answer.
func TestAChatThatEndsWithTheAssistantGoesOutAsItIs(t *testing.T) {
	const asked = `{"contents":[{"role":"user","parts":[{"text":"json?"}]},{"role":"model","parts":[{"text":"{\"a\":"}]}`
	const plain, withTurn = asked + `]`, asked + `,{"role":"user","parts":[{"text":"."}]}]`
	for _, tc := range []struct {
		name, refusal string
		want          []string // what the server gets from two calls
		fails         bool
	}{
		{name: "taken", want: []string{plain, plain}},
		{name: "refused", refusal: "Requests ending with a model turn are not supported.", want: []string{plain, withTurn, withTurn}},
		{name: "a user turn is asked for", refusal: "Please ensure that multiturn requests end with a user turn or a function response.", want: []string{plain, withTurn, withTurn}},
		{name: "a user role is asked for", refusal: "Please ensure that a multiturn request ends with a user role.", want: []string{plain, withTurn, withTurn}},
		{name: "refused for something else", refusal: "Invalid value at 'contents'.", want: []string{plain, plain}, fails: true},
	} {
		for _, stream := range []bool{false, true} {
			name := tc.name
			if stream {
				name += ", stream"
			}
			t.Run(name, func(t *testing.T) {
				var got []string
				srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					raw, _ := io.ReadAll(r.Body)
					body, end, _ := strings.Cut(string(raw), `,"generationConfig"`)
					if end == "" {
						body = strings.TrimSuffix(body, "}")
					}
					got = append(got, body)
					if tc.refusal != "" && body == plain {
						w.WriteHeader(http.StatusBadRequest)
						_, _ = w.Write(mustJSON(map[string]any{"error": map[string]any{"code": 400, "message": tc.refusal, "status": "INVALID_ARGUMENT"}}))
						return
					}
					const answer = `{"candidates":[{"content":{"role":"model","parts":[{"text":"1}"}]},"finishReason":"STOP"}]}`
					if stream {
						w.Header().Set("Content-Type", "text/event-stream")
						_, _ = w.Write([]byte("data: " + answer + "\n\n"))
						return
					}
					_, _ = w.Write([]byte(answer))
				}))
				defer srv.Close()

				p, err := New("gemini", config.ProviderConfig{BaseURL: srv.URL, APIKey: "test-key"})
				if err != nil {
					t.Fatal(err)
				}
				defer p.Close()
				for range 2 {
					req := &models.ChatCompletionRequest{Model: "gemini-2.5-flash", Messages: []models.Message{
						{Role: "user", Content: json.RawMessage(`"json?"`)},
						{Role: "assistant", Content: json.RawMessage(`"{\"a\":"`)},
					}}
					var text string
					if stream {
						chunks, errs := p.StreamChatCompletion(context.Background(), req)
						for chunk := range chunks {
							for _, c := range chunk.Choices {
								if c.Delta.Content != nil {
									text += *c.Delta.Content
								}
							}
						}
						err = <-errs
					} else {
						var resp *models.ChatCompletionResponse
						if resp, err = p.ChatCompletion(context.Background(), req); err == nil {
							_ = json.Unmarshal(resp.Choices[0].Message.Content, &text)
						}
					}
					if (err != nil) != tc.fails || !tc.fails && text != "1}" {
						t.Errorf("text %q, error %v, want an error: %t", text, err, tc.fails)
					}
				}
				if !slices.Equal(got, tc.want) {
					t.Errorf("the server got\n%s\nwant\n%s", strings.Join(got, "\n"), strings.Join(tc.want, "\n"))
				}
			})
		}
	}
}
