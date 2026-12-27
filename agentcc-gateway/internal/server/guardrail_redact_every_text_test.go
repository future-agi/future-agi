package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/orgfactory"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The action redact on the three checks that take it, with no remediation in
// their config: as an organization's checks, a key policy's and rules in the
// config file. Every text of the request reaches the provider rewritten, or
// the request is refused before the provider is called. All values are
// synthetic.

const (
	redactAllEmail   = "alice@example.com"
	redactAllKey     = "AKIA0A1B0A1B0A1B0A1B"
	redactAllAccount = "CUST-482910"
	redactAllText    = "mail " + redactAllEmail + " key " + redactAllKey + " account " + redactAllAccount
)

func redactAllServer(t *testing.T, source string) (*Server, *routeR2Wire, *runtimePolicyAudit) {
	t.Helper()
	wire := &routeR2Wire{}
	up := httptest.NewServer(wire)
	t.Cleanup(up.Close)
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "selected", Key: "sk-agentcc-nr-a", Owner: "synthetic", KeyType: "internal", Metadata: map[string]string{"org_id": "org-nr"}}}
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "synthetic", APIFormat: "openai", Models: []string{"gpt-5.5", "text-embedding-3-small", "tts-1"}}
	cfg.Providers["anthropic"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "synthetic", APIFormat: "anthropic", Models: []string{"claude-sonnet-5-5"}}
	cfg.Providers["gemini"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "synthetic", APIFormat: "gemini", Models: []string{"gemini-3.8-flash"}}

	settings := map[string]map[string]interface{}{
		"pii-detection":     {"entities": []interface{}{"email"}},
		"secret-detection":  {"types": []interface{}{"aws_access_key"}},
		"keyword-blocklist": {"patterns": []interface{}{`CUST-[0-9]{6}`}},
	}
	factory := orgfactory.New(nil)
	static := map[string]guardrails.Guardrail{}
	checks := map[string]*tenant.GuardrailCheck{}
	cfg.Guardrails = config.GuardrailsConfig{Enabled: true, DefaultTimeout: time.Second}
	for _, name := range []string{"keyword-blocklist", "pii-detection", "secret-detection"} {
		checks[name] = &tenant.GuardrailCheck{Enabled: true, Action: "redact", ConfidenceThreshold: 0.5, Config: settings[name]}
		if source == "config rule" {
			static[name] = factory(name, settings[name])
			cfg.Guardrails.Rules = append(cfg.Guardrails.Rules, config.GuardrailRuleConfig{Name: name, Stage: "pre", Mode: "sync", Action: "redact", Threshold: 0.5})
		}
	}
	org := &tenant.GuardrailConfig{TimeoutMs: 1000}
	switch source {
	case "org":
		org.Checks = checks
	case "key":
		org.KeyPolicies = []*tenant.KeyGuardrailPolicy{{ID: "redact", Name: "Redact", Mode: "enforce", KeyIDs: []string{"cfg_1"}, Checks: checks}}
	}
	store := tenant.NewStore()
	store.Set("org-nr", &tenant.OrgConfig{Guardrails: org})
	engine := guardrails.NewEngine(cfg.Guardrails, static)
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	keys := auth.NewKeyStore(cfg.Auth)
	audit := &runtimePolicyAudit{finalized: make(chan struct{}, 1)}
	srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keys, true), guardrails.NewPlugin(engine, static, factory, nil, store), audit), keys, engine, nil, nil, testModelDBPtr(), store, nil)
	srv.handlers.SetCaptureStreamContent(false)
	srv.ready.Store(true)
	return srv, wire, audit
}

var redactAllSources = []string{"org", "key", "config rule"}

