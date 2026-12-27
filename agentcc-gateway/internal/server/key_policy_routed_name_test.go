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
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// routedNameServer has two providers, one and two, of the model first, the policy of the
// rules, and a list of the calls that the providers got.
func routedNameServer(t *testing.T, mode, action, pipelineMode string, rules []string, down bool, route func(*config.Config)) (*Server, *runtimePolicyAudit, func() string) {
	t.Helper()
	var mu sync.Mutex
	var calls []string
	upstream := func(id string) string {
		answers := &dialectUpstream{reply: "the answer"}
		s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Method == http.MethodPost {
				body, _ := io.ReadAll(r.Body)
				var asked struct{ Model string }
				_ = json.Unmarshal(body, &asked)
				mu.Lock()
				calls = append(calls, id+":"+asked.Model)
				mu.Unlock()
				if down && id == "one" {
					w.WriteHeader(http.StatusServiceUnavailable)
					fmt.Fprint(w, `{"error":{"type":"server_error","message":"synthetic: down"}}`)
					return
				}
				r.Body = io.NopCloser(bytes.NewReader(body))
			}
			answers.ServeHTTP(w, r)
		}))
		t.Cleanup(s.Close)
		return s.URL
	}
	policy := runtimePolicy("unused", mode, action, true, nil)
	policy.Checks = map[string]*tenant.GuardrailCheck{}
	for i, rule := range rules {
		policy.Checks[fmt.Sprintf("models-%d", i+1)] = &tenant.GuardrailCheck{Enabled: true, Action: action, ConfidenceThreshold: .5, Config: map[string]interface{}{"expression": rule}}
	}
	srv, audit := runtimePolicyServer(t, upstream("unused"), &tenant.GuardrailConfig{PipelineMode: pipelineMode, KeyPolicies: []*tenant.KeyGuardrailPolicy{policy}}, nil, func(c *config.Config) {
		for _, id := range []string{"one", "two"} {
			c.Providers[id] = config.ProviderConfig{BaseURL: upstream(id), APIKey: "k", APIFormat: "openai", Models: []string{"first"}}
		}
		c.Routing.DefaultStrategy = "round-robin"
		route(c)
	})
	t.Cleanup(srv.asyncWorker.Stop)
	return srv, audit, func() string {
		mu.Lock()
		defer mu.Unlock()
		return strings.Join(calls, " ")
	}
}

func routedNameAsk(srv *Server, path, model string, stream bool) *httptest.ResponseRecorder {
	body := `{"model":%q,"stream":%v,"input":"hello"}`
	if path == "/v1/chat/completions" {
		body = `{"model":%q,"stream":%v,"messages":[{"role":"user","content":"hello"}]}`
	}
	r := httptest.NewRequest(http.MethodPost, path, strings.NewReader(fmt.Sprintf(body, model, stream)))
	r.Header.Set("Authorization", "Bearer sk-agentcc-runtime-a")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, r)
	return w
}

func aliasOf(targets ...config.RoutingTargetConfig) func(*config.Config) {
	return func(c *config.Config) {
		c.Routing.Targets = map[string][]config.RoutingTargetConfig{"fast": targets}
		c.Routing.Failover = config.FailoverConfig{Enabled: len(targets) > 1, MaxAttempts: 2, OnStatusCodes: []int{503}}
	}
}

func guardrailHeaders(h http.Header) (found []string) {
	for name := range h {
		if strings.Contains(strings.ToLower(name), "guardrail") {
			found = append(found, name+": "+h.Get(name))
		}
	}
	return found
}

