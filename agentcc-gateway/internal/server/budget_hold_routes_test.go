package server

import (
	"cmp"
	_ "embed"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/capability"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/providers/speech"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// budgetRoute is one call of a route that holds budget.
type budgetRoute struct {
	name   string
	route  string // its row in testdata/budget-hold-route-inventory.txt
	errors string // "anthropic", "google", or "stored" in a job's result; "" is OpenAI's
	open   func(t *testing.T) budgetGateway
	// failover is what a call sends where a refused provider gives way to
	// another; targets are those providers, nil for two that serve it.
	failover func(t *testing.T, srv *Server) string
	targets  []orgPolicyTarget
	// fallback says that the model fallback is tried after targets with no
	// room. Responses ends there.
	fallback bool
}

// budgetGateway is a gateway that serves the call: calls counts what its
// providers got, and send makes the call and returns the answer.
type budgetGateway struct {
	srv    *Server
	org    string
	calls  func() int
	send   func() string
	plugin []pipeline.Plugin // runs beside auth and the budget
}

func budgetAnswer(w *httptest.ResponseRecorder) string {
	return fmt.Sprintf("%d Retry-After=%s %s", w.Code, w.Header().Get("Retry-After"), w.Body)
}

func budgetRoutes() []budgetRoute {
	var rows []budgetRoute

	// Chat, Messages and Responses, and what runs through chat.
	post := func(path, body string) func(*testing.T, *Server) string {
		return func(_ *testing.T, srv *Server) string {
			return budgetAnswer(orgPolicyPost(srv, orgPolicyKey, path, body))
		}
	}
	const m = `{"model":"` + orgPolicyModel + `",`
	for _, e := range []struct{ name, path, body, errors string }{
		{"chat", "/v1/chat/completions", `"messages":[{"role":"user","content":"hi"}]`, ""},
		{"messages", "/v1/messages", `"max_tokens":5,"messages":[{"role":"user","content":"hi"}]`, "anthropic"},
		{"responses", "/v1/responses", `"input":"hi"`, ""},
	} {
		rows = append(rows,
			budgetRoute{name: e.name, route: "POST " + e.path, errors: e.errors, fallback: e.name != "responses", failover: post(e.path, m+e.body+`}`)},
			budgetRoute{name: e.name + "_stream", route: "POST " + e.path, errors: e.errors, fallback: e.name != "responses", failover: post(e.path, m+e.body+`,"stream":true}`)})
	}
	const chatBody = m + `"messages":[{"role":"user","content":"hi"}]}`
	// Tried first, a provider with no background support is what the run's error names.
	withoutBackground := []orgPolicyTarget{{"openrouter", http.StatusOK}, {"allowed-a", http.StatusOK}}
	rows = append(rows,
		budgetRoute{name: "responses_background", route: "POST /v1/responses", targets: withoutBackground,
			failover: post("/v1/responses", m+`"input":"hi","background":true}`)},
		budgetRoute{name: "responses_background_stream", route: "POST /v1/responses", targets: withoutBackground,
			failover: post("/v1/responses", m+`"input":"hi","background":true,"stream":true}`)},
		budgetRoute{name: "async_job", route: "POST /v1/chat/completions", errors: "stored", fallback: true, failover: func(t *testing.T, srv *Server) string {
			w := objCall(t, srv, http.MethodPost, "/v1/chat/completions", orgPolicyKey, chatBody, map[string]string{"x-agentcc-async": "true"})
			if w.Code != http.StatusAccepted {
				return budgetAnswer(w)
			}
			job := waitAsyncJob(t, srv, orgPolicyKey, mediaDecode(t, w)["job_id"].(string))
			return fmt.Sprint(job["status"], " ", job["error"])
		}},
		budgetRoute{name: "batch_line", route: "POST /v1/batches", errors: "stored", fallback: true, failover: func(t *testing.T, srv *Server) string {
			w := callerAPIReq(t, srv, http.MethodPost, "/v1/batches", orgPolicyKey, `{"requests":[`+chatBody+`]}`)
			if w.Code != http.StatusAccepted {
				return budgetAnswer(w)
			}
			id := mediaDecode(t, w)["batch_id"].(string)
			callerIdemAwait(t, srv, orgPolicyKey, id, func(status string) bool { return status == "completed" || status == "failed" })
			line := mediaDecode(t, callerAPIReq(t, srv, http.MethodGet, "/v1/batches/"+id, orgPolicyKey, nil))["results"].([]any)[0].(map[string]any)
			return fmt.Sprint(line["status"], " ", line["error"])
		}},
		budgetRoute{name: "a2a_task", route: "POST /v1/a2a", errors: "stored", fallback: true, failover: func(t *testing.T, srv *Server) string {
			reply, err := sendA2ATask(srv, orgPolicyKey, orgPolicyModel, "")
			if err != nil {
				return err.Error()
			}
			return fmt.Sprint(reply.task.Status.State, " ", reply.task.Status.Message)
		}},
	)

	// The endpoints that call one provider, in its own format and in another.
	single := orgPolicyEndpoints()
	for _, e := range single {
		switch e.name {
		case "messages", "completions", "completions_stream":
			e.name, e.format = e.name+"_anthropic", "anthropic"
		case "gemini_generate", "gemini_stream":
			e.name, e.format = e.name+"_openai", "openai"
		default:
			continue
		}
		single = append(single, e)
		if e.name == "messages_anthropic" {
			e.name, e.body = e.name+"_stream", strings.Replace(e.body, "{", `{"stream":true,`, 1)
			single = append(single, e)
		}
	}
	for _, e := range single {
		if strings.HasSuffix(e.name, "count_tokens") || e.unserved != 0 || orgPolicyStoredObject(e.path) {
			continue // holds nothing
		}
		if e.webSocket() {
			continue // the live_speech rows below
		}
		rows = append(rows, budgetRoute{name: "one_provider/" + e.name, route: e.route, errors: e.errors, open: func(t *testing.T) budgetGateway {
			srv, calls := e.gateway(t, nil)
			return budgetGateway{srv: srv, org: orgPolicyOrg, calls: func() int { return int(calls.Load()) }, send: func() string { return budgetAnswer(e.call(srv)) }}
		}})
	}

	rows = append(rows, budgetRoute{name: "capability_echo", route: "POST /v1/capabilities/echo", open: func(t *testing.T) budgetGateway {
		g := newCapcoreGateway(t, capcoreOrgConfig([]string{"echo-a"}, true), 0)
		g.grant(t, 1_000_000)
		return budgetGateway{srv: g.srv, org: capcoreOrg, plugin: []pipeline.Plugin{capability.NewPlugin()},
			calls: func() int { return g.vendors.calls["echo-a"] },
			send:  func() string { return budgetAnswer(g.post(t, "echo", `{"input":{"q":"hello"}}`)) }}
	}})
	for _, ep := range speech.Endpoints() {
		path := "/" + ep.Vendor + ep.Path
		rows = append(rows, budgetRoute{name: "live_speech" + path, route: "GET " + path, open: func(t *testing.T) budgetGateway {
			srv, dials := newSpeechGateServer(t, true)
			key, raw := srv.keyStore.Create("live", "owner", nil, nil, map[string]string{"org_id": orgPolicyOrg})
			key.KeyType = "internal"
			return budgetGateway{srv: srv, org: orgPolicyOrg, calls: func() int { return int(dials.Load()) }, send: func() string {
				return budgetAnswer(serveSpeech(t, srv, path+"?encoding=linear16&sample_rate=16000", "", map[string]string{"X-API-Key": raw, "Connection": "Upgrade", "Upgrade": "websocket",
					"Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="}))
			}}
		}})
	}
	return rows
}

// While the calls in flight hold what is left of a budget, every route that
// holds budget answers with the budget's 429 in its own error format, or
// stores it as the job's result, and sends nothing. That is so when the call
// finds no room at admission, and when no target or model fallback has room.
func TestNoBudgetRoomIsTheAnswerOnEveryRoute(t *testing.T) {
	http429 := "429 Retry-After=1 "
	wants := map[string][]string{
		"":          {http429, `"code":"budget_throttled"`},
		"anthropic": {http429, `"type":"rate_limit_error"`},
		"google":    {http429, `"status":"RESOURCE_EXHAUSTED"`},
		"stored":    {"budget_throttled"},
	}
	run := func(t *testing.T, row budgetRoute, g budgetGateway, dear func(a budgetplugin.Attempt) bool, refused func(t *testing.T)) {
		budget := hopBudget(g.org, func(a budgetplugin.Attempt) float64 {
			switch {
			case a.Model == "beside":
				return 0.5
			case dear(a):
				return 0.6
			}
			return 0.01
		})
		g.srv.handlers.engine = pipeline.NewEngine(append(g.plugin, authplugin.New(g.srv.keyStore, true), budget)...)

		end := holdBeside(t, budget, g.org)
		got := g.send()
		for _, want := range append(wants[row.errors], "the requests in flight hold what is left") {
			if !strings.Contains(got, want) {
				t.Errorf("answer %s, want %q in it", got, want)
				break
			}
		}
		if n := g.calls(); n != 0 {
			t.Errorf("%d provider calls, want none", n)
		}
		if refused != nil {
			refused(t)
		}
		end()
		got = g.send()
		if strings.Contains(got, "budget") || g.calls() == 0 {
			t.Errorf("answer %s after %d provider calls, want the call sent once there is room", got, g.calls())
		}
	}
	always := func(budgetplugin.Attempt) bool { return true }
	for _, row := range budgetRoutes() {
		t.Run(row.name, func(t *testing.T) {
			if row.open != nil {
				run(t, row, row.open(t), always, nil)
				return
			}
			atATarget := func(a budgetplugin.Attempt) bool {
				return strings.HasPrefix(a.Provider, "allowed-") && a.Provider != "allowed-routed"
			}
			targets := row.targets
			if targets == nil {
				targets = []orgPolicyTarget{{"allowed-a", http.StatusOK}, {"allowed-b", http.StatusOK}}
			}
			for _, tc := range []struct {
				name       string
				dear       func(budgetplugin.Attempt) bool
				fallbackOf string
			}{
				{"at_admission", always, ""},
				{"at_any_target", atATarget, ""},
				{"at_any_target_or_fallback", atATarget, "allowed-fallback"},
			} {
				if tc.fallbackOf != "" && !row.fallback {
					continue
				}
				t.Run(tc.name, func(t *testing.T) {
					srv, hosts, probe := newOrgPolicyFailoverGateway(t, nil, targets, tc.fallbackOf)
					g := budgetGateway{srv: srv, org: orgPolicyOrg, plugin: []pipeline.Plugin{probe}, send: func() string { return row.failover(t, srv) }, calls: func() (n int) {
						for _, host := range hosts {
							n += len(host.calls())
						}
						return n
					}}
					// Where the budget had no room, by the call's attempts.
					var want []string
					if tc.name != "at_admission" {
						for _, target := range targets {
							if strings.HasPrefix(target.provider, "allowed-") {
								want = append(want, target.provider+" "+orgPolicyModel)
							}
						}
					}
					if tc.fallbackOf != "" {
						want = append(want, tc.fallbackOf+" fallback-model")
					}
					run(t, row, g, tc.dear, func(t *testing.T) {
						var got []string
						for _, attempt := range probe.seen() {
							if target, ok := strings.CutSuffix(attempt, " skipped skipped_budget"); ok {
								got = append(got, target)
							}
						}
						if !slices.Equal(got, want) {
							t.Errorf("no room at %q, want %q", got, want)
						}
					})
				})
			}
		})
	}
}

// When no target has room, a model fallback that has room is called, on a
// stream too. The caller gets its answer, or its provider's error: a retry at
// the budget's word would not help with that.
func TestFallbackModelIsCalledWhenNoTargetHasRoom(t *testing.T) {
	for _, row := range budgetRoutes() {
		if !row.fallback {
			continue
		}
		for _, status := range []int{http.StatusOK, http.StatusInternalServerError} {
			t.Run(fmt.Sprintf("%s/fallback=%d", row.name, status), func(t *testing.T) {
				srv, hosts, probe := newOrgPolicyFailoverGateway(t, nil, []orgPolicyTarget{{"allowed-a", http.StatusOK}, {"allowed-b", http.StatusOK}}, "allowed-fallback")
				hosts["allowed-fallback"].status = status
				budget := noRoomAtTargets()
				srv.handlers.engine = pipeline.NewEngine(authplugin.New(srv.keyStore, true), budget, probe)
				defer holdBeside(t, budget, orgPolicyOrg)()

				got := row.failover(t, srv)
				if failed := strings.Contains(got, "fixture upstream failure"); strings.Contains(got, "budget") || failed != (status != http.StatusOK) {
					t.Errorf("answer %s, want the fallback's %d", got, status)
				}
				for id, host := range hosts {
					want := 0
					if id == "allowed-fallback" {
						want = 1
					}
					if n := len(host.calls()); n != want {
						t.Errorf("%s got %d calls, want %d", id, n, want)
					}
				}
			})
		}
	}
}

// The same for a customer key, whose failover runs over its org's own
// providers.
func TestCustomerKeysFallbackModelIsCalledWhenNoTargetHasRoom(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			got, calls := noRoomFallbackAnswer(t, noRoomFallbackCall{key: orgPolicyCustomerKey, stream: stream, full: []string{"allowed-a", "allowed-b"}})
			if !strings.HasPrefix(got, "200") || calls != "allowed-fallback" {
				t.Errorf("answer %s after calls to %q, want 200 from the fallback alone", got, calls)
			}
		})
	}
}

