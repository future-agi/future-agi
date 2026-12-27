package server

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A message thread lives at Anthropic. A model of another API has none: the
// request is refused before anything is sent, with the error_code by which
// Anthropic's clients know that they have to send the full conversation. For
// Anthropic's own API the field goes through.
func TestMessagesThreadIsAnsweredAsAnthropicAnswersIt(t *testing.T) {
	const create, more = `{"type":"create"}`, `{"type":"continue","previous_message_id":"msg_1"}`
	for _, tc := range []struct {
		name, model, host, thread string
		stream                    bool
		want                      int
	}{
		{"create, another API", "openai/gpt-4o-mini", "openai", create, false, http.StatusBadRequest},
		{"create, another API, stream", "openai/gpt-4o-mini", "openai", create, true, http.StatusBadRequest},
		{"continue, another API", "openai/gpt-4o-mini", "openai", more, false, http.StatusBadRequest},
		{"Claude at Bedrock", "bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0", "bedrock", create, false, http.StatusBadRequest},
		{"null, another API", "openai/gpt-4o-mini", "openai", "null", false, http.StatusOK},
		{"false, another API", "openai/gpt-4o-mini", "openai", "false", false, http.StatusOK},
		{"no type, another API", "openai/gpt-4o-mini", "openai", "{}", false, http.StatusOK},
		{"another type, another API", "openai/gpt-4o-mini", "openai", `{"type":"disabled"}`, true, http.StatusOK},
		{"create, Anthropic", "anthropic/claude-haiku-4-5", "anthropic", create, false, http.StatusOK},
		{"continue, Anthropic", "anthropic/claude-haiku-4-5", "anthropic", more, false, http.StatusOK},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var sent string
			g := newOKGateway(t, func(cfg *config.Config, _ *tenant.OrgConfig) {
				host := cfg.Providers["anthropic"]
				inner := host.BaseURL
				recorder := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					b, _ := io.ReadAll(r.Body)
					if r.Method == http.MethodPost {
						sent = string(b)
					}
					req, _ := http.NewRequest(r.Method, inner+r.URL.Path, strings.NewReader(string(b)))
					req.Header = r.Header.Clone()
					resp, err := http.DefaultClient.Do(req)
					if err != nil {
						t.Error(err)
						return
					}
					defer resp.Body.Close()
					w.Header().Set("Content-Type", resp.Header.Get("Content-Type"))
					w.WriteHeader(resp.StatusCode)
					io.Copy(w, resp.Body)
				}))
				t.Cleanup(recorder.Close)
				host.BaseURL = recorder.URL
				cfg.Providers["anthropic"] = host
			})
			body := map[string]any{"model": tc.model, "max_tokens": 16, "stream": tc.stream, "thread": json.RawMessage(tc.thread),
				"messages": []any{map[string]any{"role": "user", "content": "hi"}}}
			raw, err := json.Marshal(body)
			if err != nil {
				t.Fatal(err)
			}
			w := g.send(t, "/v1/messages", "application/json", raw)
			if w.Code != tc.want {
				t.Fatalf("status = %d, want %d: %s", w.Code, tc.want, w.Body)
			}
			seen, _ := g.hosts[tc.host].calls()
			if tc.want == http.StatusOK {
				if len(seen) != 1 {
					t.Errorf("%s was called %d times, want once", tc.host, len(seen))
				}
				if tc.host == "anthropic" && !strings.Contains(sent, `"thread":`+tc.thread) {
					t.Errorf("Anthropic did not get the thread: %s", sent)
				}
				return
			}
			var got struct {
				Type  string `json:"type"`
				Error struct {
					Type    string `json:"type"`
					Message string `json:"message"`
					Details struct {
						ErrorCode string `json:"error_code"`
					} `json:"details"`
				} `json:"error"`
			}
			if err := json.Unmarshal(w.Body.Bytes(), &got); err != nil {
				t.Fatal(err)
			}
			if got.Type != "error" || got.Error.Type != "invalid_request_error" || got.Error.Details.ErrorCode != "thread_unsupported_request" ||
				!strings.Contains(got.Error.Message, tc.model) {
				t.Errorf("answer = %s", w.Body)
			}
			if len(seen) != 0 {
				t.Errorf("%s was called %q", tc.host, seen)
			}
		})
	}
}