// routedNameRules are sets of rules on the model, with the status of a call that asks for
// fast, which stands for first: where the rules read the name that is sent, as on chat, and
// where they read the asked one, as on /v1/responses. There an allow list that has fast and
// not first leaves a note.
var routedNameRules = []struct {
	name            string
	rules           []string
	chat, responses int
	note            bool
}{
	{"denies the asked name", []string{`request.model == "fast"`}, 200, 403, false},
	{"denies the routed name", []string{`request.model == "first"`}, 403, 403, false},
	{"allows the asked name alone", []string{`request.model != "fast"`}, 403, 200, true},
	{"allows the routed name alone", []string{`request.model != "first"`}, 200, 403, false},
	{"allows both", []string{`!(request.model in ["fast", "first"])`}, 200, 200, false},
	{"denies by a pattern", []string{`request.model matches "^fir"`}, 403, 403, false},
	{"allows by a pattern", []string{`!(request.model matches "^fa")`}, 403, 200, true},
	{"allows by a pattern and denies the routed name by another", []string{`!(request.model matches "^fa")`, `request.model matches "^fir"`}, 403, 403, false},
	{"allows by a pattern and denies a third name by another", []string{`!(request.model matches "^fa")`, `request.model matches "^sec"`}, 403, 200, true},
	{"both patterns in one rule, the routed name denied", []string{`!(request.model matches "^fa") || request.model matches "^fir"`}, 403, 403, false},
	{"both patterns in one rule, a third name denied", []string{`!(request.model matches "^fa") || request.model matches "^sec"`}, 403, 200, true},
	{"does not read the model", []string{`len(request.messages) > 9`}, 200, 200, false},
	{"denies the routed name of a longer request", []string{`request.model == "first" && len(request.messages) > 9`}, 200, 200, false},
}

// The caller asks for fast, which stands for first. On /v1/responses a policy of the key
// reads both names. A rule that refuses one of them by its name refuses the call. A rule
// that lists fast among the models that it allows, and not first, lets it pass, and the
// log says so. On chat a policy reads the model that is sent, as before.
func TestKeyPolicy_ResponsesReadsTheRoutedModelToo(t *testing.T) {
	alias := aliasOf(config.RoutingTargetConfig{Provider: "one", ModelOverride: "first"})
	conditional := func(c *config.Config) {
		c.Routing.ConditionalRoutes = []config.ConditionalRouteConfig{{Name: "fast is first",
			Condition: config.ConditionConfig{Field: "model", Op: "$eq", Value: "fast"},
			Action:    config.RouteActionConfig{Provider: "one", ModelOverride: "first"}}}
	}
	ways := []struct {
		name  string
		route func(*config.Config)
		down  bool
		calls string
	}{
		{"an alias", alias, false, "one:first"},
		{"a conditional route", conditional, false, "one:first"},
		{"a second provider", aliasOf(config.RoutingTargetConfig{Provider: "one", ModelOverride: "first"}, config.RoutingTargetConfig{Provider: "two", ModelOverride: "first"}), true, "one:first two:first"},
	}
	for _, tc := range routedNameRules {
		for i, way := range ways {
			for _, run := range []struct{ mode, pipeline string }{{"enforce", ""}, {"enforce", "sequential"}, {"monitor", ""}} {
				if i > 0 && (run.mode == "monitor" || run.pipeline != "") {
					continue
				}
				bothShapes(t, func(t *testing.T, stream bool) {
					t.Run(strings.Join([]string{tc.name, way.name, run.mode + run.pipeline}, "/"), func(t *testing.T) {
						refusals := map[string]string{}
						for path, want := range map[string]int{"/v1/chat/completions": tc.chat, "/v1/responses": tc.responses} {
							srv, audit, calls := routedNameServer(t, run.mode, "block", run.pipeline, tc.rules, way.down, way.route)
							matched := want == 403
							if run.mode == "monitor" {
								want = 200
							}
							w := routedNameAsk(srv, path, "fast", stream)
							if w.Code != want || strings.Contains(w.Body.String(), "the answer") != (want == 200) {
								t.Fatalf("%s: HTTP %d, want %d: %.300s", path, w.Code, want, w.Body)
							}
							if got := calls(); got != map[bool]string{true: way.calls}[want == 200] {
								t.Errorf("%s: the calls were %q", path, got)
							}
							if want == 403 {
								refusals[path] = w.Body.String()
							}
							notes, others := 0, 0
							results, _ := audit.snapshot()
							for _, r := range results {
								if !r.LogOnly {
									others++
									continue
								}
								notes++
								if r.Action != "log" || r.Outcome != "logged" || r.WouldAction != "" || r.Mode != "monitor" || r.PolicyID != "runtime-policy" || r.Message == "" || strings.Contains(r.Message, "first") {
									t.Errorf("%s: the note is %+v", path, r)
								}
							}
							// A policy that only watches goes on after a match, to its other checks.
							noted := tc.note || run.mode == "monitor" && len(tc.rules) > 1
							if wantNotes := map[bool]int{true: 1}[noted && path == "/v1/responses"]; notes != wantNotes {
								t.Errorf("%s: %d notes in the log, want %d: %+v", path, notes, wantNotes, results)
							}
							if (others > 0) != matched {
								t.Errorf("%s: the log has %d matches: %+v", path, others, results)
							}
							if !matched {
								if audit.flags.GuardrailTriggered || audit.flags.GuardrailMonitored {
									t.Errorf("%s: the log counts a match: %+v", path, audit.flags)
								}
								if found := guardrailHeaders(w.Header()); found != nil {
									t.Errorf("%s: the answer names a guardrail: %v", path, found)
								}
							}
						}
						if chat, responses := refusals["/v1/chat/completions"], refusals["/v1/responses"]; len(tc.rules) == 1 && chat != "" && responses != "" && chat != responses {
							t.Errorf("the refusal on /v1/responses is not the one on chat:\n%s\n%s", responses, chat)
						}
					})
				})
			}
		}
	}
}