// Each body holds the three values in every place the route reads text from:
// messages, content parts, system and instructions fields, tool-call
// arguments and tool results. $T is the text with the three values.
var redactAllRoutes = []struct{ name, path, body string }{
	{"chat", "/v1/chat/completions", `{"model":"gpt-5.5","stream":$S,"messages":[{"role":"system","content":"$T"},{"role":"user","content":[{"type":"text","text":"$T"}]},{"role":"assistant","content":null,"tool_calls":[{"id":"c1","type":"function","function":{"name":"lookup","arguments":"{\"q\":\"$T\",\"n\":2,\"in\":{\"$T\":[\"$T\"]}}"}}]},{"role":"tool","tool_call_id":"c1","content":"$T"}],"tools":[{"type":"function","function":{"name":"lookup","parameters":{"type":"object","properties":{}}}}]}`},
	{"responses", "/v1/responses", `{"model":"gpt-5.5","stream":$S,"instructions":"$T","input":[{"role":"user","content":[{"type":"input_text","text":"$T"}]},{"type":"function_call","call_id":"c1","name":"lookup","arguments":"{\"q\":\"$T\",\"n\":2}"},{"type":"function_call_output","call_id":"c1","output":"$T"}],"tools":[{"type":"function","name":"lookup","parameters":{"type":"object","properties":{}}}]}`},
	{"responses, string input", "/v1/responses", `{"model":"gpt-5.5","stream":$S,"instructions":"$T","input":"$T"}`},
	{"messages", "/v1/messages", `{"model":"claude-sonnet-5-5","stream":$S,"max_tokens":16,"system":[{"type":"text","text":"$T"}],"messages":[{"role":"user","content":"$T"},{"role":"assistant","content":[{"type":"tool_use","id":"t1","name":"lookup","input":{"q":"$T","n":2}}]},{"role":"user","content":[{"type":"tool_result","tool_use_id":"t1","content":"$T"}]}],"tools":[{"name":"lookup","input_schema":{"type":"object","properties":{}}}]}`},
	{"generateContent", "/v1beta/models/gemini-3.8-flash:generateContent", `{"systemInstruction":{"parts":[{"text":"$T"}]},"contents":[{"role":"user","parts":[{"text":"$T"}]},{"role":"model","parts":[{"functionCall":{"name":"lookup","args":{"q":"$T"}}}]},{"role":"user","parts":[{"functionResponse":{"name":"lookup","response":{"r":"$T"}}}]}]}`},
	{"completions", "/v1/completions", `{"model":"gpt-5.5","prompt":"$T","max_tokens":8}`},
	{"embeddings", "/v1/embeddings", `{"model":"text-embedding-3-small","input":["$T"]}`},
	{"speech", "/v1/audio/speech", `{"model":"tts-1","input":"$T","voice":"alloy"}`},
}

func assertNoRawValue(t *testing.T, where, text string) {
	t.Helper()
	for _, raw := range []string{redactAllEmail, redactAllKey, redactAllAccount} {
		if strings.Contains(text, raw) {
			t.Errorf("%s holds %s: %s", where, raw, text)
		}
	}
}

func TestRedactAction_EveryTextReachesTheProviderRewritten(t *testing.T) {
	for _, source := range redactAllSources {
		for _, route := range redactAllRoutes {
			streams := []string{"false"}
			if strings.Contains(route.body, "$S") {
				streams = append(streams, "true")
			}
			for _, stream := range streams {
				t.Run(source+"/"+route.name+"/stream="+stream, func(t *testing.T) {
					srv, wire, audit := redactAllServer(t, source)
					body := strings.NewReplacer("$S", stream, "$T", redactAllText).Replace(route.body)
					w := nativeRedactSend(srv, route.path, body, "a")
					_, bodies := wire.snapshot()
					if w.Code != http.StatusOK || len(bodies) != 1 {
						t.Fatalf("status=%d calls=%d, want 200 and one call: %s", w.Code, len(bodies), w.Body.String())
					}
					sent := string(bodies[0])
					assertNoRawValue(t, "the provider's request", sent)
					if !json.Valid(bodies[0]) {
						t.Errorf("not JSON: %s", sent)
					}
					want := strings.Count(route.body, "$T")
					for _, token := range []string{"[REDACTED:email]", "[REDACTED:aws_access_key]", "[REDACTED:blocklist]"} {
						if got := strings.Count(sent, token); got != want {
							t.Errorf("%s %d times, want %d: %s", token, got, want, sent)
						}
					}
					if strings.Contains(route.body, `\"q\"`) {
						assertArgumentsAreJSON(t, bodies[0])
					}
					results, _ := audit.snapshot()
					recorded, _ := json.Marshal(results)
					assertNoRawValue(t, "the log", string(recorded))
				})
			}
		}
	}
}

