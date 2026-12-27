package server

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/expression"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A rule of the organization, or of the gateway's configuration, that denies a model holds
// also when a request goes to that model after another one failed: the model is not called.
// A list of allowed models without the second one lets the request go on, as before.
func TestARuleHoldsForTheModelOfAFallback(t *testing.T) {
	type api struct{ name, path, format, body string }
	apis := []api{
		{"chat", "/v1/chat/completions", "openai", `{"model":"first","messages":[{"role":"user","content":"hello"}]}`},
		{"chat, streamed", "/v1/chat/completions", "openai", `{"model":"first","stream":true,"messages":[{"role":"user","content":"hello"}]}`},
		{"messages, as written", "/v1/messages", "anthropic", `{"model":"first","max_tokens":9,"messages":[{"role":"user","content":"hello"}]}`},
		{"messages, as written and streamed", "/v1/messages", "anthropic", `{"model":"first","max_tokens":9,"stream":true,"messages":[{"role":"user","content":"hello"}]}`},
		{"messages, translated", "/v1/messages", "openai", `{"model":"first","max_tokens":9,"messages":[{"role":"user","content":"hello"}]}`},
		{"messages, translated and streamed", "/v1/messages", "openai", `{"model":"first","max_tokens":9,"stream":true,"messages":[{"role":"user","content":"hello"}]}`},
		{"responses", "/v1/responses", "openai", `{"model":"first","input":"hello"}`},
		{"responses, streamed", "/v1/responses", "openai", `{"model":"first","input":"hello","stream":true}`},
	}
	for _, tc := range []struct {
		name, rule, action string
		fallbacks          []string
		sent               string // the model of each call
		code               int
	}{
		{"denies the second model", `request.model == "second"`, "block", []string{"second"}, "first", 403},
		{"denies it by a pattern", `request.model matches "^sec"`, "block", []string{"second"}, "first", 403},
		{"denies it at each provider", `request.model == "second"`, "block", []string{"two/second", "three/second"}, "first", 403},
		{"denies it before an allowed one", `request.model == "second"`, "block", []string{"second", "third"}, "first", 403},
		{"denies it after one that is down", `request.model == "second"`, "block", []string{"down", "second"}, "first down", 403},
		{"denies another", `request.model == "other"`, "block", []string{"second"}, "first second", 200},
		{"allows both", `!(request.model in ["first", "second"])`, "block", []string{"second"}, "first second", 200},
		{"allows the first alone", `request.model != "first"`, "block", []string{"second"}, "first second", 200},
		{"allows the first and denies the second", `request.model != "first" && request.model != "third" || request.model == "second"`, "block", []string{"second"}, "first", 403},
		{"denies it in a longer request", `request.model == "second" && len(request.messages) > 9`, "block", []string{"second"}, "first second", 200},
		{"does not read the model", `len(request.messages) > 9`, "block", []string{"second"}, "first second", 200},
		{"warns of it", `request.model == "second"`, "warn", []string{"second"}, "first second", 200},
	} {
		for _, of := range []string{"the organization", "the configuration"} {
			for _, rt := range apis {
				if rt.path == "/v1/responses" && len(tc.fallbacks) > 1 {
					continue // it falls back between the two targets of a model only
				}
				t.Run(strings.Join([]string{tc.name, of, rt.name}, "/"), func(t *testing.T) {
					var mu sync.Mutex
					var sent []string
					upstream := func(id string) string {
						s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
							if r.Method != http.MethodPost {
								fmt.Fprint(w, `{"data":[]}`)
								return
							}
							body, _ := io.ReadAll(r.Body)
							r.Body = io.NopCloser(bytes.NewReader(body))
							var asked struct{ Model string }
							_ = json.Unmarshal(body, &asked)
							mu.Lock()
							sent = append(sent, asked.Model)
							mu.Unlock()
							if id == "one" || asked.Model == "down" {
								w.WriteHeader(http.StatusServiceUnavailable)
								fmt.Fprint(w, `{"type":"error","error":{"type":"api_error","message":"synthetic: down"}}`)
								return
							}
							(&dialectUpstream{reply: "the second answer"}).ServeHTTP(w, r)
						}))
						t.Cleanup(s.Close)
						return s.URL
					}
					cfg := map[string]interface{}{"expression": tc.rule}
					rules, static := &tenant.GuardrailConfig{}, map[string]guardrails.Guardrail(nil)
					var configured []config.GuardrailRuleConfig
					if of == "the organization" {
						rules.Checks = map[string]*tenant.GuardrailCheck{"models": {Enabled: true, Action: tc.action, ConfidenceThreshold: .5, Config: cfg}}
					} else {
						static = map[string]guardrails.Guardrail{"models": expression.New("models", cfg)}
						configured = []config.GuardrailRuleConfig{{Name: "models", Stage: "pre", Mode: "sync", Action: tc.action, Threshold: .5, Config: cfg}}
					}
					initial, audit := runtimePolicyServer(t, upstream("unused"), rules, static, func(c *config.Config) { c.Guardrails.Rules = configured })
					initial.asyncWorker.Stop()
					c := initial.cfg
					for id, names := range map[string][]string{"one": {"first"}, "two": {"second", "down"}, "three": {"second", "third"}} {
						c.Providers[id] = config.ProviderConfig{BaseURL: upstream(id), APIKey: "k", APIFormat: rt.format, Models: names}
					}
					org := *initial.TenantStore.Get("org-runtime")
					org.Routing = &tenant.RoutingConfig{ModelFallbacks: map[string][]string{"first": tc.fallbacks}}
					if err := initial.TenantStore.Set("org-runtime", &org); err != nil {
						t.Fatal(err)
					}
					want := tc.sent
					if rt.path == "/v1/responses" {
						c.Routing.Targets = map[string][]config.RoutingTargetConfig{"first": {{Provider: "one"}, {Provider: "two", ModelOverride: "second"}}}
						c.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2, OnStatusCodes: []int{503}}
					}
					registry, err := providers.NewRegistry(c)
					if err != nil {
						t.Fatal(err)
					}
					srv := New(c, "", registry, initial.engine, initial.keyStore, nil, nil, nil, testModelDBPtr(), initial.TenantStore, nil)
					t.Cleanup(srv.asyncWorker.Stop)
					srv.ready.Store(true)
					r := httptest.NewRequest(http.MethodPost, rt.path, strings.NewReader(rt.body))
					r.Header.Set("Authorization", "Bearer sk-agentcc-runtime-a")
					r.Header.Set("anthropic-version", "2023-06-01")
					if rt.format == "anthropic" {
						r.Header.Set("anthropic-beta", chainBeta) // the translation cannot carry it
					}
					w := httptest.NewRecorder()
					srv.httpServer.Handler.ServeHTTP(w, r)
					if got := strings.Join(sent, " "); w.Code != tc.code || got != want {
						t.Fatalf("HTTP %d after the calls %q, want %d after %q: %.300s", w.Code, got, tc.code, want, w.Body)
					}
					if why := `did not answer, and the request would have gone on to \"second\"`; tc.code == 403 && (!strings.Contains(w.Body.String(), "guardrail") || !strings.Contains(w.Body.String(), why)) {
						t.Errorf("the refusal does not say that a rule refused the model of a fallback: %s", w.Body)
					}
					results, _ := audit.snapshot()
					want = map[bool]string{true: "blocked"}[tc.code == 403]
					if tc.name == "allows the first alone" {
						want = "logged" // a note: the rule does not list the model that answered
					}
					got := ""
					if len(results) > 0 {
						got = results[0].Outcome
					}
					if len(results) > 1 || got != want || got != "" && results[0].Name != "models" || got == "logged" && !results[0].LogOnly {
						t.Errorf("the log has %+v, want %q", results, want)
					}
				})
			}
		}
	}
}

