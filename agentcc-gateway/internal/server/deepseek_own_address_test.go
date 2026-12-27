package server

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The call after a tool result, with DeepSeek behind an address of the organization's
// own, from every kind of client. The refused request costs nothing and is no call of
// its own in the log.
func TestDeepSeekBehindAnOwnAddressAnswersAfterAToolResult(t *testing.T) {
	const model = "deepseek-chat" // calendar:allow a model with a price, not one to call
	history := map[string]string{
		"/v1/chat/completions": `{"model":"deepseek/%s","stream":%t,"tools":[{"type":"function","function":{"name":"look","parameters":{"type":"object"}}}],"messages":[{"role":"user","content":"hi"},{"role":"assistant","tool_calls":[{"id":"c1","type":"function","function":{"name":"look","arguments":"{}"}}]},{"role":"tool","tool_call_id":"c1","content":"x"}]}`,
		"/v1/messages":         `{"model":"deepseek/%s","stream":%t,"max_tokens":16,"tools":[{"name":"look","input_schema":{"type":"object"}}],"messages":[{"role":"user","content":"hi"},{"role":"assistant","content":[{"type":"tool_use","id":"c1","name":"look","input":{}}]},{"role":"user","content":[{"type":"tool_result","tool_use_id":"c1","content":"x"}]}]}`,
		"/v1beta/models/deepseek/" + model + ":generateContent": `{"tools":[{"functionDeclarations":[{"name":"look"}]}],"contents":[{"role":"user","parts":[{"text":"hi"}]},{"role":"model","parts":[{"functionCall":{"name":"look","args":{}}}]},{"role":"user","parts":[{"functionResponse":{"name":"look","response":{"output":"x"}}}]}]}`,
	}
	for path, body := range history {
		for _, stream := range []bool{false, true} {
			gemini := strings.Contains(path, "v1beta")
			if gemini && stream {
				path = strings.Replace(path, ":generateContent", ":streamGenerateContent", 1)
			} else if !gemini {
				body = fmt.Sprintf(history[path], model, stream)
			}
			t.Run(fmt.Sprintf("%s/stream=%t", path, stream), func(t *testing.T) {
				var calls atomic.Int32
				server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					raw, _ := io.ReadAll(r.Body)
					if r.Method != http.MethodPost {
						fmt.Fprint(w, `{"data":[]}`)
						return
					}
					calls.Add(1)
					if !bytes.Contains(raw, []byte(`"reasoning_content"`)) {
						w.WriteHeader(http.StatusBadRequest)
						fmt.Fprint(w, "{\"error\":{\"message\":\"The `reasoning_content` in the thinking mode must be passed back to the API.\",\"type\":\"invalid_request_error\",\"code\":\"invalid_request_error\"}}")
						return
					}
					okAnswer(w, "/v1/chat/completions", model, stream)
				}))
				t.Cleanup(server.Close)
				g := newOKGateway(t, func(cfg *config.Config, org *tenant.OrgConfig) {
					cfg.Providers["deepseek"] = config.ProviderConfig{BaseURL: server.URL, APIKey: "operator", APIFormat: "openai"}
					org.Providers["deepseek"] = &tenant.ProviderConfig{Enabled: true, APIKey: "org", Models: []string{model}}
				})
				w := g.send(t, path, "application/json", []byte(body))
				if w.Code != http.StatusOK || calls.Load() != 2 || strings.Contains(w.Body.String(), "passed back") {
					t.Fatalf("-> %d after %d calls: %s", w.Code, calls.Load(), w.Body)
				}
				info, _ := okModelDB().Load().Get("deepseek/" + model)
				if info == nil {
					t.Fatal("no price")
				}
				want := 1000 * (info.Pricing.InputPerToken + info.Pricing.OutputPerToken)
				row := g.logged(t)
				if cost, _ := row["cost"].(float64); want == 0 || cost < want*0.999 || cost > want*1.001 || row["attempt_count"] != nil && fmt.Sprint(row["attempt_count"]) != "1" || row["fallback_used"] == true {
					line, _ := json.Marshal(row)
					t.Errorf("want one call with the cost %v, logged %s", want, line)
				}
			})
		}
	}
}
