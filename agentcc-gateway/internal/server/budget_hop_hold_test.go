package server

import (
	"cmp"
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// hopBudget is a hard $1 budget of org and the price of a call by where it goes.
func hopBudget(org string, price func(a budgetplugin.Attempt) float64) *budgetplugin.Plugin {
	tenants := tenant.NewStore()
	tenants.Set(org, &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly", OrgLimit: 1, HardLimit: true}})
	p := budgetplugin.New(nil, budgetplugin.NewPricingLookup(nil), false, tenants)
	p.SetAdmissionEstimator(func(_ context.Context, rc *models.RequestContext, a budgetplugin.Attempt) budgetplugin.CallEstimate {
		if a.Model == "" {
			a.Model = rc.Model
		}
		return budgetplugin.CallEstimate{State: budgetplugin.Estimated, USD: price(a), Model: a.Model}
	})
	return p
}

// holdBeside admits a call that stays in flight and returns its end.
func holdBeside(t *testing.T, p *budgetplugin.Plugin, org string) (end func()) {
	t.Helper()
	end, refusal := admitBeside(p, org, "beside")
	if refusal != nil {
		t.Fatalf("the call beside was refused: %s", refusal.Message)
	}
	return end
}

// admitBeside asks org's budget for another call, of model.
func admitBeside(p *budgetplugin.Plugin, org, model string) (end func(), refusal *models.APIError) {
	rc := models.AcquireRequestContext()
	rc.Model, rc.Provider = model, "elsewhere"
	rc.Metadata["org_id"], rc.Metadata["key_org_id"] = org, org
	res := p.ProcessRequest(context.Background(), rc)
	return rc.RunFinalizers, res.Error
}

// hasRoom reports whether org's budget has room for a call of model now.
func hasRoom(p *budgetplugin.Plugin, org, model string) bool {
	end, refusal := admitBeside(p, org, model)
	end()
	return refusal == nil
}

func skippedForBudget(attempts []models.Attempt) (n int) {
	for _, a := range attempts {
		if a.Outcome == models.OutcomeSkipped && a.Reason == models.ReasonSkippedBudget && a.ErrorClass == models.ErrClassBudget {
			n++
		}
	}
	return n
}

// A fallback model is called only when the budget has room for what it costs.
// Without room the caller gets the first provider's error, and the request log
// says why the fallback was not tried. The fallback's provider was not called,
// so its circuit stays closed.
func TestModelFallbackWaitsForBudgetRoom(t *testing.T) {
	forEachFallbackSource(t, func(t *testing.T, stream, orgChains bool) {
		srv, gateway, up := newFallbackAdmissionServer(t, stream, orgChains, map[string][]string{"primary": {"fallback"}}, nil)
		budget := hopBudget("fallback-org", func(a budgetplugin.Attempt) float64 {
			return map[string]float64{"primary": 0.01, "fallback": 0.6, "beside": 0.5}[a.Model]
		})
		log := &attemptsCapture{}
		srv.handlers.engine = pipeline.NewEngine(authplugin.New(srv.keyStore, true), budget, log)

		end := holdBeside(t, budget, "fallback-org")
		status, body := probeRequest(t, gateway, "primary", fallbackAdmissionKey, stream)
		if !strings.Contains(body, `"provider_status":503`) || strings.Contains(body, "budget") {
			t.Errorf("status = %d, body = %s; want the first provider's error", status, body)
		}
		if got := up.served(); len(got) != 0 {
			t.Fatalf("the fallback served %v with $0.49 left for a call of $0.60", got)
		}
		attempts, _, _, _ := log.last()
		if skippedForBudget(attempts) != 1 {
			t.Errorf("attempts = %+v, want one skipped for the budget", attempts)
		}

		end()
		if status, body := probeRequest(t, gateway, "primary", fallbackAdmissionKey, stream); status != http.StatusOK {
			t.Errorf("status = %d, body = %s; want the fallback's answer once there is room", status, body)
		}
		attempts, _, _, _ = log.last()
		if skippedForBudget(attempts) != 0 {
			t.Errorf("attempts = %+v, want none skipped", attempts)
		}
	})
}

// The same for the providers a Responses call fails over to.
func TestResponsesFailoverWaitsForBudgetRoom(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			var calls atomic.Int32 // to either provider; the first two fail
			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "synthetic", Key: fallbackAdmissionKey, KeyType: "internal", Metadata: map[string]string{"org_id": "fallback-org"}}}
			cfg.Routing.Retry.Enabled = false
			cfg.Routing.DefaultStrategy = "round-robin"
			cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2, OnStatusCodes: []int{503}}
			for _, name := range []string{"p1", "p2"} {
				upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if r.Method != http.MethodPost {
						return
					}
					if calls.Add(1) <= 2 {
						w.WriteHeader(http.StatusServiceUnavailable)
						return
					}
					answer := `{"id":"resp_1","object":"response","model":"gpt-5","status":"completed","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"hi"}]}],"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2}}`
					if !stream {
						w.Header().Set("Content-Type", "application/json")
						io.WriteString(w, answer)
						return
					}
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprintf(w, "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"hi\"}\n\nevent: response.completed\ndata: {\"type\":\"response.completed\",\"response\":%s}\n\n", answer)
				}))
				t.Cleanup(upstream.Close)
				cfg.Providers[name] = config.ProviderConfig{BaseURL: upstream.URL, APIKey: "k", APIFormat: "openai", Models: []string{"gpt-5"}}
			}
			srv, gateway := newProbeServer(t, cfg, tenant.NewStore())
			budget := hopBudget("fallback-org", func(a budgetplugin.Attempt) float64 {
				switch {
				case a.Model == "beside":
					return 0.5
				case a.Kind == models.AttemptFailover:
					return 0.6
				}
				return 0.01
			})
			log := &attemptsCapture{}
			srv.handlers.engine = pipeline.NewEngine(authplugin.New(srv.keyStore, true), budget, log)
			post := func() (int, string) {
				req, _ := http.NewRequest(http.MethodPost, gateway.URL+"/v1/responses", strings.NewReader(fmt.Sprintf(`{"model":"gpt-5","input":"hi","stream":%t}`, stream)))
				req.Header.Set("Authorization", "Bearer "+fallbackAdmissionKey)
				req.Header.Set("Content-Type", "application/json")
				resp, err := http.DefaultClient.Do(req)
				if err != nil {
					t.Fatal(err)
				}
				defer resp.Body.Close()
				body, _ := io.ReadAll(resp.Body)
				return resp.StatusCode, string(body)
			}

			end := holdBeside(t, budget, "fallback-org")
			if status, body := post(); !strings.Contains(body, "503") || strings.Contains(body, "budget") {
				t.Errorf("status = %d, body = %s; want the first provider's error", status, body)
			}
			if n := calls.Load(); n != 1 {
				t.Fatalf("%d providers were called, want only the first", n)
			}
			if attempts, _, _, _ := log.last(); skippedForBudget(attempts) != 1 {
				t.Errorf("attempts = %+v, want one skipped for the budget", attempts)
			}
			end()
			if status, body := post(); status != http.StatusOK || calls.Load() != 3 {
				t.Errorf("status = %d, body = %s, %d calls in all; want the second provider's answer once there is room", status, body, calls.Load())
			}
		})
	}
}