// A check that only warns warns for the routed model too, and a note is no warning.
func TestKeyPolicy_AWarningReadsTheRoutedModelToo(t *testing.T) {
	alias := aliasOf(config.RoutingTargetConfig{Provider: "one", ModelOverride: "first"})
	for rule, warned := range map[string]bool{`request.model == "first"`: true, `request.model != "fast"`: false} {
		bothShapes(t, func(t *testing.T, stream bool) {
			srv, audit, _ := routedNameServer(t, "enforce", "warn", "", []string{rule}, false, alias)
			w := routedNameAsk(srv, "/v1/responses", "fast", stream)
			results, _ := audit.snapshot()
			if w.Code != 200 || len(results) != 1 || results[0].LogOnly == warned {
				t.Fatalf("%s: HTTP %d, %+v", rule, w.Code, results)
			}
			if found := guardrailHeaders(w.Header()); (len(found) > 0) != warned {
				t.Errorf("%s: the answer's headers are %v", rule, found)
			}
		})
	}
}

// The name of the provider in front of a model does not make it another one: a rule can
// list or deny the model with it or without it. Chat reads it as it is sent.
func TestKeyPolicy_ResponsesReadsTheRoutedModelWithoutItsProvider(t *testing.T) {
	sentAs := func(asked string) func(*config.Config) {
		return func(c *config.Config) {
			c.Routing.Targets = map[string][]config.RoutingTargetConfig{asked: {{Provider: "one", ModelOverride: "one/first"}}}
		}
	}
	for _, tc := range []struct {
		name, asked, rule      string
		chat, responses, notes int
	}{
		{"the model is listed", "fast", `!(request.model in ["fast", "first"])`, 403, 200, 0},
		{"the model is listed with its provider", "fast", `!(request.model in ["fast", "one/first"])`, 200, 200, 0},
		{"neither is listed", "fast", `request.model != "fast"`, 403, 200, 1},
		{"the model is denied", "fast", `request.model == "first"`, 200, 403, 0},
		{"the model is denied with its provider", "fast", `request.model == "one/first"`, 403, 403, 0},
		{"no alias, only the asked name is listed", "first", `request.model != "first"`, 403, 200, 0},
		{"no alias, the sent name is denied", "first", `request.model == "one/first"`, 403, 403, 0},
	} {
		bothShapes(t, func(t *testing.T, stream bool) {
			for path, want := range map[string]int{"/v1/chat/completions": tc.chat, "/v1/responses": tc.responses} {
				srv, audit, calls := routedNameServer(t, "enforce", "block", "", []string{tc.rule}, false, sentAs(tc.asked))
				w := routedNameAsk(srv, path, tc.asked, stream)
				results, _ := audit.snapshot()
				notes := 0
				for _, r := range results {
					if r.LogOnly {
						notes++
					}
				}
				if wantNotes := map[string]int{"/v1/responses": tc.notes}[path]; w.Code != want || notes != wantNotes {
					t.Errorf("%s, %s: HTTP %d, want %d, %d notes, want %d, calls %q: %.300s", tc.name, path, w.Code, want, notes, wantNotes, calls(), w.Body)
				}
			}
		})
	}
}

