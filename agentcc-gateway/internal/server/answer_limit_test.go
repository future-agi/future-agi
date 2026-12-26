package server

import (
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The entries are numbers in a field that the gateway does not know.
var answerOfTooManyEntries = `{"unknown":[` + strings.Repeat("1,", 600_000) + `1]}`

// The provider was paid for an answer of too many entries, as for one that is too
// large, and the caller learns the same about it.
func TestAnAnswerOfTooManyEntriesEndsAsOneThatIsTooLarge(t *testing.T) {
	tooLarge := `{"id":"c1","choices":[{"index":0,"message":{"role":"assistant","content":"` + strings.Repeat("x", 11<<20) + `"}}]}`
	for _, api := range []string{"chat", "messages"} {
		t.Run(api, func(t *testing.T) {
			ends := func(answer string) string {
				g := newManagedTestGateway(t, managedOptIn())
				g.grant(t, "org-m", 1_000_000)
				send := upstreamStream(func(w http.ResponseWriter, _ *http.Request, _ string) {
					w.Header().Set("Content-Type", "application/json")
					_, _ = io.WriteString(w, answer)
				})
				g.managed.responseWith.Store(&send)
				path, body := chargeRequest(api, limitCheapModel, false)
				w := dxRequest(g.srv, http.MethodPost, path, body, map[string]string{"Authorization": "Bearer " + managedOrgKey, "Content-Type": "application/json", "anthropic-version": "2023-06-01"})
				h, account := w.Header(), g.account(t, "org-m")
				if w.Code == http.StatusOK || account.SpentMicros == 0 {
					t.Errorf("HTTP %d, spent %d: %.300s", w.Code, account.SpentMicros, w.Body)
				}
				return fmt.Sprintf("HTTP %d, spent %d, held %d, charge known %s, billable %s", w.Code, account.SpentMicros, account.HeldMicros, h.Get("x-agentcc-charge-known"), h.Get("x-agentcc-charge-billable"))
			}
			if large, many := ends(tooLarge), ends(answerOfTooManyEntries); large != many {
				t.Errorf("too large: %s\ntoo many entries: %s", large, many)
			}
		})
	}
}

func TestAnAnswerOfTooManyEntriesGoesToTheFallback(t *testing.T) {
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		w.Header().Set("Content-Type", "application/json")
		if strings.Contains(string(body), `"org-model-2"`) {
			fmt.Fprint(w, `{"id":"c1","object":"chat.completion","model":"org-model-2","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}`)
			return
		}
		fmt.Fprint(w, answerOfTooManyEntries)
	}))
	defer up.Close()
	srv := r7Gateway(t, map[string]r7Op{"alpha": {&r7Upstream{Server: up}, []string{"org-model", "org-model-2"}}}, nil)
	r7Push(t, srv, r7OrgA, `{`+r7FallbackProviders+`,"routing":{"model_fallbacks":{"org-model":["org-model-2"]}}}`)
	if code, body, _ := r7Chat(t, srv, r7CustA, "org-model", false); code != http.StatusOK || !strings.Contains(body, `"content":"ok"`) {
		t.Errorf("HTTP %d: %.300s", code, body)
	}
}

// A relayed answer or event that has too many entries ends the call too, though the
// gateway only reads the usage from it.
func TestARelayedAnswerOfTooManyEntriesEnds(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		for _, tc := range []struct{ name, provider, model, path, body string }{
			{"messages", "anthropic", "anthropic/claude-haiku-4-5", "/v1/messages", `{"model":"anthropic/claude-haiku-4-5","max_tokens":9,"stream":%v,"messages":[{"role":"user","content":"hi"}]}`},
			{"responses", "openai", "openai/gpt-4o-mini", "/v1/responses", `{"model":"openai/gpt-4o-mini","stream":%v,"input":"hi"}`},
		} {
			t.Run(tc.name, func(t *testing.T) {
				up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if r.Method != http.MethodPost {
						fmt.Fprint(w, `{"data":[]}`)
						return
					}
					if stream {
						w.Header().Set("Content-Type", "text/event-stream")
						fmt.Fprint(w, "data: ", answerOfTooManyEntries, "\n\n")
						return
					}
					w.Header().Set("Content-Type", "application/json")
					fmt.Fprint(w, answerOfTooManyEntries)
				}))
				defer up.Close()
				g := newOKGateway(t, func(cfg *config.Config, _ *tenant.OrgConfig) {
					p := cfg.Providers[tc.provider]
					p.BaseURL = up.URL
					cfg.Providers[tc.provider] = p
				})
				w := g.send(t, tc.path, "application/json", []byte(fmt.Sprintf(tc.body, stream)))
				if strings.Contains(w.Body.String(), "1,1,1") || !strings.Contains(w.Body.String(), "more entries than the gateway reads") {
					t.Errorf("HTTP %d: %.300s", w.Code, w.Body)
				}
			})
		}
	})
}

func TestTheAudioOfOneSpeechAnswerHasALimit(t *testing.T) {
	for size, want := range map[int]int{maxSpeechAnswerBytes: http.StatusOK, maxSpeechAnswerBytes + 1: http.StatusBadGateway} {
		t.Run(fmt.Sprint(want), func(t *testing.T) {
			up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodPost {
					fmt.Fprint(w, `{"data":[]}`)
					return
				}
				w.Header().Set("Content-Type", "audio/mpeg")
				_, _ = w.Write(make([]byte, size))
			}))
			defer up.Close()
			g := newOKGateway(t, func(cfg *config.Config, _ *tenant.OrgConfig) {
				p := cfg.Providers["openai"]
				p.BaseURL = up.URL
				cfg.Providers["openai"] = p
			})
			w := g.send(t, "/v1/audio/speech", "application/json", []byte(`{"model":"openai/tts-1","input":"hi","voice":"alloy"}`))
			if w.Code != want || want == http.StatusOK && w.Body.Len() != size {
				t.Errorf("%d bytes of audio: HTTP %d with %d bytes: %.200s", size, w.Code, w.Body.Len(), w.Body)
			}
		})
	}
}

// An answer of more levels than encoding/json reads is redacted whole.
func TestTheWalkOverAnAnswerHasAnEnd(t *testing.T) {
	nested := func(levels int) []byte {
		return []byte(strings.Repeat(`{"a":`, levels) + `{"error":"x"}` + strings.Repeat("}", levels))
	}
	if spans, ok := answerErrorSpans(nested(9_000), isAnswerErrorKey); !ok || len(spans) != 1 {
		t.Errorf("9,000 levels: %d errors, %v", len(spans), ok)
	}
	if _, ok := answerErrorSpans(nested(11_000), isAnswerErrorKey); ok {
		t.Error("11,000 levels were walked")
	}
}

func TestReplaceEventData(t *testing.T) {
	for _, tc := range []struct{ raw, data, want string }{
		{"event: a\ndata: 1\r\ndata:2\n\n", "x\ny", "event: a\ndata: x\r\ndata:y\n\n"},
		{"data: 1\n\n", "", "data: \n\n"},
		{"data: 1\n\n", "x\ny", ""},
		{"data: 1\ndata: 2\n\n", "x", ""},
	} {
		got, ok := replaceEventData([]byte(tc.raw), []byte(tc.data))
		if ok != (tc.want != "") || string(got) != tc.want {
			t.Errorf("%q with %q: %q, %v", tc.raw, tc.data, got, ok)
		}
	}
}