// What the caller or its org says of fallbacks decides here too, "no room"
// being a 429. A fallback is for a run that sent nothing for want of room: not
// after an error that allows none, nor after targets that a rule refuses.
func TestNoBudgetRoomKeepsTheRulesOfTheModelFallback(t *testing.T) {
	const customer, gateway = orgPolicyCustomerKey, orgPolicyKey
	both := []string{"allowed-a", "allowed-b"}
	on500 := &tenant.RoutingConfig{Failover: &tenant.FailoverConfig{Enabled: true, MaxAttempts: 2, OnStatusCodes: []int{500}}}
	on401 := &tenant.RoutingConfig{Failover: &tenant.FailoverConfig{Enabled: true, MaxAttempts: 2, OnStatusCodes: []int{401}}}
	off := &tenant.RoutingConfig{}
	if err := json.Unmarshal([]byte(`{"fallback_enabled":false}`), off); err != nil {
		t.Fatal(err)
	}
	two := &tenant.RoutingConfig{FallbackEnabled: true, ModelFallbacks: map[string][]string{orgPolicyModel: {"fallback-model", "second-model"}}}
	noChain := &tenant.RoutingConfig{FallbackEnabled: true, ModelFallbacks: map[string][]string{orgPolicyModel: {}}}
	refuseBoth := &tenant.RoutingConfig{ProviderLock: &tenant.ProviderLockConfig{Enabled: true, DenyProviders: both}}
	for _, tc := range []struct {
		name  string
		keys  []string
		call  noRoomFallbackCall
		want  string
		calls string
	}{
		{"the request turns fallback off", []string{customer, gateway}, noRoomFallbackCall{full: both, config: `{"fallback":{"enabled":false}}`}, "429 budget_throttled", ""},
		{"the request's list has no 429", []string{customer, gateway}, noRoomFallbackCall{full: both, config: `{"fallback":{"on_status_codes":[500]}}`}, "429 budget_throttled", ""},
		{"the request's list has 429", []string{customer, gateway}, noRoomFallbackCall{full: both, config: `{"fallback":{"on_status_codes":[429]}}`}, "200", "allowed-fallback"},
		{"the org's chain for the model is empty", []string{customer, gateway}, noRoomFallbackCall{full: both, rules: noChain}, "429 budget_throttled", ""},
		{"the org turns fallback off", []string{customer}, noRoomFallbackCall{full: both, rules: off}, "429 budget_throttled", ""},
		{"no room at the first of two fallbacks", []string{customer}, noRoomFallbackCall{full: append(both, "allowed-fallback"), rules: two}, "200", "allowed-routed"},
		{"the first of two fallbacks fails", []string{customer}, noRoomFallbackCall{full: both, statusFallback: http.StatusInternalServerError, rules: two}, "200", "allowed-fallback allowed-routed"},
		{"the first of two fallbacks fails and the other has no room", []string{customer},
			noRoomFallbackCall{full: append(both, "allowed-routed"), statusFallback: http.StatusInternalServerError, rules: two}, "502 provider_500", "allowed-fallback"},
		{"the org's list has no 429", []string{customer}, noRoomFallbackCall{full: both, rules: on500}, "429 budget_throttled", ""},
		{"the other target answers an error that allows none", []string{customer}, noRoomFallbackCall{full: both[:1], statusB: http.StatusBadRequest}, "400", "allowed-b"},
		{"the other target refuses the key", []string{customer, gateway}, noRoomFallbackCall{full: both[:1], statusB: http.StatusUnauthorized}, "200", "allowed-b allowed-fallback"},
		{"the org's list has only 401", []string{customer}, noRoomFallbackCall{full: both, rules: on401}, "429 budget_throttled", ""},
		{"a rule refuses the targets", []string{customer}, noRoomFallbackCall{rules: refuseBoth}, "403", ""},
		{"no room at the fallback either", []string{customer, gateway}, noRoomFallbackCall{full: append(both, "allowed-fallback")}, "429 budget_throttled", ""},
	} {
		for _, key := range tc.keys {
			for _, stream := range []bool{false, true} {
				t.Run(fmt.Sprintf("%s/%s/stream=%t", tc.name, key, stream), func(t *testing.T) {
					tc.call.key, tc.call.stream = key, stream
					got, calls := noRoomFallbackAnswer(t, tc.call)
					if !strings.HasPrefix(got, tc.want) || calls != tc.calls {
						t.Errorf("answer %s after calls to %q, want %s after calls to %q", got, calls, tc.want, tc.calls)
					}
				})
			}
		}
	}
}