// Another provider of the same model is no second model: the rules are not asked about the
// name that it lists, also when the model was asked for by an alias.
func TestARuleIsNotAskedAboutTheSameModelAtAnotherProvider(t *testing.T) {
	for _, of := range []string{"the organization", "the configuration"} {
		for _, rt := range []struct{ name, path, body string }{
			{"chat", "/v1/chat/completions", `{"model":"%s","messages":[{"role":"user","content":"hello"}]}`},
			{"chat, streamed", "/v1/chat/completions", `{"model":"%s","stream":true,"messages":[{"role":"user","content":"hello"}]}`},
			{"responses", "/v1/responses", `{"model":"%s","input":"hello"}`},
			{"responses, streamed", "/v1/responses", `{"model":"%s","input":"hello","stream":true}`},
		} {
			for _, asked := range []string{"first", "fast"} {
				t.Run(strings.Join([]string{of, rt.name, asked}, "/"), func(t *testing.T) {
					var calls atomic.Int32
					up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
						if r.Method == http.MethodPost && calls.Add(1) == 1 {
							w.WriteHeader(http.StatusServiceUnavailable)
							return
						}
						(&dialectUpstream{reply: "the second answer"}).ServeHTTP(w, r)
					}))
					defer up.Close()
					cfg := map[string]interface{}{"expression": `request.model matches "^two/"`}
					rules, static := &tenant.GuardrailConfig{}, map[string]guardrails.Guardrail(nil)
					var configured []config.GuardrailRuleConfig
					if of == "the organization" {
						rules.Checks = map[string]*tenant.GuardrailCheck{"models": {Enabled: true, Action: "block", ConfidenceThreshold: .5, Config: cfg}}
					} else {
						static = map[string]guardrails.Guardrail{"models": expression.New("models", cfg)}
						configured = []config.GuardrailRuleConfig{{Name: "models", Stage: "pre", Mode: "sync", Action: "block", Threshold: .5, Config: cfg}}
					}
					srv, _ := runtimePolicyServer(t, up.URL, rules, static, func(c *config.Config) {
						c.Guardrails.Rules = configured
						for _, id := range []string{"one", "two"} {
							c.Providers[id] = config.ProviderConfig{BaseURL: up.URL, APIKey: "k", APIFormat: "openai", Models: []string{"first"}}
						}
						targets := []config.RoutingTargetConfig{{Provider: "one", ModelOverride: "first"}, {Provider: "two", ModelOverride: "two/first"}}
						c.Routing.Targets = map[string][]config.RoutingTargetConfig{"first": targets, "fast": targets}
						c.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2, OnStatusCodes: []int{503}}
					})
					defer srv.asyncWorker.Stop()
					if w := policyRouteSend(srv, rt.path, rt.body, asked); w.Code != http.StatusOK || calls.Load() != 2 {
						t.Errorf("HTTP %d after %d calls, want 200 after 2: %.300s", w.Code, calls.Load(), w.Body)
					}
				})
			}
		}
	}
}