// heldAttempts is the budget, and notes each provider an attempt is held for,
// with "+" when a call of "most" then has no room beside it.
type heldAttempts struct {
	*budgetplugin.Plugin
	seen []string
}

func (b *heldAttempts) HoldAttempt(ctx context.Context, rc *models.RequestContext, kind models.AttemptKind, provider, model string) *models.APIError {
	refusal := b.Plugin.HoldAttempt(ctx, rc, kind, provider, model)
	if !hasRoom(b.Plugin, orgPolicyOrg, "most") {
		provider += "+"
	}
	b.seen = append(b.seen, provider)
	return refusal
}

// A failover target that the org's rules refuse is not sent, so the budget
// holds nothing for it, however dear it is.
func TestTargetRefusedByTheOrgRulesHoldsNoBudget(t *testing.T) {
	targets := []orgPolicyTarget{{"allowed-a", http.StatusServiceUnavailable}, {"refused-b", http.StatusOK}, {"allowed-c", http.StatusOK}}
	for _, rule := range orgPolicyFailoverRules {
		for _, route := range failoverRoutes {
			for _, stream := range []bool{false, true} {
				t.Run(fmt.Sprintf("%s/%s/stream=%t", rule.name, route.name, stream), func(t *testing.T) {
					srv, _, _ := newOrgPolicyFailoverGateway(t, &rule.routing, targets, "")
					budget := &heldAttempts{Plugin: hopBudget(orgPolicyOrg, func(a budgetplugin.Attempt) float64 {
						switch {
						case a.Model == "most":
							return 0.9
						case a.Model == "all":
							return 1
						case orgRuleRefuses(a.Provider):
							return 0.6
						}
						return 0.01
					})}
					srv.handlers.engine = pipeline.NewEngine(authplugin.New(srv.keyStore, true), budget)

					w := orgPolicyPost(srv, orgPolicyKey, route.path, fmt.Sprintf(route.body, orgPolicyModel, stream))
					if w.Code != http.StatusOK || w.Header().Get("x-agentcc-provider") != "allowed-c" {
						t.Fatalf("answer %s by %q, want 200 by allowed-c", failoverAnswer(w), w.Header().Get("x-agentcc-provider"))
					}
					if want := []string{"allowed-a", "allowed-c"}; !slices.Equal(budget.seen, want) {
						t.Errorf("held for %q, want %q with room for $0.90 beside each", budget.seen, want)
					}
					if !hasRoom(budget.Plugin, orgPolicyOrg, "all") {
						t.Error("the call still holds budget after its end")
					}
				})
			}
		}
	}
}

