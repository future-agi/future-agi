package server

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// Google's SDK asks for /v1 when its user names no version. The call is served as
// the one under /v1beta, with the key where that API has it, and is gated the same.
// Nothing else under /v1/models changes.
func TestGoogleSDKWithoutAVersionIsServed(t *testing.T) {
	const model = "/models/gemini/gemini-2.0-flash:generateContent"
	google := map[string]string{"x-goog-api-key": okOrgKey}
	for _, tc := range []struct {
		name, method, path string
		headers            map[string]string
		want               int
		host, call, says   string
	}{
		{"v1", "POST", "/v1" + model, google, 200, "gemini", "/v1beta/models/{id}:generateContent gemini-2.0-flash", `"candidates"`},
		{"v1beta", "POST", "/v1beta" + model, google, 200, "gemini", "/v1beta/models/{id}:generateContent gemini-2.0-flash", `"candidates"`},
		{"the key in the address", "POST", "/v1" + model + "?key=" + okOrgKey, nil, 200, "gemini", "/v1beta/models/{id}:generateContent gemini-2.0-flash", `"candidates"`},
		{"a stream from another provider", "POST", "/v1/models/openai/gpt-4o-mini:streamGenerateContent?alt=sse", google, 200, "openai", "/v1/chat/completions gpt-4o-mini", `"candidates"`},
		{"escaped", "POST", "/v1/models/openai%2Fgpt-4o-mini:generateContent", google, 200, "openai", "/v1/chat/completions gpt-4o-mini", `"candidates"`},
		{"no key", "POST", "/v1" + model, nil, 401, "gemini", "", `"status":"UNAUTHENTICATED"`},
		{"a wrong key", "POST", "/v1" + model, map[string]string{"x-goog-api-key": "sk-wrong"}, 401, "gemini", "", `"status":"UNAUTHENTICATED"`},
		{"no action of Google's", "POST", "/v1/models/gemini-2.0-flash:tune", map[string]string{"Authorization": "Bearer " + okOrgKey}, 405, "gemini", "", ""},
		{"another spelling of the path", "POST", "/v1//models/gemini-2.0-flash:generateContent", map[string]string{"Authorization": "Bearer " + okOrgKey}, 404, "gemini", "", ""},
		{"OpenAI's model list", "GET", "/v1/models", map[string]string{"Authorization": "Bearer " + okOrgKey}, 200, "gemini", "", `"object":"list"`},
		{"one model of it", "GET", "/v1/models/gemini/gemini-2.0-flash", map[string]string{"Authorization": "Bearer " + okOrgKey}, 200, "gemini", "", `"object":"model"`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := newOKGateway(t)
			r := httptest.NewRequest(tc.method, tc.path, strings.NewReader(okGenAI))
			if tc.method == http.MethodGet {
				r = httptest.NewRequest(tc.method, tc.path, nil)
			}
			r.Header.Set("Content-Type", "application/json")
			for k, v := range tc.headers {
				r.Header.Set(k, v)
			}
			w := httptest.NewRecorder()
			g.srv.httpServer.Handler.ServeHTTP(w, r)
			if w.Code != tc.want || !strings.Contains(w.Body.String(), tc.says) {
				t.Errorf("status = %d, want %d with %s: %s", w.Code, tc.want, tc.says, w.Body)
			}
			seen, _ := g.hosts[tc.host].calls()
			if got := strings.Join(seen, ", "); got != tc.call {
				t.Errorf("%s was called %q, want %q", tc.host, got, tc.call)
			}
			if want, _, _ := strings.Cut(tc.path, "?"); r.URL.EscapedPath() != want {
				t.Errorf("the caller's request now has the path %s", r.URL.EscapedPath())
			}
		})
	}
}
