package server

import (
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/bedrock"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	// What Bedrock says of a cache mark on a model without a cache, with HTTP 403.
	noCacheHere = "You invoked an unsupported model or your request did not allow prompt caching. See the documentation for more information."

	markedAndHard = `{"model":"us.anthropic.claude-opus-5-6","messages":[{"role":"user","content":[{"type":"text","text":"A long document.","cache_control":{"type":"ephemeral"}},{"type":"text","text":"QUESTION"}]}],"reasoning_effort":"max"}`
)

// asked is a Claude, on Bedrock or at its vendor, that says to each request what says
// tells it: a status with a text, or 0 for an answer, after a time.
type asked struct {
	srv  *Server
	sent []string // what went out since the last ask: "marks", "effort", "marks effort" or ""
}

func askClaude(t *testing.T, aws bool, model string, org *tenant.OrgConfig, says func(marks bool, effort string) (int, string, time.Duration)) *asked {
	t.Helper()
	a := &asked{srv: newSchemaBridge(t)}
	bodies := make(chan string, 20)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		body := string(raw)
		marks := strings.Contains(body, "cachePoint") || strings.Contains(body, "cache_control")
		_, effort, _ := strings.Cut(body, `"effort":"`)
		effort, _, _ = strings.Cut(effort, `"`)
		var has []string
		if marks {
			has = append(has, "marks")
		}
		if effort != "" {
			has = append(has, "effort")
		}
		bodies <- strings.Join(has, " ")
		status, text, wait := says(marks, effort)
		time.Sleep(wait)
		w.Header().Set("Content-Type", "application/json")
		switch {
		case status != 0:
			w.WriteHeader(status)
			_, _ = fmt.Fprintf(w, `{"message":%q}`, text)
		case aws:
			_, _ = io.WriteString(w, converseAnswer)
		case strings.Contains(body, `"stream":true`):
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, "event: message_start\ndata: {\"type\":\"message_start\",\"message\":"+messagesAnswer+"}\n\nevent: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\nevent: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"ok\"}}\n\nevent: message_stop\ndata: {\"type\":\"message_stop\"}\n\n")
		default:
			_, _ = io.WriteString(w, messagesAnswer)
		}
	}))
	t.Cleanup(upstream.Close)
	if aws {
		p, err := bedrock.New("aws", config.ProviderConfig{BaseURL: upstream.URL, AWSRegion: "us-east-1", AWSAccessKeyID: "test-id", AWSSecretAccessKey: "test-secret"})
		if err != nil {
			t.Fatal(err)
		}
		a.srv.registry.RegisterProvider(p.ID(), p, []string{model})
	} else {
		p, err := anthropic.New("anthropic", config.ProviderConfig{BaseURL: upstream.URL, APIKey: "test-key"})
		if err != nil {
			t.Fatal(err)
		}
		a.srv.registry.RegisterProvider(p.ID(), p, []string{model})
	}
	if org != nil {
		a.srv.handlers.tenantStore.Set("org-cache", org)
	}
	t.Cleanup(func() { close(bodies) })
	a.sent = nil
	a.srv.httpServer.Handler = drained(a.srv.httpServer.Handler, a, bodies)
	return a
}

// drained keeps in a what one request made go out.
func drained(next http.Handler, a *asked, bodies chan string) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		next.ServeHTTP(w, r)
		a.sent = []string{}
		for len(bodies) > 0 {
			a.sent = append(a.sent, <-bodies)
		}
	})
}

func (a *asked) ask(t *testing.T, name, body string, status int, dropped string, sent ...string) {
	t.Helper()
	w := askBridge(a.srv, "/v1/chat/completions", body)
	if w.Code != status || strings.Join(a.sent, ", ") != strings.Join(sent, ", ") || len(a.sent) != len(sent) {
		t.Errorf("%s: status %d after %q, want %d after %q: %s", name, w.Code, a.sent, status, sent, w.Body)
	}
	if got := w.Header().Get("x-agentcc-translation-drops"); w.Code == http.StatusOK && got != dropped {
		t.Errorf("%s: named %q, want %q", name, got, dropped)
	}
}