// When the budget has no room for any target that may serve the call, nothing
// is sent and the caller is told to retry, also when the org's rules refuse
// another target.
func TestNoBudgetRoomForAnyTargetIsTheAnswer(t *testing.T) {
	const ok = http.StatusOK
	rule := orgPolicyFailoverRules[0] // the provider lock
	routes := append(slices.Clone(failoverRoutes), struct{ name, path, body string }{
		"messages", "/v1/messages", `{"model":%q,"stream":%t,"max_tokens":5,"messages":[{"role":"user","content":"hi"}]}`})
	for name, targets := range map[string][]orgPolicyTarget{
		"no_room_for_either":   {{"allowed-a", ok}, {"allowed-b", ok}},
		"no_room_then_refused": {{"allowed-a", ok}, {"refused-b", ok}},
		"refused_then_no_room": {{"refused-b", ok}, {"allowed-a", ok}},
	} {
		for _, route := range routes {
			for _, stream := range []bool{false, true} {
				t.Run(fmt.Sprintf("%s/%s/stream=%t", name, route.name, stream), func(t *testing.T) {
					srv, hosts, _ := newOrgPolicyFailoverGateway(t, &rule.routing, targets, "")
					budget := hopBudget(orgPolicyOrg, func(a budgetplugin.Attempt) float64 {
						switch {
						case a.Model == "beside":
							return 0.5
						case a.Provider == "allowed-a", a.Provider == "allowed-b":
							return 0.6
						}
						return 0.01
					})
					srv.handlers.engine = pipeline.NewEngine(authplugin.New(srv.keyStore, true), budget)
					post := func() *httptest.ResponseRecorder {
						return orgPolicyPost(srv, orgPolicyKey, route.path, fmt.Sprintf(route.body, orgPolicyModel, stream))
					}

					end := holdBeside(t, budget, orgPolicyOrg)
					// The Messages API's errors have no code.
					w := post()
					if w.Code != http.StatusTooManyRequests || w.Header().Get("Retry-After") != "1" || !strings.Contains(w.Body.String(), "the requests in flight hold what is left") {
						t.Errorf("answer %d %s, want the budget's 429", w.Code, w.Body)
					}
					if route.name != "messages" && !strings.HasPrefix(failoverAnswer(w), "429 budget_throttled ") {
						t.Errorf("answer %s, want code budget_throttled", failoverAnswer(w))
					}
					for id, host := range hosts {
						if n := len(host.calls()); n != 0 {
							t.Errorf("%s got %d calls, want none", id, n)
						}
					}
					end()
					if w := post(); w.Code != ok || w.Header().Get("x-agentcc-provider") != "allowed-a" {
						t.Errorf("answer %s by %q, want 200 by allowed-a once there is room", failoverAnswer(w), w.Header().Get("x-agentcc-provider"))
					}
				})
			}
		}
	}
}

