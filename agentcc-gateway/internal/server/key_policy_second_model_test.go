package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Under a guardrail policy that can refuse, a failover's target that is sent another
// model name is checked under that name before it is called, on every API. A target that
// keeps the name is not checked twice.
func TestKeyPolicy_ChecksASecondModelOnEveryAPI(t *testing.T) {
	messages := func(model string, stream bool) string {
		events := []string{
			`{"type":"message_start","message":{"id":"m","type":"message","role":"assistant","model":"` + model + `","content":[],"usage":{"input_tokens":1,"output_tokens":1}}}`,
			`{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}`,
			`{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"the second answer"}}`,
			`{"type":"content_block_stop","index":0}`,
			`{"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}`,
			`{"type":"message_stop"}`,
		}
		if !stream {
			return `{"id":"m","type":"message","role":"assistant","model":"` + model + `","content":[{"type":"text","text":"the second answer"}],"stop_reason":"end_turn","usage":{"input_tokens":1,"output_tokens":2}}`
		}
		var out strings.Builder
		for _, event := range events {
			var kind struct{ Type string }
			_ = json.Unmarshal([]byte(event), &kind)
			fmt.Fprintf(&out, "event: %s\ndata: %s\n\n", kind.Type, event)
		}
		return out.String()
	}
	responses := func(model string, stream bool) string {
		whole := `{"id":"r","object":"response","status":"completed","model":"` + model + `","output":[{"type":"message","id":"o","role":"assistant","status":"completed","content":[{"type":"output_text","text":"the second answer","annotations":[]}]}],"usage":{"input_tokens":1,"output_tokens":2,"total_tokens":3}}`
		if !stream {
			return whole
		}
		return "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"item_id\":\"o\",\"output_index\":0,\"content_index\":0,\"delta\":\"the second answer\"}\n\nevent: response.completed\ndata: {\"type\":\"response.completed\",\"response\":" + whole + "}\n\n"
	}
	for _, api := range []struct {
		name, path, format, model, body string
		answer                          func(model string, stream bool) string
	}{
		{"messages, as written", "/v1/messages", "anthropic", "claude-sonnet-5-5",
			`{"model":"claude-sonnet-5-5","max_tokens":9,"stream":%v,"messages":[{"role":"user","content":"hello"}]}`, messages},
		{"responses", "/v1/responses", "openai", "gpt-5.5", `{"model":"gpt-5.5","stream":%v,"input":"hello"}`, responses},
	} {
		for _, tc := range []struct {
			name, expression, second string
			calls, code              int
		}{
			{"another name that the policy allows", `request.model == "other"`, "spare-model", 2, 200},
			{"another name that the policy forbids", `request.model == "spare-model"`, "spare-model", 1, 403},
			{"the same name", `request.model == "other"`, "", 2, 200},
		} {
			bothShapes(t, func(t *testing.T, stream bool) {
				t.Run(api.name+"/"+tc.name, func(t *testing.T) {
					var mu sync.Mutex
					var sent []string
					upstream := func(status int) *httptest.Server {
						s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
							if r.Method != http.MethodPost {
								fmt.Fprint(w, `{"data":[]}`)
								return
							}
							var body struct{ Model string }
							_ = json.NewDecoder(r.Body).Decode(&body)
							mu.Lock()
							sent = append(sent, body.Model)
							mu.Unlock()
							if status != http.StatusOK {
								w.WriteHeader(status)
								fmt.Fprint(w, `{"type":"error","error":{"type":"api_error","message":"synthetic: down"}}`)
								return
							}
							w.Header().Set("Content-Type", map[bool]string{false: "application/json", true: "text/event-stream"}[stream])
							fmt.Fprint(w, api.answer(body.Model, stream))
						}))
						t.Cleanup(s.Close)
						return s
					}
					policy := &tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{runtimePolicy("custom-pre", "enforce", "block", true, map[string]interface{}{"expression": tc.expression})}}
					initial, _ := runtimePolicyServer(t, upstream(http.StatusServiceUnavailable).URL, policy, nil)
					initial.asyncWorker.Stop()
					cfg := initial.cfg
					first := map[string]string{"anthropic": "anthropic", "openai": "openai"}[api.format]
					cfg.Providers["spare"] = config.ProviderConfig{BaseURL: upstream(http.StatusOK).URL, APIKey: "k", APIFormat: api.format, Models: []string{api.model, "spare-model"}}
					cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{api.model: {{Provider: first}, {Provider: "spare", ModelOverride: tc.second}}}
					cfg.Routing.DefaultStrategy = "round-robin"
					cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2, OnStatusCodes: []int{502, 503}}
					registry, err := providers.NewRegistry(cfg)
					if err != nil {
						t.Fatal(err)
					}
					srv := New(cfg, "", registry, initial.engine, initial.keyStore, nil, nil, nil, testModelDBPtr(), initial.TenantStore, nil)
					t.Cleanup(srv.asyncWorker.Stop)
					srv.ready.Store(true)
					req := httptest.NewRequest(http.MethodPost, api.path, strings.NewReader(fmt.Sprintf(api.body, stream)))
					req.Header.Set("Authorization", "Bearer sk-agentcc-runtime-a")
					req.Header.Set("anthropic-version", "2023-06-01")
					req.Header.Set("anthropic-beta", chainBeta)
					w := httptest.NewRecorder()
					srv.httpServer.Handler.ServeHTTP(w, req)
					if w.Code != tc.code || len(sent) != tc.calls || strings.Contains(w.Body.String(), "the second answer") != (tc.code == 200) {
						t.Errorf("HTTP %d after the calls %v, want %d after %d: %.300s", w.Code, sent, tc.code, tc.calls, w.Body)
					}
					if tc.code == 403 && !strings.Contains(w.Body.String(), "guardrail") {
						t.Errorf("the refusal does not name the policy: %s", w.Body)
					}
				})
			})
		}
	}
}