func question(body, q string) string { return strings.Replace(body, "QUESTION", q, 1) }

// An effort above the model's own can be why an answer did not come in time. The marks for
// the cache cannot, so they stay: without them the conversation would be paid whole.
func TestATimeOutTakesTheEffortAndNotTheMarks(t *testing.T) {
	const model, limit = "us.anthropic.claude-opus-5-6", 300 * time.Millisecond
	const noEffort, neither = "reasoning_effort_unsupported", "reasoning_effort_unsupported,cache_control_unsupported"
	limited := &tenant.OrgConfig{Routing: &tenant.RoutingConfig{ModelTimeouts: map[string]string{model: limit.String()}}}

	t.Run("the provider gives up", func(t *testing.T) {
		a := askClaude(t, true, model, nil, func(_ bool, effort string) (int, string, time.Duration) {
			if effort != "" {
				return http.StatusGatewayTimeout, "too slow", 0
			}
			return 0, "", 0
		})
		a.ask(t, "first", question(markedAndHard, "one"), http.StatusOK, noEffort, "marks effort", "marks")
		a.ask(t, "next", question(markedAndHard, "two"), http.StatusOK, noEffort, "marks")
	})
	t.Run("no answer in time", func(t *testing.T) {
		a := askClaude(t, true, model, limited, func(_ bool, effort string) (int, string, time.Duration) {
			if effort == "max" {
				return 0, "", 2 * limit
			}
			return 0, "", 0
		})
		a.ask(t, "first", question(markedAndHard, "one"), http.StatusGatewayTimeout, "", "marks effort")
		a.ask(t, "next", question(markedAndHard, "two"), http.StatusOK, noEffort, "marks")
		a.ask(t, "less effort", strings.Replace(question(markedAndHard, "three"), `"max"`, `"low"`, 1), http.StatusOK, "", "marks effort")
	})
	t.Run("another try of the same request", func(t *testing.T) {
		org := &tenant.OrgConfig{Routing: &tenant.RoutingConfig{ModelTimeouts: limited.Routing.ModelTimeouts,
			Retry: &tenant.RetryConfig{Enabled: true, MaxRetries: 1, InitialDelay: "1ms", MaxDelay: "1ms", OnTimeout: true}}}
		calls := 0
		a := askClaude(t, true, model, org, func(_ bool, effort string) (int, string, time.Duration) {
			if calls++; effort != "" || calls < 3 {
				return http.StatusGatewayTimeout, "too slow", 0
			}
			return 0, "", 0
		})
		a.ask(t, "first", question(markedAndHard, "one"), http.StatusOK, noEffort, "marks effort", "marks", "marks")
	})
	t.Run("the marks are refused after that", func(t *testing.T) {
		a := askClaude(t, true, model, nil, func(marks bool, effort string) (int, string, time.Duration) {
			switch {
			case effort != "":
				return http.StatusGatewayTimeout, "too slow", 0
			case marks:
				return http.StatusForbidden, noCacheHere, 0
			}
			return 0, "", 0
		})
		a.ask(t, "first", question(markedAndHard, "one"), http.StatusOK, neither, "marks effort", "marks", "")
		a.ask(t, "next", question(markedAndHard, "two"), http.StatusOK, neither, "")
	})
}

// A caller whose limit just fits the answers of today asks for more effort than the model's
// own: the first request can fail, and the next ones do not.
func TestALimitThatFitsOnlyTheModelsOwnEffort(t *testing.T) {
	const limit = 300 * time.Millisecond
	for _, model := range []string{"claude-opus-5-6", "claude-sonnet-5-6", "claude-opus-5-5", "claude-haiku-5-5", "claude-opus-5-7"} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s, stream %t", model, stream), func(t *testing.T) {
				t.Parallel()
				a := askClaude(t, false, model, &tenant.OrgConfig{Routing: &tenant.RoutingConfig{ModelTimeouts: map[string]string{model: limit.String()}}},
					func(_ bool, effort string) (int, string, time.Duration) {
						if effort != "" {
							return 0, "", 2 * limit
						}
						return 0, "", 0
					})
				body := fmt.Sprintf(`{"model":%q,"stream":%t,"messages":[{"role":"user","content":"QUESTION"}],"reasoning_effort":"high"}`, model, stream)
				a.ask(t, "first", question(body, "one"), http.StatusGatewayTimeout, "", "effort")
				for _, next := range []string{"two", "three"} {
					a.ask(t, next, question(body, next), http.StatusOK, "reasoning_effort_unsupported", "")
				}
			})
		}
	}
}

