package server

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// When Azure says how long to wait, the caller is told, whichever API it uses.
func TestAzureTellsHowLongToWait(t *testing.T) {
	for _, status := range []int{http.StatusTooManyRequests, http.StatusServiceUnavailable} {
		for path, body := range map[string]string{
			"/v1/chat/completions":                         `{"model":"azure/d","messages":[{"role":"user","content":"hi"}],"stream":%t}`,
			"/v1/messages":                                 `{"model":"azure/d","max_tokens":5,"messages":[{"role":"user","content":"hi"}],"stream":%t}`,
			"/v1/responses":                                `{"model":"azure/d","input":"hi","stream":%t}`,
			"/v1/embeddings":                               `{"model":"azure/d","input":"hi"}`,
			"/v1/images/generations":                       `{"model":"azure/d","prompt":"hi"}`,
			"/v1/audio/speech":                             `{"model":"azure/d","input":"hi","voice":"alloy"}`,
			"/v1beta/models/azure/d:generateContent":       okGenAI,
			"/v1beta/models/azure/d:streamGenerateContent": okGenAI,
		} {
			for _, stream := range []bool{false, true} {
				sent := body
				if n := fmt.Sprintf(body, stream); n[len(n)-1] == '}' {
					sent = n
				} else if stream {
					continue
				}
				t.Run(fmt.Sprintf("%d%s/stream=%t", status, path, stream), func(t *testing.T) {
					azure := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
						if r.Method != http.MethodPost {
							fmt.Fprint(w, `{"data":[]}`)
							return
						}
						w.Header().Set("Retry-After", " 4 ")
						w.WriteHeader(status)
						fmt.Fprint(w, `{"error":{"code":"429","message":"synthetic: too many requests"}}`)
					}))
					t.Cleanup(azure.Close)
					g := newOKGateway(t, func(cfg *config.Config, org *tenant.OrgConfig) {
						cfg.Providers["azure"] = config.ProviderConfig{BaseURL: azure.URL, APIKey: "operator", APIFormat: "azure"}
						org.Providers["azure"] = &tenant.ProviderConfig{Enabled: true, APIKey: "org", Models: []string{"d"}}
					})
					if w := g.send(t, path, "application/json", []byte(sent)); w.Code < 400 || w.Header().Get("Retry-After") != "4" {
						t.Errorf("-> %d with Retry-After %q: %s", w.Code, w.Header().Get("Retry-After"), w.Body)
					}
				})
			}
		}
	}
}
