package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing/admission"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/expression"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	"github.com/futureagi/agentcc-gateway/internal/plugins/validation"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A guardrail policy that is enforced on a key and can refuse holds an answer back
// when the request that was sent is not the one it checked. What the gateway itself
// writes into the request after the check is no such change.

const forbiddenByPolicy = "write to alice@example.com"

// countedCheck counts how often a check runs.
type countedCheck struct {
	guardrails.Guardrail
	runs *atomic.Int32
}

func (c countedCheck) Check(ctx context.Context, in *guardrails.CheckInput) *guardrails.CheckResult {
	c.runs.Add(1)
	return c.Guardrail.Check(ctx, in)
}

// lateChange changes a request after the guardrails have checked it.
type lateChange struct {
	change func(*models.RequestContext)
}

func (lateChange) Name() string  { return "late-change" }
func (lateChange) Priority() int { return 75 }
func (p lateChange) ProcessRequest(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if p.change != nil {
		p.change(rc)
	}
	return pipeline.ResultContinue()
}
func (lateChange) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// keyPolicyGateway is a gateway with credits, own keys, cost caps and the model
// database's limits, whose one key is under a policy that blocks an email address.
type keyPolicyGateway struct {
	*managedTestGateway
	checks atomic.Int32
}

func newKeyPolicyGateway(t *testing.T, change func(*tenant.OrgConfig), late func(*models.RequestContext), configure ...func(*config.Config)) *keyPolicyGateway {
	t.Helper()
	cfg := ownKeyConfig(nil)
	cfg.CostTracking = &tenant.CostTrackingConfig{Enabled: true,
		CustomPricing: map[string]*tenant.CustomPricing{"org-model": {InputPerMTok: 2, OutputPerMTok: 10}}}
	cfg.Guardrails = &tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{{ID: "block", Name: "Block", Mode: "enforce", KeyIDs: []string{"cfg_1"},
		Checks: map[string]*tenant.GuardrailCheck{requestCheck: {Enabled: true, Action: "block", ConfidenceThreshold: 0.8}}}}}
	if change != nil {
		change(cfg)
	}
	store := tenant.NewStore()
	store.Set("org-m", cfg)
	g := &keyPolicyGateway{}
	engine := guardrails.NewEngine(config.GuardrailsConfig{Enabled: true, DefaultTimeout: 5 * time.Second}, nil)
	guard := guardrails.NewPlugin(engine, nil, func(name string, c map[string]interface{}) guardrails.Guardrail {
		if expression.IsExpressionConfig(c) {
			return countedCheck{expression.New(name, c), &g.checks}
		}
		return countedCheck{piiFromOrgConfig(name, c), &g.checks}
	}, nil, store)
	limits := validation.New(true, testModelDBPtr().Load)
	limits.SetTenantStore(store)
	caps := agentbudget.New(agentbudget.Deps{
		Settings: agentbudget.Settings{HoldTTL: time.Minute, ReserveDefaultOutputTokens: 4096, MarkupPercent: 5},
		Prices: func(providerID, model, endpointID string) (models.PriceCard, bool) {
			if strings.HasPrefix(model, "org-model") {
				return models.PriceCard{Prompt: 2e-6, Completion: 10e-6, Source: "test"}, true
			}
			return g.srv.handlers.Deps().Prices(providerID, model, endpointID)
		},
		OwnKeyHop: func(rc *models.RequestContext, kind models.AttemptKind, providerID, model string) (admission.Hop, bool) {
			return ownKeyHop(g.cost)(rc, kind, providerID, model)
		},
	})
	g.managedTestGateway = newManagedTestGatewayWith(t, cfg, managedGatewayOptions{authPlugin: true,
		configure: func(c *config.Config) {
			for _, f := range configure {
				f(c)
			}
		},
		extraPlugins: []pipeline.Plugin{guard, limits, lateChange{late}, caps}})
	g.srv.handlers.SetRunBudget(caps)
	g.grant(t, "org-m", plentyMicros)
	return g
}

func (g *keyPolicyGateway) calls() int { return g.managed.calls() + g.operator.calls() }

func databaseLimit(tokens int) func(*tenant.OrgConfig) {
	return func(c *tenant.OrgConfig) {
		c.ModelDatabase = &tenant.ModelDatabaseOrgConfig{Overrides: map[string]*tenant.ModelOverrideOrgConfig{
			"org-model": {MaxOutputTokens: &tokens}, limitModel: {MaxOutputTokens: &tokens}}}
	}
}