// An async job that no target has room for fails with the budget's refusal.
func TestAsyncJobWithNoBudgetRoomFailsWithTheBudgetsRefusal(t *testing.T) {
	srv, hosts, _ := newOrgPolicyFailoverGateway(t, nil, []orgPolicyTarget{{"allowed-a", http.StatusOK}, {"allowed-b", http.StatusOK}}, "")
	budget := hopBudget(orgPolicyOrg, func(a budgetplugin.Attempt) float64 {
		switch {
		case a.Model == "beside":
			return 0.5
		case a.Provider == "allowed-a", a.Provider == "allowed-b":
			return 0.6
		}
		return 0.01
	})
	srv.handlers.engine = pipeline.NewEngine(authplugin.New(srv.keyStore, true), budget)
	defer holdBeside(t, budget, orgPolicyOrg)()

	w := objCall(t, srv, http.MethodPost, "/v1/chat/completions", orgPolicyKey, fmt.Sprintf(failoverRoutes[0].body, orgPolicyModel, false), map[string]string{"x-agentcc-async": "true"})
	if w.Code != http.StatusAccepted {
		t.Fatalf("answer %d %s, want 202", w.Code, w.Body)
	}
	job := waitAsyncJob(t, srv, orgPolicyKey, mediaDecode(t, w)["job_id"].(string))
	if apiErr, _ := job["error"].(map[string]any); job["status"] != "failed" || apiErr["Code"] != "budget_throttled" {
		t.Errorf("job %v, want failed with budget_throttled", job)
	}
	for id, host := range hosts {
		if n := len(host.calls()); n != 0 {
			t.Errorf("%s got %d calls, want none", id, n)
		}
	}
}