// A refused setting goes out once more without it and is remembered: for the setting that
// the refusal names, and for all that was added when it names none.
func TestARefusedSettingIsAskedOnce(t *testing.T) {
	const model = "us.anthropic.claude-opus-5-6"
	const noMarks, noEffort, neither = "cache_control_unsupported", "reasoning_effort_unsupported", "reasoning_effort_unsupported,cache_control_unsupported"
	both := strings.Replace(markedAndHard, `"max"`, `"low"`, 1)
	for _, tc := range []struct {
		name            string
		status          int
		text            string
		marks, effort   bool // what is refused
		first, next     []string
		dropped, stays  string
		another, moreOf string // the same with another effort
	}{
		{"403 for a cache", http.StatusForbidden, noCacheHere, true, false, []string{"marks effort", ""}, []string{"effort"}, neither, noMarks, "effort", noMarks},
		{"400 that names the mark", http.StatusBadRequest, "messages.0.content.0.cache_control: not permitted", true, false, []string{"marks effort", ""}, []string{"effort"}, neither, noMarks, "effort", noMarks},
		{"400 that names the effort", http.StatusBadRequest, "output_config.effort: not supported", false, true, []string{"marks effort", ""}, []string{"marks"}, neither, noEffort, "marks effort, ", neither},
		{"400 that names nothing", http.StatusBadRequest, "malformed input", true, false, []string{"marks effort", ""}, []string{""}, neither, neither, "marks effort, ", neither},
		{"429 that names the mark", http.StatusTooManyRequests, "prompt caching is not available for this model", true, false, []string{"marks effort", ""}, []string{"effort"}, neither, noMarks, "effort", noMarks},
		{"503 that names the effort", http.StatusServiceUnavailable, "effort is not supported here", false, true, []string{"marks effort", ""}, []string{"marks"}, neither, noEffort, "marks effort, ", neither},
	} {
		t.Run(tc.name, func(t *testing.T) {
			a := askClaude(t, true, model, nil, func(marks bool, effort string) (int, string, time.Duration) {
				if marks && tc.marks || effort != "" && tc.effort {
					return tc.status, tc.text, 0
				}
				return 0, "", 0
			})
			a.ask(t, "first", question(both, "one"), http.StatusOK, tc.dropped, tc.first...)
			a.ask(t, "next", question(both, "two"), http.StatusOK, tc.stays, tc.next...)
			a.ask(t, "another effort", strings.Replace(question(both, "three"), `"low"`, `"medium"`, 1), http.StatusOK, tc.moreOf, strings.Split(tc.another, ", ")...)
		})
	}
}

// Any other 403 is about the key, and a limit that names nothing is a limit: one call, as
// before.
func TestWhatIsNoRefusalOfASetting(t *testing.T) {
	for status, text := range map[int]string{
		http.StatusForbidden: "The security token included in the request is invalid.", http.StatusTooManyRequests: "Too many requests, please wait before trying again.",
		http.StatusServiceUnavailable: "Service is unavailable, we serve on a best-effort basis.",
		statusOverloaded:              "Service is offered on a best effort basis; slow down.",
	} {
		a := askClaude(t, true, "us.anthropic.claude-opus-5-6", nil, func(bool, string) (int, string, time.Duration) { return status, text, 0 })
		w := askBridge(a.srv, "/v1/chat/completions", question(markedAndHard, "one"))
		if w.Code == http.StatusOK || len(a.sent) != 1 {
			t.Errorf("%d: status %d after %q", status, w.Code, a.sent)
		}
	}
}