// ownRouterKey gives the organization a key of its own for the provider that also
// serves credits.
func ownRouterKey(c *tenant.OrgConfig) {
	c.Providers["openrouter"] = &tenant.ProviderConfig{APIKey: "org-router-key", APIFormat: "openai", Models: []string{"router-model"}, Enabled: true}
}

func maximumCostPerCall(usd float64) func(*tenant.OrgConfig) {
	return func(c *tenant.OrgConfig) { c.ManagedModels.MaxCallCostUSD = &usd }
}

func TestKeyPolicy_KeepsItsDecisionForWhatTheGatewayWrites(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		for _, tc := range []struct {
			name, model, extra string
			headers            map[string]string
			org                func(*tenant.OrgConfig)
			own, credits       []int // the output limit of each call that is sent
		}{
			{name: "own key", model: "org-model", own: []int{0}},
			{name: "own key, a limit in the model database", model: "org-model", org: databaseLimit(200), own: []int{200}},
			{name: "own key with its provider's name, a limit in the model database", model: "operator/org-model", org: databaseLimit(200), own: []int{200}},
			{name: "own key, a limit of its own below the database's", model: "org-model", extra: `,"max_tokens":9`, org: databaseLimit(200), own: []int{9}},
			{name: "own key, the organization's maximum cost", model: "org-model", org: maximumCostPerCall(0.9), own: []int{0}},
			{name: "own key, a maximum cost that sets a limit", model: "org-model", org: maximumCostPerCall(0.02), own: []int{1998}},
			{name: "own key, a maximum cost that lowers the caller's limit", model: "org-model", extra: `,"max_completion_tokens":60000`, org: maximumCostPerCall(0.1), own: []int{9998}},
			{name: "own key of a router", model: "router-model", org: ownRouterKey, credits: []int{0}},
			{name: "credits", model: limitModel, credits: []int{4096}},
			{name: "credits, a limit of its own", model: limitModel, extra: `,"max_tokens":9`, credits: []int{9}},
			{name: "credits, a user of its own", model: limitModel, extra: `,"user":"u1"`, credits: []int{4096}},
			{name: "credits, a limit in the model database", model: limitModel, org: databaseLimit(200), credits: []int{200}},
			{name: "credits, a maximum cost", model: limitModel, headers: map[string]string{"x-agentcc-max-cost-usd": "0.9"}, credits: []int{4096}},
			{name: "credits, the organization's maximum cost", model: limitModel, org: maximumCostPerCall(0.9), credits: []int{4096}},
		} {
			t.Run(tc.name, func(t *testing.T) {
				g := newKeyPolicyGateway(t, tc.org, nil)
				w := g.chat(t, limitBody(tc.model, tc.extra, stream), tc.headers)
				if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"content":"hi"`) {
					t.Fatalf("HTTP %d after %d calls, want the answer: %s", w.Code, g.calls(), w.Body)
				}
				wantLimits(t, g.operator, tc.own...)
				wantLimits(t, g.managed, tc.credits...)
				if n := g.checks.Load(); n != 1 {
					t.Errorf("the request was checked %d times, want once", n)
				}
				calls := g.calls()
				body := strings.Replace(limitBody(tc.model, tc.extra, stream), `"hi"`, `"`+forbiddenByPolicy+`"`, 1)
				if w := g.chat(t, body, tc.headers); w.Code != http.StatusForbidden || g.calls() != calls {
					t.Errorf("HTTP %d and %d calls for a text that the policy refuses, want 403 and none: %s", w.Code, g.calls()-calls, w.Body)
				}
			})
		}
	})
}

// A second model is checked again, and what the attempt before wrote for its own
// provider does not stand in the way.
func TestKeyPolicy_ChecksASecondModelAgain(t *testing.T) {
	for _, tc := range []struct{ name, first, second string }{
		{"credits to credits", limitModel, "openai/gpt-6-sol"},
		{"own key to another own key", "router-model", "org-model"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			bothShapes(t, func(t *testing.T, stream bool) {
				g := newKeyPolicyGateway(t, func(c *tenant.OrgConfig) {
					if tc.first == "router-model" {
						ownRouterKey(c)
					}
					c.Routing.ModelFallbacks = map[string][]string{tc.first: {tc.second}}
				}, nil)
				g.managed.failFor.Store(tc.first, http.StatusServiceUnavailable)
				w := g.chat(t, limitBody(tc.first, "", stream), nil)
				if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"content":"hi"`) || g.calls() != 2 {
					t.Fatalf("HTTP %d after %d calls, want the second model's answer: %s", w.Code, g.calls(), w.Body)
				}
				if last := g.managed.lastModel() + " " + g.operator.lastModel(); !strings.Contains(last, tc.second) {
					t.Errorf("the last calls were for %s, want %s", last, tc.second)
				}
				if n := g.checks.Load(); n != 2 {
					t.Errorf("the request was checked %d times, want once for each model", n)
				}
			})
		})
	}
}

