package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// How long Gemini asks to wait reaches the client of a call that the gateway passes on
// as it came, whole and streamed.
func TestNativeGeminiRefusalsTellHowLongToWait(t *testing.T) {
	const contents, content = `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`, `{"content":{"parts":[{"text":"hi"}]}}`
	for _, tc := range []struct{ action, body, sent, want string }{
		{"generateContent", contents, "12", "12"},
		{"generateContent", contents, "Wed, 21 Oct 2115 07:28:00 GMT", "Wed, 21 Oct 2115 07:28:00 GMT"},
		{"generateContent", contents, "", ""},
		{"generateContent", contents, "soon", ""},
		{"streamGenerateContent?alt=sse", contents, "12", "12"},
		{"countTokens", contents, "12", "12"},
		{"embedContent", content, "12", "12"},
	} {
		t.Run(tc.action+" "+tc.sent, func(t *testing.T) {
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodPost {
					_, _ = io.WriteString(w, `{"models":[]}`)
					return
				}
				w.Header().Set("Content-Type", "application/json")
				if tc.sent != "" {
					w.Header().Set("Retry-After", tc.sent)
				}
				w.WriteHeader(http.StatusTooManyRequests)
				_, _ = io.WriteString(w, `{"error":{"code":429,"message":"slow down","status":"RESOURCE_EXHAUSTED"}}`)
			}))
			t.Cleanup(upstream.Close)
			cfg := config.DefaultConfig()
			cfg.Providers["alpha"] = config.ProviderConfig{BaseURL: upstream.URL, APIKey: "k", APIFormat: "gemini", Models: []string{"gemini-x"}}
			_, gateway := adaptiveServer(t, cfg)
			resp, err := gateway.Client().Post(gateway.URL+"/v1beta/models/gemini-x:"+tc.action, "application/json", strings.NewReader(tc.body))
			if err != nil {
				t.Fatal(err)
			}
			defer resp.Body.Close()
			body, _ := io.ReadAll(resp.Body)
			if resp.StatusCode != http.StatusTooManyRequests || resp.Header.Get("Retry-After") != tc.want {
				t.Errorf("status %d, Retry-After %q, want 429 and %q: %s", resp.StatusCode, resp.Header.Get("Retry-After"), tc.want, body)
			}
		})
	}
}
