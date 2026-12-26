package server

import (
	"context"
	"fmt"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// runStopSend calls an API with headers (name, value pairs) and, for a JSON body, with
// meta spliced in. It reports the status, the body, and how often the call got through.
type runStopSend func(meta string, headers ...string) (status int, body string, calls int)

// runStopRoute is one API that sets a model to work.
type runStopRoute struct {
	name, org string
	start     func(t *testing.T) (*Server, runStopSend)
	inBody    bool // its JSON body can name the run
}

// runStopRoutes are those APIs. The run budget is in the pipeline of the two that leave
// the stop of a run in their headers to it.
func runStopRoutes(t *testing.T, budget pipeline.Plugin) []runStopRoute {
	t.Helper()
	var routes []runStopRoute
	gated := cgRoutes(t)
	for _, name := range []string{"openai chat", "openai chat stream", "anthropic messages", "mistral ocr"} {
		c := okCaseNamed(t, name)
		gated = append(gated, cgRoute{name: name, route: c.route, model: c.model, body: c.body, json: true})
	}
	for _, rt := range gated {
		routes = append(routes, runStopRoute{rt.name, okOrg, func(t *testing.T) (*Server, runStopSend) {
			var plugins []pipeline.Plugin
			if rt.runCounted {
				plugins = append(plugins, budget)
			}
			g := newOKGatewayWith(t, plugins)
			return g.srv, func(meta string, headers ...string) (int, string, int) {
				before := cgCalls(g)
				w := cgSend(t, g, rt, meta, headers...)
				return w.Code, w.Body.String(), cgCalls(g) - before
			}
		}, rt.json})
	}
	pairs := func(headers []string) map[string]string {
		out := map[string]string{}
		for i := 0; i+1 < len(headers); i += 2 {
			out[headers[i]] = headers[i+1]
		}
		return out
	}
	for _, sf := range otherAPISurfaces {
		if sf.path != "/v1/search" && sf.path != "/v1/videos" && !strings.Contains(sf.path, "/runs") {
			continue
		}
		routes = append(routes, runStopRoute{sf.name, postBlockOrg, func(t *testing.T) (*Server, runStopSend) {
			g, seen := newRF17Gateway(t, postBlockSetup{}), 0
			return g.srv, func(_ string, headers ...string) (int, string, int) {
				code, body := g.send(t, postBlockKey, sf, "hello", pairs(headers))
				n := g.providerCalls()
				if sf.path == "/v1/videos" {
					n = g.videoJobs(t)
				}
				n, seen = n-seen, n
				return code, body, n
			}
		}, false})
	}
	for _, sf := range decisionCheckSurfaces[:1] {
		routes = append(routes, runStopRoute{"decision, " + sf.name, postBlockOrg, func(t *testing.T) (*Server, runStopSend) {
			g, vendor := newDecisionCheckGateway(t, postBlockSetup{})
			return g.srv, func(_ string, headers ...string) (int, string, int) {
				before := vendor.count()
				with := pairs(headers)
				with["x-agentcc-provider-key"] = decisionCheckCallerKey
				code, body := g.doAs(t, postBlockInternalOrgKey, sf.path, sf.body("hello"), with)
				return code, body, vendor.count() - before
			}
		}, false})
	}
	routes = append(routes, runStopRoute{"speech relay", "_", func(t *testing.T) (*Server, runStopSend) {
		g := newSpeechDefaultModelGateway(t)
		return g.srv, func(_ string, headers ...string) (int, string, int) {
			g.mu.Lock()
			before := len(g.dialed)
			g.mu.Unlock()
			with := http.Header{}
			for name, value := range pairs(headers) {
				with.Set(name, value)
			}
			status, _ := g.openWith(t, deepgramSpeakNoModel, defaultModelKeyOpen, with)
			g.mu.Lock()
			defer g.mu.Unlock()
			body := ""
			if status == http.StatusPaymentRequired {
				body = agentbudget.CodeRunStopped // the handshake's body is not read
			}
			return status, body, len(g.dialed) - before
		}
	}, false})
	return routes
}

// A run that was stopped gets no answer on any API that sets a model to work, however the
// call names the run, and is answered again once the run is resumed. Other runs go on.
func TestAStoppedRunGetsNoAnswerOnAnyRoute(t *testing.T) {
	prefix := fmt.Sprintf("run-stop:%d:", time.Now().UnixNano())
	store := redisstate.NewAgentBudgetStore(r7AgentRedis(t, prefix), prefix)
	plugin := agentbudget.New(agentbudget.Deps{Store: store})
	ctx := context.Background()
	for i, route := range runStopRoutes(t, plugin) {
		t.Run(route.name, func(t *testing.T) {
			srv, send := route.start(t)
			srv.handlers.SetRunBudget(plugin)
			run := fmt.Sprintf("run-%d", i)
			served := func(when, run string) {
				t.Helper()
				// The stand-in for Gemini has no stream.
				if status, body, calls := send("", "x-agentcc-run-id", run); calls == 0 || (status >= 300 && !strings.Contains(body, "no such path")) {
					t.Fatalf("%s: HTTP %d after %d calls, want an answer: %s", when, status, calls, body)
				}
			}
			served("before the stop", run)
			if _, err := store.StopRun(ctx, route.org, run, "halt", time.Hour); err != nil {
				t.Fatal(err)
			}
			for _, headers := range [][]string{
				{"x-agentcc-run-id", run},
				{"x-omega-run-id", run},
				{"x-agentcc-budget-scope", run, "x-agentcc-run-id", "another"},
			} {
				if status, body, calls := send("", headers...); status != http.StatusPaymentRequired || calls != 0 || !strings.Contains(body, agentbudget.CodeRunStopped) {
					t.Errorf("%v: HTTP %d after %d calls, want 402 agent_run_stopped before any: %s", headers, status, calls, body)
				}
			}
			// Another field that is not valid does not lead around the stop.
			if status, body, calls := send("", "x-agentcc-run-id", run, "x-agentcc-turn", "many"); (status != http.StatusPaymentRequired && status != http.StatusBadRequest) || calls != 0 {
				t.Errorf("beside a wrong turn: HTTP %d after %d calls, want a refusal: %s", status, calls, body)
			}
			if route.inBody {
				if status, body, calls := send(`"metadata":{"agent":{"run_id":"` + run + `"}}`); status != http.StatusPaymentRequired || calls != 0 {
					t.Errorf("named in the body: HTTP %d after %d calls, want 402: %s", status, calls, body)
				}
			}
			served("another run", run+"-other")
			if _, err := store.ResumeRun(ctx, route.org, run); err != nil {
				t.Fatal(err)
			}
			served("after the resume", run)
		})
	}
}

// A run that is stopped while its call is under way sends nothing more: no retry, and no
// fallback model. The caller gets the provider's answer.
func TestACallUnderWayAtTheStopIsNotTriedAgain(t *testing.T) {
	prefix := fmt.Sprintf("run-stop-meanwhile:%d:", time.Now().UnixNano())
	store := redisstate.NewAgentBudgetStore(r7AgentRedis(t, prefix), prefix)
	for _, stream := range []bool{false, true} {
		for name, tc := range map[string]struct {
			run, stopped string
			calls        int
		}{
			"stopped":            {"run-1", "run-1", 1},
			"another run":        {"run-2", "run-1", 9},
			"a call without one": {"", "run-1", 9},
		} {
			t.Run(fmt.Sprintf("%s/stream=%v", name, stream), func(t *testing.T) {
				g := newCfgSecGateway(t, nil, nil)
				g.srv.handlers.SetRunBudget(agentbudget.New(agentbudget.Deps{Store: store}))
				if _, err := store.ResumeRun(context.Background(), cfgSecOrg, tc.stopped); err != nil {
					t.Fatal(err)
				}
				g.alpha.fail = func(string, int) int {
					if _, err := store.StopRun(context.Background(), cfgSecOrg, tc.stopped, "halt", time.Hour); err != nil {
						t.Error(err)
					}
					return http.StatusServiceUnavailable
				}
				g.beta.fail = g.alpha.fail
				headers := map[string]string{"x-agentcc-config": `{"retry":{"max_retries":2,"initial_delay":"1ms","on_status_codes":[503]},"fallback":{"targets":[{"model":"m-backup"},{"model":"m-third"}]}}`}
				if tc.run != "" {
					headers["x-agentcc-run-id"] = tc.run
				}
				w := cfgSecChat(g.srv, cfgSecByokKey, "m-primary", stream, "", headers)
				if calls := g.alpha.count() + g.beta.count(); calls != tc.calls || w.Code != http.StatusBadGateway || !strings.Contains(w.Body.String(), "provider_503") {
					t.Errorf("HTTP %d after %d calls, want the provider's 503 after %d: %s", w.Code, calls, tc.calls, w.Body)
				}
			})
		}
	}
}

// The tool calls of a run and its model calls can be in different budget scopes. Once the
// control plane has stopped each of them at one gateway, no call of the run goes through at
// any gateway on the same store, and another run goes on.
func TestAStopOfEachScopeOfARunHoldsOnEveryGateway(t *testing.T) {
	prefix := fmt.Sprintf("run-stop-scopes:%d:", time.Now().UnixNano())
	client := r7AgentRedis(t, prefix)
	store := redisstate.NewAgentBudgetStore(client, prefix)
	type gateway struct {
		*okGateway
		tools *mcp.EnvelopeRunGuard
	}
	var gateways []gateway
	for range 2 {
		budget := agentbudget.New(agentbudget.Deps{Store: store})
		g := newOKGatewayWith(t, []pipeline.Plugin{budget})
		g.srv.handlers.SetRunBudget(budget)
		gateways = append(gateways, gateway{g, mcp.NewRunGuard(mcp.RunGuardConfig{
			States: agentbudget.NewScopes(store, time.Minute), Calls: redisstate.NewToolCallBudgetStore(client), KeyPrefix: prefix})})
	}
	var routes []cgRoute
	for _, name := range []string{"openai chat", "anthropic messages", "openai responses", "openai embeddings"} {
		c := okCaseNamed(t, name)
		routes = append(routes, cgRoute{name: name, route: c.route, model: c.model, body: c.body, json: true})
	}
	// The run's tool calls send no scope, and its model calls one, in a header or in the body.
	check := func(when, run, scope string, refused bool) {
		t.Helper()
		for i, g := range gateways {
			denial := g.tools.Check(&mcp.CallContext{ToolCallID: fmt.Sprintf("%s-%s-%d", when, run, i), Agent: models.AgentContext{RunID: run}, Principal: mcp.Principal{OrgID: okOrg}})
			if (denial != nil) != refused || refused && denial.Code != agentbudget.CodeRunStopped {
				t.Errorf("%s: a tool call of %s at gateway %d: %+v", when, run, i+1, denial)
			}
			for _, rt := range routes {
				for _, inBody := range []bool{false, true} {
					before, meta, headers := cgCalls(g.okGateway), "", []string{"x-agentcc-run-id", run, "x-agentcc-budget-scope", scope}
					if inBody {
						meta, headers = `"metadata":{"agent":{"run_id":"`+run+`","budget_scope":"`+scope+`"}}`, nil
					}
					w := cgSend(t, g.okGateway, rt, meta, headers...)
					if calls := cgCalls(g.okGateway) - before; (w.Code == http.StatusPaymentRequired) != refused || (calls == 0) != refused {
						t.Errorf("%s: %s of %s at gateway %d, in the body %v: HTTP %d after %d calls: %s", when, rt.name, run, i+1, inBody, w.Code, calls, w.Body)
					}
				}
			}
		}
	}
	check("before", "run-1", "models", false)
	admin := adminGuardServer(t, prefix, client)
	for _, scope := range []string{"models", "run-1"} {
		if w := serve(admin, "POST", "/-/orgs/"+okOrg+"/runs/"+scope+"/stop", "", adminGuardBearer); w.Code != http.StatusOK {
			t.Fatalf("stop of %s: %d %s", scope, w.Code, w.Body)
		}
	}
	check("stopped", "run-1", "models", true)
	check("beside it", "run-2", "others", false)
}

// The log names the run of a call on every API, so that the run can be found and stopped.
func TestTheLogNamesTheRunOnEveryRoute(t *testing.T) {
	routes := cgRoutes(t)
	for _, name := range []string{"openai chat", "anthropic messages", "mistral ocr"} {
		c := okCaseNamed(t, name)
		routes = append(routes, cgRoute{name: name, route: c.route, model: c.model, body: c.body})
	}
	for _, rt := range routes {
		t.Run(rt.name, func(t *testing.T) {
			g := newOKGateway(t)
			if w := cgSend(t, g, rt, "", "x-agentcc-run-id", "run-1", "x-agentcc-budget-scope", "scope-1"); cgCalls(g) == 0 {
				t.Fatalf("HTTP %d before any call: %s", w.Code, w.Body)
			}
			agent, _ := g.logged(t)["agent"].(map[string]any)
			if agent["run_id"] != "run-1" || agent["budget_scope"] != "scope-1" {
				t.Errorf("the log has the agent %v, want run-1 in scope-1", agent)
			}
		})
	}
}