// The second check reads the limit and the user that the caller sent, not what the
// gateway wrote for the first model. What the gateway wrote still goes out.
func TestKeyPolicy_ASecondCheckReadsWhatTheCallerSent(t *testing.T) {
	for _, tc := range []struct {
		name, first, second, extra, expression string
		org                                    func(*tenant.OrgConfig)
		code                                   int
	}{
		{"the gateway's limit", "org-model", "org-model-2", "", "request.max_tokens > 1000", maximumCostPerCall(0.02), http.StatusOK},
		{"the caller's limit", "org-model", "org-model-2", `,"max_tokens":2000`, `request.model == "org-model-2" && request.max_tokens > 1000`, maximumCostPerCall(0.9), http.StatusForbidden},
		{"the caller's user on credits", limitModel, "openai/gpt-6-sol", `,"user":"u1"`, `request.user != "u1"`, nil, http.StatusOK},
		{"another user on credits", limitModel, "openai/gpt-6-sol", `,"user":"u2"`, `request.model == "openai/gpt-6-sol" && request.user != "u1"`, nil, http.StatusForbidden},
	} {
		bothShapes(t, func(t *testing.T, stream bool) {
			t.Run(tc.name, func(t *testing.T) {
				g := newKeyPolicyGateway(t, func(c *tenant.OrgConfig) {
					c.Guardrails.KeyPolicies[0].Checks = map[string]*tenant.GuardrailCheck{"rule": {Enabled: true, Action: "block", ConfidenceThreshold: 0.5, Config: map[string]interface{}{"expression": tc.expression}}}
					c.Providers["operator"].Models = []string{"org-model", "org-model-2"}
					c.CostTracking.CustomPricing["org-model-2"] = c.CostTracking.CustomPricing["org-model"]
					c.Routing.ModelFallbacks = map[string][]string{tc.first: {tc.second}}
					if tc.org != nil {
						tc.org(c)
					}
				}, nil)
				g.managed.failFor.Store(tc.first, http.StatusServiceUnavailable)
				g.operator.failFor.Store(tc.first, http.StatusServiceUnavailable)
				w := g.chat(t, limitBody(tc.first, tc.extra, stream), nil)
				want := map[int]int{http.StatusOK: 2, http.StatusForbidden: 1}[tc.code]
				if w.Code != tc.code || g.calls() != want {
					t.Fatalf("HTTP %d after %d calls, want %d after %d: %s", w.Code, g.calls(), tc.code, want, w.Body)
				}
				if tc.code == http.StatusOK && tc.org != nil {
					wantLimits(t, g.operator, 1998, 1998)
				}
				if body := g.managed.lastBody(); tc.org == nil && strings.Contains(body, tc.extra[len(`,"user":`):]) {
					t.Errorf("the caller's user went out on credits: %s", body)
				}
			})
		})
	}
}

