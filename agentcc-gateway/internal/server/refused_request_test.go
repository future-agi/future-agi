package server

import (
	"fmt"
	"net/http"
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
