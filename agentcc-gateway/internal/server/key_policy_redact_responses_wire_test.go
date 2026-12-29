package server

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pii"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const kpRedactSSN, kpRedactEmail = "078-05-1120", "jane.roe@example.com"

// kpRedactRoutes are requests that pass the client's body through to the
// provider, each carrying a synthetic SSN and email. %s is the stream flag.
// refused marks a request whose PII sits where the body's chat view does not
// read it: an Enforce redaction refuses it instead of sending it raw.
var kpRedactRoutes = []struct {
	name, path, body string
	stream, refused  bool
}{
	{"responses items", "/v1/responses", `{"model":"gpt-5.5","stream":%s,"input":[{"role":"user","content":[{"type":"input_text","text":"my ssn is ` + kpRedactSSN + ` and mail ` + kpRedactEmail + `"}]}]}`, true, false},
	{"responses string", "/v1/responses", `{"model":"gpt-5.5","stream":%s,"instructions":"reply to ` + kpRedactEmail + `","input":"ssn ` + kpRedactSSN + `"}`, true, false},
	// Tools make the projection incomplete (GuardrailInputUnsupported); the
	// body is still read and rewritten.
	{"responses with tools", "/v1/responses", `{"model":"gpt-5.5","stream":%s,"tools":[{"type":"function","name":"lookup","parameters":{"type":"object","properties":{}}}],"input":[{"role":"user","content":[{"type":"input_text","text":"ssn ` + kpRedactSSN + ` mail ` + kpRedactEmail + `"}]}]}`, true, false},
	{"responses tool output", "/v1/responses", `{"model":"gpt-5.5","stream":%s,"input":[{"type":"function_call","call_id":"c1","name":"lookup","arguments":"{\"ssn\":\"` + kpRedactSSN + `\"}"},{"type":"function_call_output","call_id":"c1","output":"mail ` + kpRedactEmail + `"}]}`, false, false},
	{"responses code interpreter", "/v1/responses", `{"model":"gpt-5.5","stream":%s,"input":[{"role":"user","content":"hi"},{"type":"code_interpreter_call","id":"ci1","code":"x = '` + kpRedactSSN + `'","container_id":"c","status":"completed","outputs":[{"type":"logs","logs":"mail ` + kpRedactEmail + `"}]}]}`, false, false},
	{"responses mcp approval reason", "/v1/responses", `{"model":"gpt-5.5","stream":%s,"input":[{"role":"user","content":"hi"},{"type":"mcp_approval_response","approval_request_id":"a1","approve":false,"reason":"ssn ` + kpRedactSSN + ` mail ` + kpRedactEmail + `"}]}`, false, false},
	{"responses mcp list tools error", "/v1/responses", `{"model":"gpt-5.5","stream":%s,"input":[{"role":"user","content":"hi"},{"type":"mcp_list_tools","server_label":"m","tools":[],"error":"ssn ` + kpRedactSSN + ` mail ` + kpRedactEmail + `"}]}`, false, true},
	{"messages native", "/v1/messages", `{"model":"claude-sonnet-5-5","stream":%s,"max_tokens":16,"system":"reply to ` + kpRedactEmail + `","messages":[{"role":"user","content":"ssn ` + kpRedactSSN + `"}]}`, true, false},
	{"genai native", "/v1beta/models/gemini-3.8-flash:generateContent", `{"contents":[{"role":"user","parts":[{"text":"ssn ` + kpRedactSSN + ` mail ` + kpRedactEmail + `"}]}]}`, false, false},
	{"embeddings", "/v1/embeddings", `{"model":"text-embedding-3-small","input":"ssn ` + kpRedactSSN + ` mail ` + kpRedactEmail + `"}`, false, false},
}

