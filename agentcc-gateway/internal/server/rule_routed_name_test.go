package server

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/expression"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// ruleRoutes is a request on every route on which rules on the model are checked. The model
// %s stands in its path or its body, and a provider in format answers it.
var ruleRoutes = []struct{ name, path, format, body string }{
	{"chat", "/v1/chat/completions", "openai", `{"model":"%s","messages":[{"role":"user","content":"hello"}]}`},
	{"chat, streamed", "/v1/chat/completions", "openai", `{"model":"%s","stream":true,"messages":[{"role":"user","content":"hello"}]}`},
	{"completions", "/v1/completions", "openai", `{"model":"%s","prompt":"hello"}`},
	{"embeddings", "/v1/embeddings", "openai", `{"model":"%s","input":"hello"}`},
	{"speech", "/v1/audio/speech", "openai", `{"model":"%s","input":"hello","voice":"alloy"}`},
	{"messages, as written", "/v1/messages", "anthropic", `{"model":"%s","max_tokens":9,"messages":[{"role":"user","content":"hello"}]}`},
	{"messages, as written and streamed", "/v1/messages", "anthropic", `{"model":"%s","max_tokens":9,"stream":true,"messages":[{"role":"user","content":"hello"}]}`},
	{"messages, translated", "/v1/messages", "openai", `{"model":"%s","max_tokens":9,"messages":[{"role":"user","content":"hello"}]}`},
	{"responses", "/v1/responses", "openai", `{"model":"%s","input":"hello"}`},
	{"responses, streamed", "/v1/responses", "openai", `{"model":"%s","input":"hello","stream":true}`},
	{"generateContent", "/v1beta/models/%s:generateContent", "gemini", `{"contents":[{"role":"user","parts":[{"text":"hello"}]}]}`},
	{"streamGenerateContent", "/v1beta/models/%s:streamGenerateContent", "gemini", `{"contents":[{"role":"user","parts":[{"text":"hello"}]}]}`},
	{"generateContent, translated", "/v1beta/models/%s:generateContent", "openai", `{"contents":[{"role":"user","parts":[{"text":"hello"}]}]}`},
	{"streamGenerateContent, translated", "/v1beta/models/%s:streamGenerateContent", "openai", `{"contents":[{"role":"user","parts":[{"text":"hello"}]}]}`},
	{"countTokens", "/v1beta/models/%s:countTokens", "gemini", `{"contents":[{"role":"user","parts":[{"text":"hello"}]}]}`},
	{"images", "/v1/images/generations", "openai", `{"model":"%s","prompt":"hello"}`},
	{"rerank", "/v1/rerank", "cohere", `{"model":"%s","query":"hello","documents":["a","b"]}`},
}

// ruleRouteAnswer answers each of ruleRoutes.
func ruleRouteAnswer(w http.ResponseWriter, r *http.Request) {
	switch path := r.URL.Path; {
	case path == "/v1/audio/speech":
		fmt.Fprint(w, "the answer")
	case path == "/v1/completions":
		fmt.Fprint(w, `{"id":"c","object":"text_completion","model":"first","choices":[{"index":0,"text":"the answer","finish_reason":"stop"}],"usage":{"prompt_tokens":5,"completion_tokens":3,"total_tokens":8}}`)
	case path == "/v1/images/generations":
		fmt.Fprint(w, `{"created":1,"data":[{"b64_json":"aGk="}]}`)
	case strings.HasSuffix(path, "/rerank"):
		fmt.Fprint(w, `{"id":"r","results":[{"index":0,"relevance_score":0.5}],"meta":{"billed_units":{"search_units":1}}}`)
	case strings.HasSuffix(path, ":countTokens"):
		fmt.Fprint(w, `{"totalTokens":5}`)
	default:
		(&dialectUpstream{reply: "the answer"}).ServeHTTP(w, r)
	}
}

// ruleRouteServer has the model first in format and fast as its alias. The rules are of
// the key, of the organization or of the gateway's configuration.
func ruleRouteServer(t *testing.T, of, format string, rules ...string) (srv *Server, audit *runtimePolicyAudit, calls func() int) {
	t.Helper()
	return ruleRouteServerWith(t, func(*config.Config) {}, of, format, rules...)
}

// aliasOfAGroup gives the key an access group with nick as the alias of first.
func aliasOfAGroup(c *config.Config) {
	c.Routing.AccessGroups = config.AccessGroupsConfig{"g": {Models: []string{"first"}, Aliases: map[string]string{"nick": "first"}}}
	c.Auth.Keys[0].Metadata["access_groups"] = "g"
}

