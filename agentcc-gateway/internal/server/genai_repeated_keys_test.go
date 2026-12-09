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

// repeatedKeyServer runs Secret Detection as a blocking input rule in front of
// a native Gemini provider (gemini-3.8-flash) and a translated OpenAI one
// (gpt-5.5). Both point at one upstream, which counts generation calls and
// keeps the body of the last one.
func repeatedKeyServer(t *testing.T) (*Server, *dialectUpstream, func() []byte) {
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

func postGenAI(srv *Server, model, action, body string) *httptest.ResponseRecorder {
	path := "/v1beta/models/" + model + ":" + action
	if action == "streamGenerateContent" {
		path += "?alt=sse"
	}
	req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	return w
}

// genaiUnicodeEscaped spells every character of s as a JSON unicode escape: a
// backslash, the letter u and four hex digits.
func genaiUnicodeEscaped(s string) string {
	var b strings.Builder
	for _, r := range s {
		fmt.Fprintf(&b, "%cu%04x", rune(0x5c), r)
	}
	return b.String()
}

// Guardrails read the last value of a repeated key, and a provider may act on
// the first. Each body puts a secret, or a second value, where only a reader
// keeping the first would find it. Every one is refused with 400 before
// inspection, and nothing reaches the upstream.
func TestGenAIRefusesRepeatedKeys(t *testing.T) {
	if got, want := genaiUnicodeEscaped("c"), string(rune(0x5c))+"u0063"; got != want {
		t.Fatalf("genaiUnicodeEscaped(c) = %q, want %q", got, want)
	}
	secret := "deploy with " + awsKey
	clean := `{"role":"user","parts":[{"text":"deploy it"}]}`
	cases := []struct{ name, model, body string }{
		{"native/contents twice", "gemini-3.8-flash",
			`{"contents":[{"role":"user","parts":[{"text":"` + secret + `"}]}],"contents":[` + clean + `]}`},
		{"native/text twice in one part", "gemini-3.8-flash",
			`{"contents":[{"role":"user","parts":[{"text":"` + secret + `","text":"deploy it"}]}]}`},
		{"native/contents twice, differing only in case", "gemini-3.8-flash",
			`{"contents":[{"role":"user","parts":[{"text":"` + secret + `"}]}],"Contents":[` + clean + `]}`},
		{"native/text twice in one part, differing only in case", "gemini-3.8-flash",
			`{"contents":[{"role":"user","parts":[{"text":"` + secret + `","Text":"deploy it"}]}]}`},
		{"native/contents twice, one escaped", "gemini-3.8-flash",
			`{"contents":[{"role":"user","parts":[{"text":"` + secret + `"}]}],"` + genaiUnicodeEscaped("c") + `ontents":[` + clean + `]}`},
		{"native/systemInstruction twice", "gemini-3.8-flash",
			`{"systemInstruction":{"parts":[{"text":"` + secret + `"}]},"systemInstruction":{"parts":[{"text":"be brief"}]},"contents":[` + clean + `]}`},
		{"native/generationConfig field twice", "gemini-3.8-flash",
			`{"contents":[` + clean + `],"generationConfig":{"temperature":0.1,"temperature":0.2}}`},
		{"translated/contents twice", "gpt-5.5",
			`{"contents":[{"role":"user","parts":[{"text":"` + secret + `"}]}],"contents":[` + clean + `]}`},
		{"native/function call arguments differing only in case", "gemini-3.8-flash",
			`{"contents":[{"role":"user","parts":[{"text":"look it up"}]},{"role":"model","parts":[{"functionCall":{"name":"lookup","args":{"q":"` + secret + `","Q":"first"}}}]},{"role":"user","parts":[{"functionResponse":{"name":"lookup","response":{"r":"sunny"}}}]}]}`},
		{"translated/function call argument twice", "gpt-5.5",
			`{"contents":[{"role":"user","parts":[{"text":"look it up"}]},{"role":"model","parts":[{"functionCall":{"name":"lookup","args":{"q":"first","q":"second"}}}]},{"role":"user","parts":[{"functionResponse":{"name":"lookup","response":{"r":"sunny"}}}]}]}`},
	}
	srv, up, forwarded := repeatedKeyServer(t)
	for _, action := range []string{"generateContent", "streamGenerateContent"} {
		for _, tc := range cases {
			t.Run(action+"/"+tc.name, func(t *testing.T) {
				w := postGenAI(srv, tc.model, action, tc.body)
				if w.Code != http.StatusBadRequest || !strings.Contains(w.Body.String(), "INVALID_ARGUMENT") || !strings.Contains(w.Body.String(), "repeats the JSON key") {
					t.Fatalf("status %d; want 400 INVALID_ARGUMENT for a repeated key: %s", w.Code, w.Body.String())
				}
				if n := up.served(); n != 0 || forwarded() != nil {
					t.Fatalf("upstream called %d times; want none for a refused request", n)
				}
			})
		}
	}
}

// embedContent and countTokens forward the body as sent and bill on a parse of
// it, so a repeated key is refused there too, before anything is sent.
func TestGenAINativeOnlyActionsRefuseRepeatedKeys(t *testing.T) {
	body := `{"content":{"parts":[{"text":"first"}]},"content":{"parts":[{"text":"second"}]}}`
	for _, action := range []string{"embedContent", "countTokens"} {
		t.Run(action, func(t *testing.T) {
			srv, _, forwarded := repeatedKeyServer(t)
			w := postGenAI(srv, "gemini-3.8-flash", action, body)
			if w.Code != http.StatusBadRequest || !strings.Contains(w.Body.String(), "repeats the JSON key") {
				t.Fatalf("status %d; want 400 for a repeated key: %s", w.Code, w.Body.String())
			}
			if got := forwarded(); got != nil {
				t.Fatalf("upstream got a body for a refused request: %s", got)
			}
		})
	}
}

// A body without a repeated key is forwarded byte for byte as sent, its
// whitespace, escapes and number spelling included, while the same keys recur
// in sibling objects and at different depths.
func TestGenAINativeForwardsUniqueKeyBodyAsSent(t *testing.T) {
	body := `{
  "systemInstruction": {"parts": [{"text": "be brief"}]},
  "contents": [
    {"role": "user", "parts": [{"text": "first"}, {"text": "second"}]},
    {"role": "model", "parts": [{"text": "reply"}]},
    {"role": "user", "parts": [{"text": "` + genaiUnicodeEscaped("h") + `ello"}]}
  ],
  "generationConfig": {"temperature": 0.50, "maxOutputTokens": 16}
}`
	for _, action := range []string{"generateContent", "streamGenerateContent"} {
		t.Run(action, func(t *testing.T) {
			srv, up, forwarded := repeatedKeyServer(t)
			w := postGenAI(srv, "gemini-3.8-flash", action, body)
			if w.Code != http.StatusOK || up.served() != 1 {
				t.Fatalf("status %d, upstream calls %d; want 200 and one: %s", w.Code, up.served(), w.Body.String())
			}
			if got := forwarded(); !bytes.Equal(got, []byte(body)) {
				t.Fatalf("upstream got a different body:\n%s\nwant:\n%s", got, body)
			}
		})
	}
}