// An async job that sent nothing fails with the error that the same call gets
// when its caller waits for it.
func TestAsyncJobThatSentNothingFailsWithTheCallsError(t *testing.T) {
	const ok = http.StatusOK
	for _, tc := range []struct {
		name    string
		targets []orgPolicyTarget // none: one provider, no failover
		headers map[string]string
		want    string
		rules   *tenant.RoutingConfig
		key     string // orgPolicyKey if unset
	}{
		{"deadline", nil, map[string]string{"x-agentcc-deadline-ms": "5"}, "504 deadline_exceeded", nil, ""},
		{"no_target_may_run", []orgPolicyTarget{{"allowed-a", ok}, {"allowed-b", ok}}, map[string]string{}, "503 all_providers_unavailable", nil, ""},
		{"a_rule_refuses_every_target", []orgPolicyTarget{{"refused-a", ok}, {"refused-b", ok}}, map[string]string{}, "403 model_not_permitted", &orgPolicyFailoverRules[0].routing, ""},
		{"the_key_may_use_no_target", []orgPolicyTarget{{"allowed-a", ok}, {"allowed-b", ok}}, map[string]string{}, "503 all_providers_unavailable", nil, orgPolicyWithoutBKey},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv, hosts, _ := newOrgPolicyFailoverGateway(t, tc.rules, tc.targets, "")
			srv.handlers.SetBilling(noCredits{providers: []string{"allowed-a", "allowed-b"}})
			srv.handlers.engine = pipeline.NewEngine(authplugin.New(srv.keyStore, true), r7AgentSleepPlugin{20 * time.Millisecond})
			key := cmp.Or(tc.key, orgPolicyKey)
			body := fmt.Sprintf(failoverRoutes[0].body, orgPolicyModel, false)

			w := objCall(t, srv, http.MethodPost, "/v1/chat/completions", key, body, tc.headers)
			if got := failoverAnswer(w); !strings.HasPrefix(got, tc.want+" ") {
				t.Errorf("the call: %s, want %s", got, tc.want)
			}
			tc.headers["x-agentcc-async"] = "true"
			w = objCall(t, srv, http.MethodPost, "/v1/chat/completions", key, body, tc.headers)
			if w.Code != http.StatusAccepted {
				t.Fatalf("answer %d %s, want 202", w.Code, w.Body)
			}
			job := waitAsyncJob(t, srv, key, mediaDecode(t, w)["job_id"].(string))
			apiErr, _ := job["error"].(map[string]any)
			if got := fmt.Sprint(apiErr["Status"], " ", apiErr["Code"]); job["status"] != "failed" || got != tc.want {
				t.Errorf("job %v, want failed with %s", job, tc.want)
			}
			for id, host := range hosts {
				if n := len(host.calls()); n != 0 {
					t.Errorf("%s got %d calls, want none", id, n)
				}
			}
		})
	}
}

// refuseHolds refuses each attempt with its provider's answer.
type refuseHolds struct {
	attemptsCapture
	by map[string]*models.APIError
}

func (r *refuseHolds) HoldAttempt(_ context.Context, _ *models.RequestContext, _ models.AttemptKind, provider, _ string) *models.APIError {
	return r.by[provider]
}

// Strict mode refuses a target with no estimate with a 400, and one that is too
// dear alone with a 429 that asks for no retry. Beside one that only waits for
// room, a retry can be served: the answer is budget_throttled.
func TestNoBudgetRoomIsTheAnswerBesideATargetARetryDoesNotHelp(t *testing.T) {
	const ok = http.StatusOK
	for name, targets := range map[string][]orgPolicyTarget{
		"no_room_first": {{"allowed-a", ok}, {"allowed-b", ok}},
		"no_room_last":  {{"allowed-b", ok}, {"allowed-a", ok}},
	} {
		for _, other := range []*models.APIError{
			{Status: http.StatusBadRequest, Code: "budget_unenforceable"},
			{Status: http.StatusTooManyRequests, Code: "org_budget_exceeded"},
		} {
			for _, route := range failoverRoutes {
				for _, stream := range []bool{false, true} {
					t.Run(fmt.Sprintf("%s/%s/%s/stream=%t", name, other.Code, route.name, stream), func(t *testing.T) {
						srv, _, _ := newOrgPolicyFailoverGateway(t, nil, targets, "")
						srv.handlers.engine = pipeline.NewEngine(authplugin.New(srv.keyStore, true), &refuseHolds{by: map[string]*models.APIError{
							"allowed-a": {Status: http.StatusTooManyRequests, Code: "budget_throttled", RetryAfterSec: 1},
							"allowed-b": other,
						}})
						w := orgPolicyPost(srv, orgPolicyKey, route.path, fmt.Sprintf(route.body, orgPolicyModel, stream))
						if got := failoverAnswer(w); !strings.HasPrefix(got, "429 budget_throttled ") {
							t.Errorf("answer %s, want the budget's 429", got)
						}
					})
				}
			}
		}
	}
}

// noCredits has credits for a call to any provider but those it names.
type noCredits struct {
	BillingHooks
	providers []string
}

func (n noCredits) ReserveAdd(_ *models.RequestContext, provider, _ string) (bool, error) {
	return !slices.Contains(n.providers, provider), nil
}