// A failover to a further model is checked under that model's own name. What was noted of
// the first one stands in the log once.
func TestKeyPolicy_ANoteIsWrittenOnceAlsoWithAFailoverToAnotherModel(t *testing.T) {
	route := func(c *config.Config) {
		aliasOf(config.RoutingTargetConfig{Provider: "one", ModelOverride: "first"}, config.RoutingTargetConfig{Provider: "two", ModelOverride: "second"})(c)
		two := c.Providers["two"]
		two.Models = []string{"second"}
		c.Providers["two"] = two
	}
	for _, tc := range []struct {
		rule  string
		code  int
		calls string
		notes int
	}{
		{`!(request.model in ["fast", "second"])`, 200, "one:first two:second", 1},
		{`request.model == "second"`, 403, "one:first", 0},
	} {
		bothShapes(t, func(t *testing.T, stream bool) {
			srv, audit, calls := routedNameServer(t, "enforce", "block", "", []string{tc.rule}, true, route)
			w := routedNameAsk(srv, "/v1/responses", "fast", stream)
			results, _ := audit.snapshot()
			notes := 0
			for _, r := range results {
				if r.LogOnly {
					notes++
				}
			}
			if w.Code != tc.code || calls() != tc.calls || notes != tc.notes {
				t.Errorf("%s: HTTP %d, calls %q, %d notes, want %+v: %.300s", tc.rule, w.Code, calls(), notes, tc, w.Body)
			}
		})
	}
}

// An organization's own provider gets the name that it lists, first, for a call that asks
// for it with the provider in front. A rule on first holds for that call too. It is no other
// model, so nothing is noted.
func TestKeyPolicy_ResponsesReadsTheNameThatAnOwnProviderGets(t *testing.T) {
	for _, tc := range []struct {
		name, rule string
		code       int
	}{
		{"the model is denied", `request.model == "first"`, 403},
		{"the asked name is denied", `request.model == "one/first"`, 403},
		{"the asked name alone is listed", `request.model != "one/first"`, 200},
		{"the model alone is listed", `request.model != "first"`, 403},
		{"another model is denied", `request.model == "second"`, 200},
		{"a rule on the length", `len(request.model) < 6`, 200},
		{"names without a provider alone", `request.model matches "^[a-z0-9.-]+$"`, 200},
	} {
		bothShapes(t, func(t *testing.T, stream bool) {
			srv, audit, calls := routedNameServer(t, "enforce", "block", "", []string{tc.rule}, false, func(*config.Config) {})
			org := *srv.TenantStore.Get("org-runtime")
			org.Providers = map[string]*tenant.ProviderConfig{"one": {BaseURL: srv.cfg.Providers["one"].BaseURL, APIKey: "k", APIFormat: "openai", Models: []string{"first"}, Enabled: true}}
			if err := srv.TenantStore.Set("org-runtime", &org); err != nil {
				t.Fatal(err)
			}
			w := routedNameAsk(srv, "/v1/responses", "one/first", stream)
			results, _ := audit.snapshot()
			if w.Code != tc.code || calls() != map[int]string{200: "one:first"}[tc.code] {
				t.Errorf("%s: HTTP %d, want %d, calls %q: %.300s", tc.name, w.Code, tc.code, calls(), w.Body)
			}
			if tc.code == 200 && len(results) != 0 {
				t.Errorf("%s: the log has %+v", tc.name, results)
			}
		})
	}
}
