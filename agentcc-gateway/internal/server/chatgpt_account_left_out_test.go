package server

import (
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A ChatGPT account's service that refuses the format or the effort of a request
// gets it again without them. The client has one answer, whose header names what was
// left out, and the request is recorded as one call with the use of that answer.
func TestAChatGPTAccountAnswersWithoutWhatItRefuses(t *testing.T) {
	const (
		model   = "gpt-5.3-codex"
		request = `{"model":"` + model + `","response_format":{"type":"json_object"},"reasoning_effort":"minimal","messages":[{"role":"user","content":"hi"}],"stream":`
	)
	for _, tc := range []struct {
		name   string
		status int // the answer to the second request, 0 for a lost connection
	}{
		{"the second request is answered", http.StatusOK},
		{"the second request finds no connection", 0},
	} {
		for _, stream := range []bool{false, true} {
			t.Run(tc.name+"/stream="+strconv.FormatBool(stream), func(t *testing.T) {
				var mu sync.Mutex
				var bodies []string
				upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					body, _ := io.ReadAll(r.Body)
					mu.Lock()
					bodies = append(bodies, string(body))
					mu.Unlock()
					if strings.Contains(string(body), `"text":{`) || strings.Contains(string(body), `"reasoning":{`) {
						w.WriteHeader(http.StatusBadRequest)
						return
					}
					w.Header().Set("Content-Type", "text/event-stream")
					_, _ = io.WriteString(w, `data: {"type":"response.output_text.delta","delta":"answered"}`+"\n\n"+
						`data: {"type":"response.completed","response":{"id":"resp_1","model":"`+model+`","usage":{"input_tokens":11,"output_tokens":3,"total_tokens":14}}}`+"\n\n")
				}))
				t.Cleanup(upstream.Close)
				host, err := url.Parse(upstream.URL)
				if err != nil {
					t.Fatal(err)
				}
				sent := 0
				// The provider has one address of its own; the client brings its requests here.
				client := &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
					sent++
					if sent == 2 && tc.status == 0 {
						return nil, fmt.Errorf("no connection")
					}
					r = r.Clone(r.Context())
					r.URL.Scheme, r.URL.Host = host.Scheme, host.Host
					return http.DefaultTransport.RoundTrip(r)
				})}

				g := newAttemptsGateway(t, attemptsGatewayOpts{})
				g.srv.registry.RegisterProvider("chatgpt", accountpool.NewCodexUpstreamProvider("token", "account", "", client), []string{model})
				w := g.chat(t, request+strconv.FormatBool(stream)+`}`)
				attempts, _, usage, _ := g.capture.last()
				if sent != 2 || len(attempts) != 1 {
					t.Fatalf("%d requests and %d recorded calls, want 2 and 1: %d %s", sent, len(attempts), w.Code, w.Body)
				}

				if tc.status == 0 {
					// OpenAI refused the only request that it got, so there is no use to record.
					if attempts[0].Outcome == models.OutcomeSuccess || attempts[0].Unanswered || usage != nil {
						t.Errorf("recorded %+v with the use %+v, want a failure that ran nothing", attempts[0], usage)
					}
					return
				}
				if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "answered") {
					t.Fatalf("%d %s", w.Code, w.Body)
				}
				if got := w.Header().Get("x-agentcc-translation-drops"); !strings.Contains(got, "response_format_unsupported") || !strings.Contains(got, "reasoning_effort_unsupported") {
					t.Errorf("the answer names %q, want the format and the effort", got)
				}
				if usage == nil || usage.PromptTokens != 11 || usage.CompletionTokens != 3 {
					t.Errorf("recorded the use %+v, want 11 and 3 tokens", usage)
				}
				if attempts[0].Outcome != models.OutcomeSuccess || attempts[0].StatusCode == http.StatusBadRequest {
					t.Errorf("recorded %+v, want a success", attempts[0])
				}
				if len(bodies) != 2 || !strings.Contains(bodies[0], `"json_object"`) || !strings.Contains(bodies[0], `"minimal"`) {
					t.Errorf("sent %q", bodies)
				}
			})
		}
	}
}