// The same beside a target that the credits do not cover.
func TestNoBudgetRoomIsTheAnswerBesideATargetWithoutCredits(t *testing.T) {
	const ok = http.StatusOK
	for name, targets := range map[string][]orgPolicyTarget{
		"no_room_then_no_credits": {{"allowed-a", ok}, {"allowed-b", ok}},
		"no_credits_then_no_room": {{"allowed-b", ok}, {"allowed-a", ok}},
	} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%t", name, stream), func(t *testing.T) {
				srv, hosts, _ := newOrgPolicyFailoverGateway(t, nil, targets, "")
				srv.handlers.SetBilling(noCredits{providers: []string{"allowed-b"}})
				srv.handlers.engine = pipeline.NewEngine(authplugin.New(srv.keyStore, true), &refuseHolds{by: map[string]*models.APIError{
					"allowed-a": {Status: http.StatusTooManyRequests, Code: "budget_throttled", RetryAfterSec: 1},
				}})
				w := orgPolicyPost(srv, orgPolicyKey, failoverRoutes[0].path, fmt.Sprintf(failoverRoutes[0].body, orgPolicyModel, stream))
				if got := failoverAnswer(w); !strings.HasPrefix(got, "429 budget_throttled ") {
					t.Errorf("answer %s, want the budget's 429", got)
				}
				if n := len(hosts["allowed-a"].calls()) + len(hosts["allowed-b"].calls()); n != 0 {
					t.Errorf("the targets got %d calls, want none", n)
				}
			})
		}
	}
}

// The same for a background call and a target that cannot run one.
func TestNoBudgetRoomIsTheAnswerBesideATargetWithoutBackground(t *testing.T) {
	const ok = http.StatusOK
	for name, targets := range map[string][]orgPolicyTarget{
		"no_room_then_unsupported": {{"allowed-a", ok}, {"openrouter", ok}},
		"unsupported_then_no_room": {{"openrouter", ok}, {"allowed-a", ok}},
	} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%t", name, stream), func(t *testing.T) {
				srv, hosts, _ := newOrgPolicyFailoverGateway(t, nil, targets, "")
				budget := hopBudget(orgPolicyOrg, func(a budgetplugin.Attempt) float64 {
					switch {
					case a.Model == "beside":
						return 0.5
					case a.Provider == "allowed-a":
						return 0.6
					}
					return 0.01
				})
				srv.handlers.engine = pipeline.NewEngine(authplugin.New(srv.keyStore, true), budget)
				defer holdBeside(t, budget, orgPolicyOrg)()

				w := orgPolicyPost(srv, orgPolicyKey, "/v1/responses", fmt.Sprintf(`{"model":%q,"stream":%t,"input":"hi","background":true}`, orgPolicyModel, stream))
				if got := failoverAnswer(w); !strings.HasPrefix(got, "429 budget_throttled ") {
					t.Errorf("answer %s, want the budget's 429", got)
				}
				for id, host := range hosts {
					if n := len(host.calls()); n != 0 {
						t.Errorf("%s got %d calls, want none", id, n)
					}
				}
			})
		}
	}
}

// An endpoint that is not routed checks the org's rules before the budget: a
// call they refuse holds nothing, and one they allow is held until its end.
func TestEndpointRefusedByTheOrgRulesHoldsNoBudget(t *testing.T) {
	rule := orgPolicyRules()[0] // the provider lock
	for _, endpoint := range orgPolicyEndpoints() {
		switch endpoint.name {
		case "images", "embeddings", "completions", "responses", "responses_stream", "gemini_generate":
		default:
			continue
		}
		for _, refuse := range []bool{true, false} {
			t.Run(fmt.Sprintf("%s/refuse=%t", endpoint.name, refuse), func(t *testing.T) {
				setUp, status, sent := rule.allow, http.StatusOK, 1
				if refuse {
					setUp, status, sent = rule.refuse, http.StatusForbidden, 0
				}
				srv, calls := orgPolicyGateway(t, endpoint.format, setUp)
				held := 0
				budget := hopBudget(orgPolicyOrg, func(a budgetplugin.Attempt) float64 {
					if a.Model == "all" {
						return 1
					}
					held++
					return 0.01
				})
				srv.handlers.engine = pipeline.NewEngine(authplugin.New(srv.keyStore, true), budget)

				if w := endpoint.call(srv); w.Code != status || int(calls.Load()) != sent {
					t.Fatalf("answer %s after %d calls, want %d after %d", failoverAnswer(w), calls.Load(), status, sent)
				}
				if held != sent {
					t.Errorf("held %d times, want %d", held, sent)
				}
				if !hasRoom(budget, orgPolicyOrg, "all") {
					t.Error("the call still holds budget after its end")
				}
			})
		}
	}
}

