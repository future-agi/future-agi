package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"testing"
)

// A request that a model server refuses in a JSON form of its own is the caller's
// mistake: it keeps the provider's status, so no client sends it again.
func TestARefusedRequestKeepsItsStatus(t *testing.T) {
	const detail = `{"detail":"Unsupported parameter: metadata"}`
	for _, tc := range []struct {
		status, want int
		body, kind   string
	}{
		{http.StatusBadRequest, http.StatusBadRequest, detail, "invalid_request_error"},
		{http.StatusUnprocessableEntity, http.StatusUnprocessableEntity, `{"detail":[{"loc":["body","n"],"msg":"wrong"}]}`, "invalid_request_error"},
		{http.StatusRequestEntityTooLarge, http.StatusRequestEntityTooLarge, `{"message":"too long"}`, "invalid_request_error"},
		{http.StatusNotFound, http.StatusBadGateway, detail, "upstream_error"},
		{http.StatusBadRequest, http.StatusBadGateway, `<html>bad gateway page</html>`, "upstream_error"},
	} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%d %s, stream %v", tc.status, tc.body, stream), func(t *testing.T) {
				srv := dxNativeGatewayReply(t, "openai", tc.status, tc.body)
				body := fmt.Sprintf(`{"model":"gpt-probe","messages":[{"role":"user","content":"hi"}],"stream":%v}`, stream)
				w := dxRequest(srv, http.MethodPost, "/v1/chat/completions", body, map[string]string{"Authorization": "Bearer sk-agentcc-dx-native"})
				code, meta := dxR4Evidence(t, w, false)
				if w.Code != tc.want || code != fmt.Sprintf("provider_%d", tc.status) || dxR4Error(t, w)["type"] != tc.kind || meta["provider_status"] != float64(tc.status) {
					t.Fatalf("answer %d, want %d: %s", w.Code, tc.want, w.Body)
				}
			})
		}
	}
}

// A provider in OpenAI's format that has too many requests can say so in a JSON form of its
// own, as Mistral does: the caller gets the 429 and the time to wait, on every way in. A body
// that says nothing, or is no JSON, can come from something on the way, and stays a 502.
func TestAProvidersRateLimitKeepsItsStatus(t *testing.T) {
	const messages = `"messages":[{"role":"user","content":"hi"}]`
	for _, format := range []string{"openai", "azure"} {
		for answer, limited := range map[string]bool{
			`{"object":"error","message":"Rate limit exceeded","type":"rate_limited","param":null,"code":"1300","raw_status_code":429}`: true, // Mistral's, from its error glossary
			`{"message":"Rate limit for this API key exceeded"}`:                                                                        true,
			`{"detail":"Too many requests"}`:                                                                                            true,
			`{"error":"Too many requests"}`:                                                                                             true,
			`{"error":{"message":"Rate limit reached"}}`:                                                                                true, // OpenAI's own form
			`<html><h1>429 Too Many Requests</h1></html>`:                                                                               false,
			`{}`: false,
			``:   false,
		} {
			srv := dxNativeGatewayReply(t, format, http.StatusTooManyRequests, answer, "Retry-After", "7")
			for path, body := range map[string]string{
				"/v1/chat/completions": `{"model":"gpt-probe",` + messages + `}`,
				"/v1/messages":         `{"model":"gpt-probe","max_tokens":5,` + messages + `}`,
				"/v1/responses":        `{"model":"gpt-probe","input":"hi"}`,
			} {
				for _, stream := range []bool{false, true} {
					t.Run(fmt.Sprintf("%s, %s, %s, stream %v", format, answer, path, stream), func(t *testing.T) {
						asked := body
						if stream {
							asked = strings.Replace(asked, "{", `{"stream":true,`, 1)
						}
						w := dxRequest(srv, http.MethodPost, path, asked, map[string]string{"Authorization": "Bearer sk-agentcc-dx-native"})
						var got struct{ Error struct{ Type string } }
						if err := json.Unmarshal(w.Body.Bytes(), &got); err != nil || w.Header().Get("Retry-After") != "7" {
							t.Fatalf("wait %q, %v: %s", w.Header().Get("Retry-After"), err, w.Body)
						}
						if is := w.Code == http.StatusTooManyRequests && (got.Error.Type == "rate_limit_error" || strings.Contains(answer, `"Rate limit reached"`)); is != limited || !limited && w.Code != http.StatusBadGateway {
							t.Fatalf("answer %d: %s", w.Code, w.Body)
						}
					})
				}
			}
		}
	}
}
