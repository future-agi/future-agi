package server

import (
	"bytes"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
)

// messagesKeyServer runs Secret Detection as a blocking input rule in front of
// a native Anthropic provider (claude-sonnet-5-5) and a translated OpenAI one
// (gpt-5.5). Both point at one upstream, which also answers count_tokens,
// counts generation calls and keeps the body of the last request it got.
func messagesKeyServer(t *testing.T) (*Server, *dialectUpstream, func() []byte) {
	t.Helper()
	up := &dialectUpstream{reply: "ok"}
	var mu sync.Mutex
	var forwarded []byte
	upSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		if r.Method == http.MethodPost {
			mu.Lock()
			forwarded = body
			mu.Unlock()
		}
		if r.Method == http.MethodPost && r.URL.Path == "/v1/messages/count_tokens" {
			w.Header().Set("Content-Type", "application/json")
			fmt.Fprint(w, `{"input_tokens":5}`)
			return
		}
		// dialectUpstream reads the body again.
		r.Body = io.NopCloser(bytes.NewReader(body))
		up.ServeHTTP(w, r)
	}))
	t.Cleanup(upSrv.Close)
	srv := guardrailServer(t, upSrv, "pre")
	return srv, up, func() []byte {
		mu.Lock()
		defer mu.Unlock()
		return forwarded
	}
}

func postRepeatedKeyMessages(srv *Server, path, body string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("anthropic-version", "2023-06-01")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	return w
}

// checkMessagesBodyRefusal fails unless w is a 400 Anthropic
// invalid_request_error carrying code and message exactly, with the marker
// value nowhere in it.
func checkMessagesBodyRefusal(t *testing.T, w *httptest.ResponseRecorder, code, message string) {
	t.Helper()
	got := decodeAnthropicError(t, w.Body.String())
	gotCode := ""
	if got.Error.Code != nil {
		gotCode = *got.Error.Code
	}
	if w.Code != http.StatusBadRequest || got.Error.Type != "invalid_request_error" || gotCode != code || got.Error.Message != message {
		t.Fatalf("status %d, error %s %s %q; want 400 invalid_request_error %s %q", w.Code, got.Error.Type, gotCode, got.Error.Message, code, message)
	}
	if strings.Contains(w.Body.String(), bodyRefusalMarker) {
		t.Fatalf("refusal names a value from the body: %s", w.Body.String())
	}
}

// Guardrails read the last value of a repeated key, matching keys in any case,
// and a provider may act on the first. Each body puts a secret, or a second
// value, where only a reader keeping the first would find it. Every one is
// refused with 400 before inspection, streamed or not, and nothing reaches the
// upstream.
func TestMessagesRefusesRepeatedKeys(t *testing.T) {
	secret := "deploy with " + awsKey
	clean := `{"role":"user","content":"deploy it"}`
	cases := []struct{ name, model, rest string }{
		{"native/messages twice", "claude-sonnet-5-5",
			`"messages":[{"role":"user","content":"` + secret + `"}],"messages":[` + clean + `]}`},
		{"native/content twice in one message", "claude-sonnet-5-5",
			`"messages":[{"role":"user","content":"` + secret + `","content":"deploy it"}]}`},
		{"native/messages twice, differing only in case", "claude-sonnet-5-5",
			`"messages":[{"role":"user","content":"` + secret + `"}],"Messages":[` + clean + `]}`},
		{"native/content twice in one message, differing only in case", "claude-sonnet-5-5",
			`"messages":[{"role":"user","content":"` + secret + `","Content":"deploy it"}]}`},
		{"native/messages twice, one escaped", "claude-sonnet-5-5",
			`"messages":[{"role":"user","content":"` + secret + `"}],"` + genaiUnicodeEscaped("m") + `essages":[` + clean + `]}`},
		{"native/text twice in one block", "claude-sonnet-5-5",
			`"messages":[{"role":"user","content":[{"type":"text","text":"` + secret + `","text":"deploy it"}]}]}`},
		{"native/system twice", "claude-sonnet-5-5",
			`"system":"` + secret + `","system":"be brief","messages":[` + clean + `]}`},
		{"translated/messages twice", "gpt-5.5",
			`"messages":[{"role":"user","content":"` + secret + `"}],"messages":[` + clean + `]}`},
	}
	srv, up, forwarded := messagesKeyServer(t)
	for _, stream := range []bool{false, true} {
		for _, tc := range cases {
			t.Run(fmt.Sprintf("stream=%v/%s", stream, tc.name), func(t *testing.T) {
				body := fmt.Sprintf(`{"model":%q,"max_tokens":16,"stream":%v,`, tc.model, stream) + tc.rest
				w := postRepeatedKeyMessages(srv, "/v1/messages", body)
				got := decodeAnthropicError(t, w.Body.String())
				if w.Code != http.StatusBadRequest || got.Error.Type != "invalid_request_error" || !strings.Contains(got.Error.Message, "repeats the JSON key") {
					t.Fatalf("status %d, error %s %q; want 400 invalid_request_error for a repeated key", w.Code, got.Error.Type, got.Error.Message)
				}
				if n := up.served(); n != 0 || forwarded() != nil {
					t.Fatalf("upstream called %d times; want none for a refused request", n)
				}
			})
		}
	}
}

