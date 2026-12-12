package server

// An upstream error body the adapter cannot parse (a proxy's HTML page, say)
// becomes the error message the client reads, cut to 500 bytes. When the cut
// lands inside a credential URL's userinfo, before its "@", what is left no
// longer reads as a credential, so it must be redacted before it is cut. The
// client must not read any part of the secret; the status, the error's type
// and code, and the text before the URL are as before.

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
)

// f2tRouteBody is an HTML error page whose 500-byte cut keeps url[:keep].
func f2tRouteBody(url string, keep int) string {
	lead := "<html><body>proxy error: "
	return lead + strings.Repeat("x", 500-len(lead)-1-keep) + " " + url + " failed</body></html>"
}

func f2tRoutePost(t *testing.T, gatewayURL, path, body string) (int, string) {
	t.Helper()
	req, err := http.NewRequest(http.MethodPost, gatewayURL+path, strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("request: %v", err)
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatalf("read: %v", err)
	}
	return resp.StatusCode, string(raw)
}

// f2tRouteError is the type and code of the error answer raw.
func f2tRouteError(t *testing.T, raw string) (string, string, string) {
	t.Helper()
	var answer struct {
		Error struct {
			Type    string `json:"type"`
			Code    any    `json:"code"`
			Message string `json:"message"`
		} `json:"error"`
	}
	if err := json.Unmarshal([]byte(raw), &answer); err != nil {
		t.Fatalf("not a JSON error answer: %v: %q", err, raw)
	}
	code, _ := json.Marshal(answer.Error.Code)
	return answer.Error.Type, string(code), answer.Error.Message
}

func TestFinal2TruncateRawUpstreamBodyThroughRouter(t *testing.T) {
	var page atomic.Pointer[string]
	none := "<html><body>not found</body></html>"
	page.Store(&none) // for any call the gateway makes before a case sets it
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "text/html")
		w.WriteHeader(http.StatusBadRequest)
		_, _ = io.WriteString(w, *page.Load())
	}))
	t.Cleanup(upstream.Close)
	gateway := streamingGateway(t, upstream.URL)

	routes := []struct{ name, path, body string }{
		{"openai chat", "/v1/chat/completions", `{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`},
		{"openai chat stream", "/v1/chat/completions", `{"model":"gpt-4o","stream":true,"messages":[{"role":"user","content":"hi"}]}`},
		{"openai responses", "/v1/responses", `{"model":"gpt-4o","input":"hi"}`},
		{"anthropic chat", "/v1/chat/completions", `{"model":"claude-sonnet-5-5","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`},
		{"gemini chat", "/v1/chat/completions", `{"model":"gemini-3.7-flash","messages":[{"role":"user","content":"hi"}]}`},
	}
	creds := []struct {
		name, url, secret string
		keep              int
	}{
		{"userinfo password", "https://svc:SYNTHPASSWORDLONGVALUE@provider.invalid/v1", "SYNTHPASSWORDLONGVALUE", 22},
		{"userinfo token only", "https://SYNTHUSERONLYTOKENVALUE@provider.invalid/v1", "SYNTHUSERONLYTOKENVALUE", 20},
		{"userinfo bad escape", "https://svc:SYNTH%zzBADESCAPEVALUE@provider.invalid/v1", "SYNTH%zzBADESCAPEVALUE", 24},
	}
	for _, route := range routes {
		for _, cred := range creds {
			t.Run(route.name+"/"+cred.name, func(t *testing.T) {
				leak := f2tRouteBody(cred.url, cred.keep)
				plain := strings.Replace(leak, cred.secret, strings.Repeat("z", len(cred.secret)), 1)

				page.Store(&plain)
				controlStatus, controlRaw := f2tRoutePost(t, gateway, route.path, route.body)
				page.Store(&leak)
				status, raw := f2tRoutePost(t, gateway, route.path, route.body)

				if status != controlStatus {
					t.Errorf("status %d, want %d", status, controlStatus)
				}
				typ, code, message := f2tRouteError(t, raw)
				controlType, controlCode, controlMessage := f2tRouteError(t, controlRaw)
				if typ != controlType || code != controlCode {
					t.Errorf("type %q code %s, want type %q code %s", typ, code, controlType, controlCode)
				}
				if !strings.Contains(controlMessage, "<html><body>proxy error: xxx") {
					t.Fatalf("control message %q does not carry the upstream body", controlMessage)
				}
				if !strings.Contains(message, "<html><body>proxy error: xxx") {
					t.Errorf("message %q lost the upstream body", message)
				}
				if strings.Contains(raw, cred.secret[:6]) {
					t.Errorf("client reads part of the secret: ...%s", raw[strings.Index(raw, cred.secret[:6])-20:])
				}
			})
		}
	}
}