// A run that sent nothing because the budget had no room answers with the
// budget's refusal; after a provider's error it answers with that.
func TestAttemptLimitErrorOfABudgetSkip(t *testing.T) {
	h := &Handlers{}
	rc := models.AcquireRequestContext()
	rc.BudgetHopRefusal = &models.APIError{Status: http.StatusTooManyRequests, Code: "budget_throttled", RetryAfterSec: 1}
	if err := h.attemptLimitError(httptest.NewRecorder(), rc, routing.SkipHop(nil, models.ReasonSkippedBudget)); err != error(rc.BudgetHopRefusal) {
		t.Errorf("nothing sent: %v, want the budget's refusal", err)
	}
	if err := h.attemptLimitError(httptest.NewRecorder(), rc, routing.SkipHop(nil, models.ReasonPolicy)); err != error(rc.BudgetHopRefusal) {
		t.Errorf("nothing sent, the other target may not serve the call: %v, want the budget's refusal", err)
	}
	if err := h.attemptLimitError(httptest.NewRecorder(), rc, routing.SkipHop(nil, models.ReasonSkippedInsufficientCredits)); err != error(rc.BudgetHopRefusal) {
		t.Errorf("nothing sent, the credits do not cover the other target: %v, want the budget's refusal", err)
	}
	down := errors.New("down")
	if err := h.attemptLimitError(httptest.NewRecorder(), rc, routing.SkipHop(down, models.ReasonSkippedBudget)); err != down {
		t.Errorf("after a provider's error: %v, want that error", err)
	}
	if err := h.attemptLimitError(httptest.NewRecorder(), rc, down); err != down {
		t.Errorf("a provider's error after the skip: %v, want that error", err)
	}
	status := func(rc *models.RequestContext, reason string) int {
		var apiErr *models.APIError
		if !errors.As(h.attemptLimitError(httptest.NewRecorder(), rc, routing.SkipHop(nil, reason)), &apiErr) {
			return 0
		}
		return apiErr.Status
	}
	if got := status(rc, models.ReasonDeadline); got != http.StatusGatewayTimeout {
		t.Errorf("a skip at the deadline: %d, want 504", got)
	}
	if got := status(models.AcquireRequestContext(), models.ReasonPolicy); got != http.StatusServiceUnavailable {
		t.Errorf("a policy skip and no budget refusal: %d, want 503", got)
	}
}

// Only a run that sent nothing for want of budget room is judged as a 429: one
// that a rule or the attempt limit ended moves on to no fallback model.
func TestOnlyNoBudgetRoomIsJudgedAsA429(t *testing.T) {
	fo := routing.NewFailover(config.FailoverConfig{Enabled: true, OnStatusCodes: []int{http.StatusTooManyRequests}}, nil, nil, nil)
	badRequest := &models.APIError{Status: http.StatusBadRequest}
	refusal := &models.APIError{Status: http.StatusTooManyRequests, Code: "budget_throttled"}
	for _, tc := range []struct {
		name    string
		refusal *models.APIError // the budget's, if it refused a target
		err     error
		want    bool
	}{
		{"no room", refusal, routing.SkipHop(nil, models.ReasonSkippedBudget), true},
		{"no room, and a rule refuses the other target", refusal, routing.SkipHop(nil, models.ReasonPolicy), true},
		{"a rule refuses every target", nil, routing.SkipHop(nil, models.ReasonPolicy), false},
		{"the attempt limit", refusal, routing.SkipHop(nil, models.ReasonAttemptBudget), false},
		{"the deadline", refusal, routing.SkipHop(nil, models.ReasonDeadline), false},
		{"no room after an error that allows no fallback", refusal, routing.SkipHop(badRequest, models.ReasonSkippedBudget), false},
		{"an error that allows no fallback after no room", refusal, badRequest, false},
	} {
		rc := models.AcquireRequestContext()
		rc.BudgetHopRefusal = tc.refusal
		if got := shouldTryModelFallback(fo, rc, nil, tc.err); got != tc.want {
			t.Errorf("%s: fallback %t, want %t", tc.name, got, tc.want)
		}
	}
}