// assertArgumentsAreJSON: each string named arguments in body is JSON.
func assertArgumentsAreJSON(t *testing.T, body []byte) {
	t.Helper()
	var v any
	if err := json.Unmarshal(body, &v); err != nil {
		t.Fatal(err)
	}
	found := 0
	var walk func(any)
	walk = func(v any) {
		switch v := v.(type) {
		case map[string]any:
			for key, value := range v {
				if s, ok := value.(string); ok && key == "arguments" {
					found++
					if !json.Valid([]byte(s)) {
						t.Errorf("the arguments are no longer JSON: %s", s)
					}
				}
				walk(value)
			}
		case []any:
			for _, value := range v {
				walk(value)
			}
		}
	}
	walk(v)
	if found == 0 {
		t.Errorf("no arguments in %s", body)
	}
}

// What a check matches and the gateway cannot rewrite, or cannot read, is
// not sent.
func TestRedactAction_WhatCannotBeRewrittenIsNotSent(t *testing.T) {
	for _, tc := range []struct{ name, path, body string }{
		{"a tool definition", "/v1/chat/completions", `{"model":"gpt-5.5","messages":[{"role":"user","content":"hi"}],"tools":[{"type":"function","function":{"name":"lookup","parameters":{"type":"object","properties":{"a":{"type":"string","enum":["$T"]}}}}}]}`},
		{"a field passed on", "/v1/chat/completions", `{"model":"gpt-5.5","messages":[{"role":"user","content":"hi"}],"provider_note":"$T"}`},
		{"arguments nested too deep", "/v1/chat/completions", `{"model":"gpt-5.5","messages":[{"role":"user","content":"hi"},{"role":"assistant","tool_calls":[{"id":"c1","type":"function","function":{"name":"lookup","arguments":"` + strings.Repeat("[", 70) + `\"$T\"` + strings.Repeat("]", 70) + `"}}]},{"role":"tool","tool_call_id":"c1","content":"ok"}]}`},
		{"an approval's reason", "/v1/responses", `{"model":"gpt-5.5","input":[{"role":"user","content":"hi"},{"type":"mcp_approval_response","approval_request_id":"a1","approve":false,"reason":"$T"}]}`},
		{"input that is not text", "/v1/embeddings", `{"model":"text-embedding-3-small","input":[1,2,3]}`},
	} {
		for _, source := range redactAllSources {
			t.Run(tc.name+"/"+source, func(t *testing.T) {
				srv, wire, _ := redactAllServer(t, source)
				w := nativeRedactSend(srv, tc.path, strings.ReplaceAll(tc.body, "$T", redactAllText), "a")
				_, bodies := wire.snapshot()
				if w.Code != http.StatusForbidden || len(bodies) != 0 {
					t.Fatalf("status=%d calls=%d, want 403 and no call: %s %s", w.Code, len(bodies), w.Body.String(), bodies)
				}
				if !strings.Contains(w.Body.String(), "remediation_unavailable") && !strings.Contains(w.Body.String(), "request_unavailable") {
					t.Errorf("refusal %s", w.Body.String())
				}
				assertNoRawValue(t, "the refusal", w.Body.String())
			})
		}
	}
}

// A request with nothing to redact is sent as it came.
func TestRedactAction_ACleanRequestIsSentAsItCame(t *testing.T) {
	for _, source := range redactAllSources {
		for _, route := range redactAllRoutes {
			t.Run(source+"/"+route.name, func(t *testing.T) {
				srv, wire, audit := redactAllServer(t, source)
				body := strings.NewReplacer("$S", "false", "$T", "a plain text").Replace(route.body)
				w := nativeRedactSend(srv, route.path, body, "a")
				_, bodies := wire.snapshot()
				if w.Code != http.StatusOK || len(bodies) != 1 {
					t.Fatalf("status=%d calls=%d: %s", w.Code, len(bodies), w.Body.String())
				}
				if got, want := strings.Count(string(bodies[0]), "a plain text"), strings.Count(route.body, "$T"); got != want {
					t.Errorf("%d texts sent, want %d: %s", got, want, bodies[0])
				}
				if results, _ := audit.snapshot(); strings.Contains(routeR2JSON(t, results), "redacted") {
					t.Errorf("results %+v", results)
				}
			})
		}
	}
}