// An Enforce key policy whose PII check redacts rewrites the body a
// pass-through route sends to the provider (POST /v1/responses first among
// them): the provider never gets the raw values, streamed or not. Monitor
// policies and keys the policy does not select forward the client's body.
func TestKeyPolicyRedactReachesPassThroughUpstream(t *testing.T) {
	for _, route := range kpRedactRoutes {
		streams := []string{"false"}
		if route.stream {
			streams = append(streams, "true")
		}
		for _, stream := range streams {
			own := map[string]interface{}{"remediation": "redact"}
			for _, tc := range []struct {
				mode, key string
				redacts   bool
				action    string
				config    map[string]interface{}
			}{
				{"enforce", "sk-agentcc-redact-a", true, "log", own},
				{"monitor", "sk-agentcc-redact-a", false, "log", own},
				{"enforce", "sk-agentcc-redact-b", false, "log", own},
				{"enforce", "sk-agentcc-redact-a", true, "redact", nil},
				{"monitor", "sk-agentcc-redact-a", false, "redact", nil},
			} {
				t.Run(route.name+"/stream="+stream+"/"+tc.mode+"/"+tc.key+"/"+tc.action, func(t *testing.T) {
					var mu sync.Mutex
					var wire [][]byte
					dialect := &dialectUpstream{reply: "safe reply"}
					upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
						body, _ := io.ReadAll(r.Body)
						if r.Method == http.MethodPost {
							mu.Lock()
							wire = append(wire, body)
							mu.Unlock()
						}
						r.Body = io.NopCloser(strings.NewReader(string(body)))
						dialect.ServeHTTP(w, r)
					}))
					defer upstream.Close()
					cfg := config.DefaultConfig()
					cfg.Auth.Enabled = true
					cfg.Auth.Keys = []config.AuthKeyConfig{
						{Name: "selected", Key: "sk-agentcc-redact-a", Owner: "synthetic", KeyType: "internal", Metadata: map[string]string{"org_id": "org-redact"}},
						{Name: "unselected", Key: "sk-agentcc-redact-b", Owner: "synthetic", KeyType: "internal", Metadata: map[string]string{"org_id": "org-redact"}},
					}
					cfg.Providers["openai"] = config.ProviderConfig{BaseURL: upstream.URL, APIKey: "synthetic", APIFormat: "openai", Models: []string{"gpt-5.5", "text-embedding-3-small"}}
					cfg.Providers["anthropic"] = config.ProviderConfig{BaseURL: upstream.URL, APIKey: "synthetic", APIFormat: "anthropic", Models: []string{"claude-sonnet-5-5"}}
					cfg.Providers["gemini"] = config.ProviderConfig{BaseURL: upstream.URL, APIKey: "synthetic", APIFormat: "gemini", Models: []string{"gemini-3.8-flash"}}
					cfg.Guardrails = config.GuardrailsConfig{Enabled: true, DefaultTimeout: time.Second}
					redact := &tenant.KeyGuardrailPolicy{ID: "redact", Name: "Redact", Mode: tc.mode, Priority: 1, KeyIDs: []string{"cfg_1"}, Checks: map[string]*tenant.GuardrailCheck{
						"pii-detection": {Enabled: true, Action: tc.action, ConfidenceThreshold: 0.1, Config: tc.config},
					}}
					store := tenant.NewStore()
					store.Set("org-redact", &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{redact}}})
					grEngine := guardrails.NewEngine(cfg.Guardrails, nil)
					factory := func(name string, c map[string]interface{}) guardrails.Guardrail {
						if name == "pii-detection" {
							return pii.New(c)
						}
						return nil
					}
					registry, err := providers.NewRegistry(cfg)
					if err != nil {
						t.Fatal(err)
					}
					keys := auth.NewKeyStore(cfg.Auth)
					audit := &policyWireAudit{}
					srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keys, true), guardrails.NewPlugin(grEngine, nil, factory, nil, store), audit), keys, grEngine, nil, nil, testModelDBPtr(), store, nil)
					srv.ready.Store(true)

					path := route.path
					if stream == "true" && strings.HasSuffix(path, ":generateContent") {
						path = strings.TrimSuffix(path, ":generateContent") + ":streamGenerateContent?alt=sse"
					}
					req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(strings.Replace(route.body, "%s", stream, 1)))
					req.Header.Set("Content-Type", "application/json")
					req.Header.Set("anthropic-version", "2023-06-01")
					req.Header.Set("Authorization", "Bearer "+tc.key)
					w := httptest.NewRecorder()
					srv.httpServer.Handler.ServeHTTP(w, req)
					if route.refused && tc.redacts {
						mu.Lock()
						defer mu.Unlock()
						if w.Code != http.StatusForbidden || len(wire) != 0 || !strings.Contains(w.Body.String(), "remediation_unavailable") {
							t.Fatalf("status=%d upstream calls=%d body=%s; want 403 remediation_unavailable and no call", w.Code, len(wire), w.Body.String())
						}
						if strings.Contains(w.Body.String(), kpRedactSSN) || strings.Contains(w.Body.String(), kpRedactEmail) {
							t.Fatalf("refusal leaked content: %s", w.Body.String())
						}
						return
					}
					if w.Code != http.StatusOK {
						t.Fatalf("status=%d body=%s", w.Code, w.Body.String())
					}
					mu.Lock()
					defer mu.Unlock()
					if len(wire) != 1 {
						t.Fatalf("upstream calls=%d want 1", len(wire))
					}
					sent := string(wire[0])
					for _, raw := range []string{kpRedactSSN, kpRedactEmail} {
						if present := strings.Contains(sent, raw); present == tc.redacts {
							t.Fatalf("upstream body %s: raw value present=%v, want %v", sent, present, !tc.redacts)
						}
					}
					if tc.redacts {
						for _, token := range []string{"[REDACTED:ssn]", "[REDACTED:email]"} {
							if !strings.Contains(sent, token) {
								t.Fatalf("upstream body lacks %s: %s", token, sent)
							}
						}
						if !json.Valid(wire[0]) {
							t.Fatalf("rewritten body is not JSON: %s", sent)
						}
						found := false
						for _, r := range audit.results {
							if r.PolicyID == "redact" && r.Outcome == "redacted" {
								found = true
							}
						}
						// A projection with tools or tool items is incomplete, so the
						// policy's check records why it could not run, not "redacted".
						// The action redact records its run on the body sent.
						if !found && (tc.action == "redact" || !strings.Contains(route.name, "tool") && !strings.Contains(route.name, "code") && !strings.Contains(route.name, "mcp")) {
							t.Fatalf("missing redacted attribution: %+v", audit.results)
						}
					}
					for _, r := range audit.results {
						encoded, _ := json.Marshal(r)
						if strings.Contains(string(encoded), kpRedactSSN) || strings.Contains(string(encoded), kpRedactEmail) {
							t.Fatal("attribution leaked raw content")
						}
					}
				})
			}
		}
	}
}