// count_tokens forwards the body as sent after routing on a parse of it that
// keeps the last value of a repeated key, so a repeated key is refused there
// too, before anything is sent.
func TestMessagesCountTokensRefusesRepeatedKeys(t *testing.T) {
	for _, tc := range []struct{ name, body string }{
		{"messages twice", `{"model":"claude-sonnet-5-5","messages":[{"role":"user","content":"first"}],"messages":[{"role":"user","content":"second"}]}`},
		{"model twice, differing only in case", `{"model":"claude-sonnet-5-5","Model":"claude-sonnet-5-5","messages":[{"role":"user","content":"first"}]}`},
		{"content twice in one message", `{"model":"claude-sonnet-5-5","messages":[{"role":"user","content":"first","content":"second"}]}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv, _, forwarded := messagesKeyServer(t)
			w := postRepeatedKeyMessages(srv, "/v1/messages/count_tokens", tc.body)
			got := decodeAnthropicError(t, w.Body.String())
			if w.Code != http.StatusBadRequest || got.Error.Type != "invalid_request_error" || !strings.Contains(got.Error.Message, "repeats the JSON key") {
				t.Fatalf("status %d, error %s %q; want 400 invalid_request_error for a repeated key", w.Code, got.Error.Type, got.Error.Message)
			}
			if body := forwarded(); body != nil {
				t.Fatalf("upstream got a body for a refused request: %s", body)
			}
		})
	}
}

// A body without a repeated key is forwarded byte for byte as sent, its
// whitespace, escapes and number spelling included, while the same keys recur
// in sibling objects and at different depths. The same body naming one key a
// second time, in another case, is refused and not sent at all.
func TestMessagesForwardsUniqueKeyBodyAsSent(t *testing.T) {
	tail := `
  "system": "be brief",
  "messages": [
    {"role": "user", "content": [{"type": "text", "text": "first"}, {"type": "text", "text": "second"}]},
    {"role": "assistant", "content": [{"type": "text", "text": "reply"}]},
    {"role": "user", "content": "` + genaiUnicodeEscaped("h") + `ello"}
  ],
  "metadata": {"user_id": "u-1"},
  "temperature": 0.50
}`
	for _, tc := range []struct{ name, path, head string }{
		{"messages", "/v1/messages", `{"model": "claude-sonnet-5-5", "max_tokens": 16, "stream":false,`},
		{"messages streamed", "/v1/messages", `{"model": "claude-sonnet-5-5", "max_tokens": 16, "stream":true,`},
		{"count_tokens", "/v1/messages/count_tokens", `{"model": "claude-sonnet-5-5",`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv, _, forwarded := messagesKeyServer(t)
			body := tc.head + tail
			w := postRepeatedKeyMessages(srv, tc.path, body)
			if w.Code != http.StatusOK {
				t.Fatalf("status %d; want 200: %s", w.Code, w.Body.String())
			}
			if got := forwarded(); !bytes.Equal(got, []byte(body)) {
				t.Fatalf("upstream got a different body:\n%s\nwant:\n%s", got, body)
			}
			repeated := tc.head + `"Metadata": {"user_id": "u-2"},` + tail
			checkMessagesBodyRefusal(t, postRepeatedKeyMessages(srv, tc.path, repeated), "repeated_json_key", "request repeats the JSON key metadata")
			if got := forwarded(); !bytes.Equal(got, []byte(body)) {
				t.Fatalf("upstream got a body for a refused request:\n%s", got)
			}
		})
	}
}

// messagesBodyRefusalCases are bodies refused before they are read for
// anything else, each with the code and the exact message it is refused with.
// Only a repeated key's message names anything from the body, and that is the
// key's path.
var messagesBodyRefusalCases = []struct{ name, body, code, message string }{
	{"repeated key", `{"model":"claude-sonnet-5-5","max_tokens":16,"messages":[{"role":"user","content":"` + bodyRefusalMarker + `"}],"Messages":[{"role":"user","content":"deploy it"}]}`,
		"repeated_json_key", "request repeats the JSON key Messages"},
	{"repeated key in a message", `{"model":"claude-sonnet-5-5","max_tokens":16,"messages":[{"role":"user","content":"` + bodyRefusalMarker + `","content":"deploy it"}]}`,
		"repeated_json_key", "request repeats the JSON key messages[0].content"},
	{"malformed", `{"model":"claude-sonnet-5-5","max_tokens":16,"messages":[{"role":"user","content":"` + bodyRefusalMarker + `"}]`,
		"malformed_json", "request body is not valid JSON"},
	{"trailing data", `{"model":"claude-sonnet-5-5","max_tokens":16,"messages":[{"role":"user","content":"deploy it"}]} "` + bodyRefusalMarker + `"`,
		"trailing_json_data", "request body has data after its JSON value"},
	{"nested too deeply", `{"model":"claude-sonnet-5-5","max_tokens":16,"metadata":` + strings.Repeat(`{"a":`, 200) + `"` + bodyRefusalMarker + `"` + strings.Repeat("}", 200) + `}`,
		"json_too_deep", "request JSON is nested too deeply"},
}

// Messages and count_tokens answer a refused body with a 400 Anthropic
// invalid_request_error, its code and its own message, and nothing reaches the
// upstream.
func TestMessagesBodyRefusalMessages(t *testing.T) {
	srv, up, forwarded := messagesKeyServer(t)
	for _, path := range []string{"/v1/messages", "/v1/messages/count_tokens"} {
		for _, tc := range messagesBodyRefusalCases {
			t.Run(path+"/"+tc.name, func(t *testing.T) {
				checkMessagesBodyRefusal(t, postRepeatedKeyMessages(srv, path, tc.body), tc.code, tc.message)
				if n := up.served(); n != 0 || forwarded() != nil {
					t.Fatalf("upstream called %d times; want none for a refused body", n)
				}
			})
		}
	}
}

// The body is checked before the model is looked up: a refused body to a model
// no provider serves gets the body's 400, not the model's own answer.
func TestMessagesRefusesRepeatedKeyBeforeModelLookup(t *testing.T) {
	const unmapped = "unmapped-model-for-refusal"
	clean := `{"model":"` + unmapped + `","max_tokens":16,"messages":[{"role":"user","content":"deploy it"}]}`
	repeat := `{"model":"` + unmapped + `","max_tokens":16,"messages":[{"role":"user","content":"` + bodyRefusalMarker + `","content":"deploy it"}]}`
	srv, up, forwarded := messagesKeyServer(t)
	for _, path := range []string{"/v1/messages", "/v1/messages/count_tokens"} {
		t.Run(path, func(t *testing.T) {
			// Control: with a clean body the model is not found.
			w := postRepeatedKeyMessages(srv, path, clean)
			if w.Code < http.StatusBadRequest || w.Code == http.StatusBadRequest || strings.Contains(w.Body.String(), "repeats the JSON key") {
				t.Fatalf("clean body to an unmapped model: status %d; want the model's own error: %s", w.Code, w.Body.String())
			}
			checkMessagesBodyRefusal(t, postRepeatedKeyMessages(srv, path, repeat), "repeated_json_key", "request repeats the JSON key messages[0].content")
			if n := up.served(); n != 0 || forwarded() != nil {
				t.Fatalf("upstream called %d times; want none", n)
			}
		})
	}
}

// A selected blocking input policy makes the release boundary replace any
// error it cannot vouch for with a generic one. A body refusal is raised by
// the gateway and names no value, so on /v1/messages it keeps its status, code
// and message there, and nothing is dispatched.
func TestMessagesBodyRefusalsKeepTheirMessageUnderSelectedInputPolicy(t *testing.T) {
	const unmapped = "unmapped-model-for-refusal"
	srv, calls := projectionR3Server(t, "pre", "enforce", "")
	t.Run("control", func(t *testing.T) {
		// The unmapped model's own error quotes its name; here it is replaced,
		// which shows the boundary is in force.
		w := routeR2Send(srv, "/v1/messages", `{"model":"`+unmapped+`","max_tokens":16,"messages":[{"role":"user","content":"deploy it"}]}`, "a")
		if w.Code < http.StatusBadRequest || w.Code == http.StatusBadRequest || strings.Contains(w.Body.String(), unmapped) {
			t.Fatalf("status %d; want a replaced error without the model name: %s", w.Code, w.Body.String())
		}
	})
	for _, tc := range messagesBodyRefusalCases {
		t.Run(tc.name, func(t *testing.T) {
			checkMessagesBodyRefusal(t, routeR2Send(srv, "/v1/messages", tc.body, "a"), tc.code, tc.message)
			if n := calls.Load(); n != 0 {
				t.Fatalf("upstream called %d times; want none for a refused body", n)
			}
		})
	}
	t.Run("unmapped model", func(t *testing.T) {
		repeat := `{"model":"` + unmapped + `","max_tokens":16,"messages":[{"role":"user","content":"` + bodyRefusalMarker + `","content":"deploy it"}]}`
		checkMessagesBodyRefusal(t, routeR2Send(srv, "/v1/messages", repeat, "a"), "repeated_json_key", "request repeats the JSON key messages[0].content")
		if n := calls.Load(); n != 0 {
			t.Fatalf("upstream called %d times; want none for a refused body", n)
		}
	})
}