// noRetry lets no retry on one provider be sent, as a refused hold does.
type noRetry struct {
	attemptsCapture
	provider string
}

func (n *noRetry) HoldAttempt(_ context.Context, _ *models.RequestContext, kind models.AttemptKind, provider, _ string) *models.APIError {
	if kind == models.AttemptRetry && provider == n.provider {
		return &models.APIError{Status: http.StatusTooManyRequests, Code: "budget_throttled"}
	}
	return nil
}

// A provider that failed keeps that failure on its circuit when its retry is
// not sent: the skipped retry says nothing about the provider, the try before
// it does.
func TestSkippedRetryLeavesTheProvidersFailure(t *testing.T) {
	for _, down := range []string{"probe", "fallback-down"} { // called first, called as the model fallback
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%t", down, stream), func(t *testing.T) {
				var calls atomic.Int32
				upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if r.Method == http.MethodPost {
						calls.Add(1)
					}
					w.WriteHeader(http.StatusBadGateway)
				}))
				t.Cleanup(upstream.Close)
				chains := map[string][]string{}
				if down != "probe" {
					chains["primary"] = []string{"second"}
				}
				srv, gateway, _ := newFallbackAdmissionServerWith(t, stream, false, chains, nil, func(cfg *config.Config) {
					if down == "probe" {
						cfg.Providers["probe"] = config.ProviderConfig{BaseURL: upstream.URL, APIFormat: "openai", Models: []string{"primary"}}
					} else {
						cfg.Providers[down] = config.ProviderConfig{BaseURL: upstream.URL, APIFormat: "openai", Models: []string{"second"}}
					}
					cfg.Routing.CircuitBreaker.FailureThreshold = 2
					cfg.Routing.CircuitBreaker.Cooldown = time.Minute
				})
				srv.handlers.tenantStore.Set("fallback-org", &tenant.OrgConfig{Routing: &tenant.RoutingConfig{Retry: &tenant.RetryConfig{
					Enabled: true, MaxRetries: 1, InitialDelay: "1ms", MaxDelay: "1ms", OnStatusCodes: []int{502, 503},
				}}})
				skip := &noRetry{provider: down}
				srv.handlers.engine = pipeline.NewEngine(authplugin.New(srv.keyStore, true), skip)

				// Two failures open the circuit: one from each request. The budget
				// is asked for the first retry; the open circuit may refuse the second.
				for i, want := range []routing.CircuitState{routing.StateClosed, routing.StateOpen} {
					if status, body := probeRequest(t, gateway, "primary", fallbackAdmissionKey, stream); status == http.StatusOK {
						t.Fatalf("body = %s, want an error", body)
					}
					attempts, _, _, _ := skip.last()
					if int(calls.Load()) != i+1 || (i == 0 && skippedForBudget(attempts) != 1) {
						t.Fatalf("%d calls after %d requests, attempts = %+v; want one call each and the retry skipped", calls.Load(), i+1, attempts)
					}
					if state := srv.handlers.healthMonitor.CircuitBreakerRegistry().Get(down).State(); state != want {
						t.Errorf("the circuit is %v after %d failures, want %v", state, i+1, want)
					}
				}
			})
		}
	}
}