func ruleRouteServerWith(t *testing.T, change func(*config.Config), of, format string, rules ...string) (srv *Server, audit *runtimePolicyAudit, calls func() int) {
	t.Helper()
	var sent atomic.Int32
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			sent.Add(1)
		}
		ruleRouteAnswer(w, r)
	}))
	t.Cleanup(up.Close)
	checks, static, configured := map[string]*tenant.GuardrailCheck{}, map[string]guardrails.Guardrail{}, []config.GuardrailRuleConfig(nil)
	for i, rule := range rules {
		name, cfg := fmt.Sprintf("models-%d", i+1), map[string]interface{}{"expression": rule}
		if of == "the configuration" {
			static[name] = expression.New(name, cfg)
			configured = append(configured, config.GuardrailRuleConfig{Name: name, Stage: "pre", Mode: "sync", Action: "block", Threshold: .5, Config: cfg})
			continue
		}
		checks[name] = &tenant.GuardrailCheck{Enabled: true, Action: "block", ConfidenceThreshold: .5, Config: cfg}
	}
	cfg := &tenant.GuardrailConfig{Checks: checks}
	if of == "the key" {
		policy := runtimePolicy("unused", "enforce", "block", true, nil)
		policy.Checks = checks
		cfg = &tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{policy}}
	}
	srv, audit = runtimePolicyServer(t, up.URL, cfg, static, func(c *config.Config) {
		c.Guardrails.Rules = configured
		c.Providers["one"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "k", APIFormat: format, Models: []string{"first"}}
		aliasOf(config.RoutingTargetConfig{Provider: "one", ModelOverride: "first"})(c)
		change(c)
	})
	t.Cleanup(srv.asyncWorker.Stop)
	return srv, audit, func() int { return int(sent.Load()) }
}

// A rule on the model holds by its own name and by an alias of it: one that denies it
// refuses the call, and one that allows it alone lets it through. So for a policy of the
// key where that reads the model of a whole request, for the organization's own check and
// for a rule of the gateway's configuration.
func TestARuleReadsTheModelByEachOfItsNames(t *testing.T) {
	for _, tc := range []struct {
		rule string
		code int
	}{
		{`request.model == "first"`, 403},
		{`!(request.model in ["first", "fast"])`, 200},
		{`request.model == "other"`, 200},
		{`request.model != "other"`, 403},
		{`request.model matches "^$"`, 200},
	} {
		for _, of := range []string{"the key", "the organization", "the configuration"} {
			for _, rt := range ruleRoutes {
				if of == "the key" && (rt.format == "gemini" || rt.name == "images" || rt.name == "rerank") {
					continue
				}
				for _, asked := range []string{"first", "fast"} {
					t.Run(strings.Join([]string{tc.rule, of, rt.name, asked}, "/"), func(t *testing.T) {
						srv, _, calls := ruleRouteServer(t, of, rt.format, tc.rule)
						w := ruleRouteSend(srv, rt.path, rt.body, asked)
						if want := map[int]int{200: 1}[tc.code]; w.Code != tc.code || calls() != want {
							t.Errorf("HTTP %d after %d calls, want %d after %d: %.200s", w.Code, calls(), tc.code, want, w.Body)
						}
					})
				}
			}
		}
	}
}

// On embeddings, speech, images and rerank the rules of the organization and of the
// configuration read the name that the caller asked for. What they refuse by it stays
// refused, a rule that names the routed model holds, and an allow list with the asked name
// alone goes on and leaves one note.
//
// An alias of the key's access group is one like that of a routing target. There a policy of
// the key is asked too: it reads the name that is sent on every route, so nothing is noted.
func TestARuleOfTheOrganizationReadsTheRoutedModelToo(t *testing.T) {
	for _, tc := range routedNameRules {
		for _, of := range []string{"the organization", "the configuration", "the organization, for nick", "the configuration, for nick", "the key, for nick"} {
			for _, rt := range ruleRoutes {
				of, change, asked, rules := of, func(*config.Config) {}, "fast", tc.rules
				if owner, ok := strings.CutSuffix(of, ", for nick"); ok {
					of, change, asked = owner, aliasOfAGroup, "nick"
					rules = strings.Split(strings.NewReplacer("fast", "nick", "^fa", "^ni").Replace(strings.Join(rules, "\n")), "\n")
				}
				want, noted := tc.chat, false
				if own := rt.name == "images" || rt.name == "rerank"; of == "the key" && (own || rt.name == "countTokens") {
					continue // a policy that blocks is refused there
				} else if of != "the key" && (own || rt.name == "embeddings" || rt.name == "speech") {
					want, noted = tc.responses, tc.note
				}
				if strings.Contains(strings.Join(rules, " "), "messages") {
					continue // about the text, which each of these routes has in its own form
				}
				t.Run(strings.Join([]string{tc.name, of, asked, rt.name}, "/"), func(t *testing.T) {
					srv, audit, calls := ruleRouteServerWith(t, change, of, rt.format, rules...)
					w := ruleRouteSend(srv, rt.path, rt.body, asked)
					if w.Code != want || calls() != map[int]int{200: 1}[want] {
						t.Fatalf("HTTP %d after %d calls, want %d: %.300s", w.Code, calls(), want, w.Body)
					}
					results, _ := audit.snapshot()
					if want == 403 {
						return
					}
					if (len(results) == 1) != noted || len(results) > 1 {
						t.Fatalf("the log has %+v, want a note: %v", results, noted)
					}
					if found := guardrailHeaders(w.Header()); found != nil || audit.flags.GuardrailTriggered || audit.flags.GuardrailMonitored {
						t.Errorf("the note counts as a match: %v, %+v", found, audit.flags)
					}
					if noted && (!results[0].LogOnly || results[0].Name != "models-1" || results[0].Mode != "monitor" || results[0].Outcome != "logged") {
						t.Errorf("the note is %+v", results[0])
					}
				})
			}
		}
	}
}