// A failover to a provider that is sent another model name is a change that the
// check reads. It is checked before that provider is called.
func TestKeyPolicy_ChecksTheModelOfAFailoverBeforeItIsCalled(t *testing.T) {
	for _, refused := range []bool{false, true} {
		bothShapes(t, func(t *testing.T, stream bool) {
			var first, second atomic.Int32
			upstream := func(calls *atomic.Int32, status int) *httptest.Server {
				s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if r.Method != http.MethodPost {
						fmt.Fprint(w, `{"data":[]}`)
						return
					}
					calls.Add(1)
					var req models.ChatCompletionRequest
					_ = json.NewDecoder(r.Body).Decode(&req)
					switch {
					case status != http.StatusOK:
						w.WriteHeader(status)
						fmt.Fprint(w, `{"error":{"message":"unavailable"}}`)
					case req.Stream:
						w.Header().Set("Content-Type", "text/event-stream")
						fmt.Fprint(w, "data: {\"id\":\"c\",\"model\":\"m\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"second answer\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n")
					default:
						fmt.Fprint(w, `{"id":"c","model":"m","choices":[{"index":0,"message":{"role":"assistant","content":"second answer"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`)
					}
				}))
				t.Cleanup(s.Close)
				return s
			}
			rule := "false"
			if refused {
				rule = `request.model == "spare-model"`
			}
			policy := &tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{runtimePolicy("custom-pre", "enforce", "block", true, map[string]interface{}{"expression": rule})}}
			initial, _ := runtimePolicyServer(t, upstream(&first, http.StatusServiceUnavailable).URL, policy, nil)
			initial.asyncWorker.Stop()
			cfg := initial.cfg
			cfg.Providers["spare"] = config.ProviderConfig{BaseURL: upstream(&second, http.StatusOK).URL, APIFormat: "openai", Models: []string{"spare-model"}}
			cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"gpt-5.5": {
				{Provider: "openai", ModelOverride: "gpt-5.5", Priority: 1}, {Provider: "spare", ModelOverride: "spare-model", Priority: 2}}}
			cfg.Routing.DefaultStrategy = "round-robin"
			cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2, OnStatusCodes: []int{http.StatusServiceUnavailable}}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatal(err)
			}
			srv := New(cfg, "", registry, initial.engine, initial.keyStore, nil, nil, nil, testModelDBPtr(), initial.TenantStore, nil)
			t.Cleanup(srv.asyncWorker.Stop)
			srv.ready.Store(true)
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(limitBody("gpt-5.5", "", stream)))
			req.Header.Set("Authorization", "Bearer sk-agentcc-runtime-a")
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)
			if refused {
				if w.Code != http.StatusForbidden || !strings.Contains(w.Body.String(), "content_blocked") || first.Load() != 1 || second.Load() != 0 {
					t.Errorf("HTTP %d after %d and %d calls, want the policy's refusal before the second: %s", w.Code, first.Load(), second.Load(), w.Body)
				}
				return
			}
			if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "second answer") || first.Load() != 1 || second.Load() != 1 {
				t.Errorf("HTTP %d after %d and %d calls, want the second provider's answer: %s", w.Code, first.Load(), second.Load(), w.Body)
			}
		})
	}
}

// The fields for a router's provider are the caller's own, not the gateway's: no
// policy reads them, and plugins can hold any text for the model. They are refused
// before the call, not after it.
func TestKeyPolicy_RefusesRoutingFieldsThatItCannotCheckBeforeTheCall(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		for _, tc := range []struct{ name, extra string }{
			{"provider", `,"provider":{"order":["a"]}`},
			{"plugins with a text", `,"plugins":[{"id":"web","search_prompt":"` + forbiddenByPolicy + `"}]`},
			{"transforms", `,"transforms":["middle-out"]`},
			{"route", `,"route":"fallback"`},
		} {
			t.Run(tc.name, func(t *testing.T) {
				g := newKeyPolicyGateway(t, ownRouterKey, nil)
				w := g.chat(t, limitBody("router-model", tc.extra, stream), nil)
				if w.Code != http.StatusForbidden || g.calls() != 0 || !strings.Contains(w.Body.String(), "cannot check the fields provider, plugins, transforms and route, so the request was not sent") {
					t.Errorf("HTTP %d after %d calls, want 403 and none, with the reason: %s", w.Code, g.calls(), w.Body)
				}
				if strings.Contains(w.Body.String(), "alice") {
					t.Errorf("the refusal repeats the caller's text: %s", w.Body)
				}
			})
		}
	})
}