// noRoomFallbackCall is a chat call whose failover targets are allowed-a and
// allowed-b, with fallback-model on allowed-fallback and second-model on
// allowed-routed.
type noRoomFallbackCall struct {
	key     string
	stream  bool
	full    []string // the providers the budget has no room for
	statusB int      // what allowed-b answers, 200 if unset
	// what allowed-fallback answers, 200 if unset
	statusFallback int
	config         string                // the request's x-agentcc-config
	rules          *tenant.RoutingConfig // the org's routing, with a failover of its own unless it has one
}

// noRoomFallbackAnswer sends c and returns its answer and the providers called.
func noRoomFallbackAnswer(t *testing.T, c noRoomFallbackCall) (answer, calls string) {
	t.Helper()
	rules := tenant.RoutingConfig{}
	if c.rules != nil {
		rules = *c.rules
	}
	own := rules.Failover
	routing := customerFailoverRouting(rules, 2)
	if own != nil {
		routing.Failover = own
	}
	srv, hosts, _ := newOrgPolicyFailoverGateway(t, routing, []orgPolicyTarget{{"allowed-a", http.StatusOK}, {"allowed-b", cmp.Or(c.statusB, http.StatusOK)}}, "allowed-fallback")
	hosts["allowed-fallback"].status = cmp.Or(c.statusFallback, http.StatusOK)
	org := *srv.handlers.tenantStore.Get(orgPolicyOrg)
	org.Providers["allowed-routed"].Models = []string{"second-model"}
	org.Providers["allowed-a"].Models = []string{orgPolicyModel}
	org.Providers["allowed-b"].Models = []string{orgPolicyModel}
	org.Providers["allowed-fallback"].Models = []string{"fallback-model"}
	srv.handlers.tenantStore.Set(orgPolicyOrg, &org)
	refuse := &refuseHolds{by: map[string]*models.APIError{}}
	for _, id := range c.full {
		refuse.by[id] = &models.APIError{Status: http.StatusTooManyRequests, Code: "budget_throttled", RetryAfterSec: 1}
	}
	srv.handlers.engine = pipeline.NewEngine(authplugin.New(srv.keyStore, true), refuse)

	headers := map[string]string{}
	if c.config != "" {
		headers["x-agentcc-config"] = c.config
	}
	w := objCall(t, srv, http.MethodPost, "/v1/chat/completions", c.key, fmt.Sprintf(failoverRoutes[0].body, orgPolicyModel, c.stream), headers)
	var called []string
	for id, host := range hosts {
		if len(host.calls()) > 0 {
			called = append(called, id)
		}
	}
	slices.Sort(called)
	return failoverAnswer(w), strings.Join(called, " ")
}