// A check that does not decide about the model by computing alone runs once for a request,
// also when a rule on the model is asked about its fallback.
func TestACheckThatDoesNotReadTheModelRunsOnce(t *testing.T) {
	for _, of := range []string{"the organization", "the configuration"} {
		for _, stream := range []string{"", `"stream":true,`} {
			t.Run(of+"/"+stream, func(t *testing.T) {
				up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					body, _ := io.ReadAll(r.Body)
					if bytes.Contains(body, []byte(`"first"`)) {
						w.WriteHeader(http.StatusServiceUnavailable)
						return
					}
					r.Body = io.NopCloser(bytes.NewReader(body))
					(&dialectUpstream{reply: "the second answer"}).ServeHTTP(w, r)
				}))
				defer up.Close()
				counted := countedCheck{expression.New("counted", map[string]interface{}{"expression": `len(request.messages) > 9`}), new(atomic.Int32)}
				rule := map[string]interface{}{"expression": `request.model == "other"`}
				rules, static := &tenant.GuardrailConfig{}, map[string]guardrails.Guardrail{"counted": counted}
				var configured []config.GuardrailRuleConfig
				if of == "the organization" {
					rules.Checks = map[string]*tenant.GuardrailCheck{
						"counted": {Enabled: true, Action: "block", ConfidenceThreshold: .5},
						"models":  {Enabled: true, Action: "block", ConfidenceThreshold: .5, Config: rule},
					}
				} else {
					static["models"] = expression.New("models", rule)
					configured = []config.GuardrailRuleConfig{
						{Name: "counted", Stage: "pre", Mode: "sync", Action: "block", Threshold: .5},
						{Name: "models", Stage: "pre", Mode: "sync", Action: "block", Threshold: .5, Config: rule},
					}
				}
				srv, _ := runtimePolicyServer(t, up.URL, rules, static, func(c *config.Config) {
					c.Guardrails.Rules = configured
					c.Providers["one"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "k", APIFormat: "openai", Models: []string{"first", "second"}}
				})
				defer srv.asyncWorker.Stop()
				org := *srv.TenantStore.Get("org-runtime")
				org.Routing = &tenant.RoutingConfig{ModelFallbacks: map[string][]string{"first": {"second"}}}
				if err := srv.TenantStore.Set("org-runtime", &org); err != nil {
					t.Fatal(err)
				}
				w := policyRouteSend(srv, "/v1/chat/completions", `{"model":"first",`+stream+`"messages":[{"role":"user","content":"hello"}]}`, "")
				if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "the second answer") || counted.runs.Load() != 1 {
					t.Errorf("HTTP %d, and the check ran %d times, want once: %.300s", w.Code, counted.runs.Load(), w.Body)
				}
			})
		}
	}
}