// An access group can have an alias that is spelled like the provider's own name of the
// model: first for one/first. The provider gets first again, so a policy of the key reads
// the asked name and the sent one as the same. On embeddings, speech and Responses it is
// asked about one/first too, and one that denies that name refuses the call there.
func TestAnAliasSpelledLikeTheProvidersOwnNameOfTheModel(t *testing.T) {
	own := []string{"embeddings", "speech", "images", "rerank"}
	refused := map[string][]string{
		"the key":           {"embeddings", "speech", "responses", "responses, streamed"},
		"the organization":  own,
		"the configuration": own,
	}
	spelledLikeIt := func(c *config.Config) {
		c.Routing.AccessGroups = config.AccessGroupsConfig{"g": {Models: []string{"one/first"}, Aliases: map[string]string{"first": "one/first"}}}
		c.Auth.Keys[0].Metadata["access_groups"] = "g"
	}
	for of, routes := range refused {
		for _, rt := range ruleRoutes {
			if of == "the key" && (rt.name == "images" || rt.name == "rerank" || rt.name == "countTokens") {
				continue // a policy that blocks is refused there
			}
			for rule, code := range map[string]int{`request.model == "one/first"`: 200, `request.model == "other"`: 200, `request.model == "first"`: 403} {
				if rule == `request.model == "one/first"` && slices.Contains(routes, rt.name) {
					code = 403
				}
				t.Run(strings.Join([]string{rule, of, rt.name}, "/"), func(t *testing.T) {
					srv, _, calls := ruleRouteServerWith(t, spelledLikeIt, of, rt.format, rule)
					w := ruleRouteSend(srv, rt.path, rt.body, "first")
					if w.Code != code || calls() != map[int]int{200: 1}[code] {
						t.Errorf("HTTP %d after %d calls, want %d: %.300s", w.Code, calls(), code, w.Body)
					}
				})
			}
		}
	}
}

// An organization's own provider gets first for a call that asks for one/first. A rule on
// first holds for that call on every route, as a rule on the asked name does where the rules
// read that one. It is no other model, so nothing is noted.
func TestARuleOfTheOrganizationReadsTheNameThatAnOwnProviderGets(t *testing.T) {
	for _, tc := range []struct {
		rule        string
		sent, asked int // where the rules read the name that is sent, and the asked one
	}{
		{`request.model == "first"`, 403, 403},
		{`request.model == "one/first"`, 200, 403},
		{`request.model != "one/first"`, 403, 200},
		{`request.model != "first"`, 200, 403},
		{`request.model == "other"`, 200, 200},
		{`len(request.model) < 6`, 403, 200},
	} {
		for _, rt := range ruleRoutes {
			want := tc.sent
			if rt.name == "embeddings" || rt.name == "speech" || rt.name == "images" || rt.name == "rerank" {
				want = tc.asked
			}
			t.Run(tc.rule+"/"+rt.name, func(t *testing.T) {
				srv, audit, calls := ruleRouteServer(t, "the organization", rt.format, tc.rule)
				org := *srv.TenantStore.Get("org-runtime")
				org.Providers = map[string]*tenant.ProviderConfig{"one": {BaseURL: srv.cfg.Providers["one"].BaseURL, APIKey: "k", APIFormat: rt.format, Models: []string{"first"}, Enabled: true}}
				if err := srv.TenantStore.Set("org-runtime", &org); err != nil {
					t.Fatal(err)
				}
				w := ruleRouteSend(srv, rt.path, rt.body, "one/first")
				results, _ := audit.snapshot()
				if w.Code != want || calls() != map[int]int{200: 1}[want] || want == 200 && len(results) != 0 {
					t.Errorf("HTTP %d after %d calls, want %d, the log has %+v: %.300s", w.Code, calls(), want, results, w.Body)
				}
			})
		}
	}
}

func ruleRouteSend(srv *Server, path, body, model string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(http.MethodPost, strings.Replace(path, "%s", model, 1), strings.NewReader(strings.Replace(body, "%s", model, 1)))
	r.Header.Set("Authorization", "Bearer sk-agentcc-runtime-a")
	r.Header.Set("anthropic-version", "2023-06-01")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, r)
	return w
}
