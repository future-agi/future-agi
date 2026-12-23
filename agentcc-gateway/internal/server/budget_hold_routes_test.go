package server

import (
	_ "embed"
	"fmt"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/capability"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/providers/speech"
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
	// room. A stream and Responses end there.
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
			budgetRoute{name: e.name + "_stream", route: "POST " + e.path, errors: e.errors, failover: post(e.path, m+e.body+`,"stream":true}`)})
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
		if strings.HasSuffix(e.name, "count_tokens") || e.unserved != 0 {
			continue // holds nothing
		}
		rows = append(rows, budgetRoute{name: "one_provider/" + e.name, route: e.route, errors: e.errors, open: func(t *testing.T) budgetGateway {
			srv, calls := orgPolicyGateway(t, e.format, nil)
			return budgetGateway{srv: srv, org: orgPolicyOrg, calls: func() int { return int(calls.Load()) }, send: func() string { return budgetAnswer(e.call(srv)) }}
		}})
	}

	for route, body := range map[string]string{"/v1/decisions": decisionOAIBody, "/v1/systemone": decisionSysBody} {
		rows = append(rows, budgetRoute{name: route, route: "POST " + route, open: func(t *testing.T) budgetGateway {
			g := newDecisionGateway(t, decisionGatewayOptions{})
			return budgetGateway{srv: g.srv, org: "org-a", calls: g.upstream.calls, send: func() string { return budgetAnswer(g.post(t, keyByok, body)) }}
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
					// The providers the budget had no room for, by the call's attempts.
					var want []string
					if tc.name != "at_admission" {
						for _, target := range targets {
							if strings.HasPrefix(target.provider, "allowed-") {
								want = append(want, target.provider)
							}
						}
					}
					if tc.fallbackOf != "" {
						want = append(want, tc.fallbackOf)
					}
					run(t, row, g, tc.dear, func(t *testing.T) {
						var got []string
						for _, attempt := range probe.seen() {
							if provider, _, _ := strings.Cut(attempt, " "); strings.HasSuffix(attempt, " skipped skipped_budget") {
								got = append(got, provider)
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