// noRoomAtTargets is a budget with room, beside the call that holdBeside
// admits, for any call but one to a failover target.
func noRoomAtTargets() *budgetplugin.Plugin {
	return hopBudget(orgPolicyOrg, func(a budgetplugin.Attempt) float64 {
		switch {
		case a.Model == "beside":
			return 0.5
		case a.Provider == "allowed-a", a.Provider == "allowed-b":
			return 0.6
		}
		return 0.01
	})
}

//go:embed testdata/budget-hold-route-inventory.txt
var budgetHoldRouteInventory string

// Every route a caller can execute is classed by whether its calls hold
// budget, and every "held" route has a row in budgetRoutes. A new route fails
// here until it is classed. The admin, public and discovery routes of
// cap-route-inventory.txt carry no model call of a caller.
func TestEveryRouteIsClassedByItsBudgetHold(t *testing.T) {
	classes := map[string]string{}
	for _, line := range strings.Split(budgetHoldRouteInventory, "\n") {
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		class, route, _ := strings.Cut(line, " ")
		if classes[route] != "" {
			t.Fatalf("duplicate inventory row: %s", route)
		}
		if class != "held" && class != "inherits" && !strings.HasPrefix(class, "no-hold:") {
			t.Fatalf("unknown class %s", class)
		}
		classes[route] = class
	}
	rows := map[string]bool{}
	for _, row := range budgetRoutes() {
		rows[row.route] = true
		if classes[row.route] != "held" {
			t.Errorf("%s has a row but is classed %q", row.route, classes[row.route])
		}
	}
	for route, class := range classes {
		if class == "held" && !rows[route] {
			t.Errorf("held route without a row: %s", route)
		}
	}
	callerless := capRouteClasses(t)
	for _, rt := range capInventoryServer(t).router.Routes() {
		route := rt.Method + " " + rt.Pattern
		switch callerless[route] {
		case "admin", "public", "discovery":
			continue
		}
		if classes[route] == "" {
			t.Errorf("unclassified route: %s", route)
		}
		classes[route] = "seen"
	}
	for route, class := range classes {
		if class != "seen" {
			t.Errorf("stale route classification: %s", route)
		}
	}
}