// A change that is not the gateway's own does not pass as one, whatever the gateway
// writes after it: the request is checked again before the provider is called. When
// the change comes too late for that, the answer is held back, the refusal says so,
// and nobody pays for it.
func TestKeyPolicy_AnotherChangeAfterTheCheckIsNotLetThrough(t *testing.T) {
	say := func(text string) func(*models.RequestContext) {
		return func(rc *models.RequestContext) { rc.Request.Messages[0].Content, _ = json.Marshal(text) }
	}
	writes := map[string]func(*tenant.OrgConfig){"no limit": nil, "a limit in the model database": databaseLimit(200), "a maximum cost": maximumCostPerCall(0.9)}
	bothShapes(t, func(t *testing.T, stream bool) {
		for write, org := range writes {
			for _, model := range []string{"org-model", limitModel} {
				for _, tc := range []struct {
					name          string
					late, rewrite func(*models.RequestContext)
					code, calls   int
					text          string
				}{
					{name: "to a harmless text", late: say("good day"), code: http.StatusOK, calls: 1, text: `"content":"hi"`},
					{name: "to a text that the policy refuses", late: say(forbiddenByPolicy), code: http.StatusForbidden, text: "content_blocked"},
					{name: "to a field that the policy cannot read", late: func(rc *models.RequestContext) {
						rc.Request.Extra = map[string]json.RawMessage{"unknown": json.RawMessage(`"x"`)}
					}, code: http.StatusForbidden, text: "input_guardrail_unsupported"},
					{name: "to another request when the call is about to start", rewrite: func(rc *models.RequestContext) {
						other := *rc.Request
						rc.Request, other.Messages = &other, []models.Message{{Role: "user", Content: json.RawMessage(`"something else"`)}}
					}, code: http.StatusForbidden, calls: 1, text: "the request changed after the key's guardrail policy had checked it"},
					{name: "when the call is under way", rewrite: say("good day"), code: http.StatusForbidden, calls: 1,
						text: "input_guardrail_unsupported: the request changed after the key's guardrail policy had checked it, so its answer is held back"},
				} {
					t.Run(write+"/"+model+"/"+tc.name, func(t *testing.T) {
						g := newKeyPolicyGateway(t, org, tc.late)
						if tc.rewrite != nil {
							g.srv.handlers.hookObserver = func(hook, _ string, rc *models.RequestContext) {
								if hook == hookRewriteUpstream {
									tc.rewrite(rc)
								}
							}
						}
						var headers map[string]string
						if model == limitModel { // the own key's model has no known size to hold for
							headers = map[string]string{"x-agentcc-max-cost-usd": "0.9"}
						}
						w := g.chat(t, limitBody(model, "", stream), headers)
						if w.Code != tc.code || g.calls() != tc.calls || !strings.Contains(w.Body.String(), tc.text) {
							t.Errorf("HTTP %d after %d calls, want %d after %d with %q: %s", w.Code, g.calls(), tc.code, tc.calls, tc.text, w.Body)
						}
						a := g.account(t, "org-m")
						if charged := model == limitModel && tc.code == http.StatusOK; (a.SpentMicros > 0) != charged || a.HeldMicros != 0 {
							t.Errorf("spent %d and held %d after HTTP %d", a.SpentMicros, a.HeldMicros, w.Code)
						}
					})
				}
			}
		}
	})
}

// The other APIs, on an own key with a limit in the model database.
func TestKeyPolicy_KeepsItsDecisionOnTheOtherAPIs(t *testing.T) {
	for _, api := range []struct{ name, path, body, answer string }{
		{"messages", "/v1/messages", `{"model":"org-model","max_tokens":100,"messages":[{"role":"user","content":"hi"}]}`, `{"id":"c","object":"chat.completion","model":"m","choices":[{"index":0,"message":{"role":"assistant","content":"an answer"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`},
		{"gemini", "/v1beta/models/org-model:generateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`, `{"id":"c","object":"chat.completion","model":"m","choices":[{"index":0,"message":{"role":"assistant","content":"an answer"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`},
		{"responses", "/v1/responses", `{"model":"org-model","input":"hi"}`, `{"id":"resp_1","object":"response","status":"completed","model":"m","output":[{"type":"message","id":"msg_1","role":"assistant","status":"completed","content":[{"type":"output_text","text":"an answer","annotations":[]}]}],"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2}}`},
		{"completions", "/v1/completions", `{"model":"org-model","prompt":"hi"}`, `{"id":"c","object":"text_completion","model":"m","choices":[{"index":0,"text":"an answer","finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`},
	} {
		t.Run(api.name, func(t *testing.T) {
			var calls atomic.Int32
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method == http.MethodPost {
					calls.Add(1)
				}
				w.Header().Set("Content-Type", "application/json")
				fmt.Fprint(w, api.answer)
			}))
			defer upstream.Close()
			g := newKeyPolicyGateway(t, databaseLimit(200), nil, func(c *config.Config) {
				p := c.Providers["operator"]
				p.BaseURL = upstream.URL
				c.Providers["operator"] = p
			})
			w := g.post(t, api.path, api.body)
			if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "an answer") || calls.Load() != 1 {
				t.Errorf("HTTP %d after %d calls, want the answer: %s", w.Code, calls.Load(), w.Body)
			}
		})
	}
}
