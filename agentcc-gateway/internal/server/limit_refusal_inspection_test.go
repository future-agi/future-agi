package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/expression"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	quotaplugin "github.com/futureagi/agentcc-gateway/internal/plugins/quota"
	ratelimitplugin "github.com/futureagi/agentcc-gateway/internal/plugins/ratelimit"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	limitRefusalOrg     = "org-runtime"
	hiddenRefusalText   = "Request failed before inspected content could be released"
	budgetRefusalOpener = "The gateway did not send this request because a spending budget that covers it is used up."
)

// limitRefusalCase is one limit that is already reached when the request
// arrives, and what a caller under an enforced guardrail reads of it.
type limitRefusalCase struct {
	name       string
	keyType    string
	org        func(*tenant.OrgConfig)
	limit      func(*testing.T, *auth.KeyStore, *tenant.Store) pipeline.Plugin
	spendFirst bool // one call of another key uses the limit up
	beforeAll  bool // the limit is read before the guardrails

	status        int
	code, errType string
	message       string // a part of the message
	refusal       bool   // error.refusal, error.cause and error.next are written
	retryAfter    bool
}

func limitRefusalCases() []limitRefusalCase {
	keyBudget := func(level config.BudgetLevelConfig) func(*testing.T, *auth.KeyStore, *tenant.Store) pipeline.Plugin {
		return func(_ *testing.T, _ *auth.KeyStore, tenants *tenant.Store) pipeline.Plugin {
			tracker := budgetpkg.NewTracker(config.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly",
				Keys: map[string]config.BudgetLevelConfig{"selected": level}})
			for _, model := range []string{"gpt-5.5", "claude-sonnet-5-5", "gemini-3.8-flash"} {
				tracker.RecordSpend("", "", "selected", model, nil, 50)
			}
			return budgetplugin.New(tracker, budgetplugin.NewPricingLookup(nil), true, tenants)
		}
	}
	return []limitRefusalCase{
		{
			name: "organization budget",
			org: func(c *tenant.OrgConfig) {
				c.Budgets = &tenant.BudgetsConfig{Enabled: true, OrgLimit: 5, OrgPeriod: "monthly", HardLimit: true, Action: "block"}
			},
			limit: func(_ *testing.T, _ *auth.KeyStore, tenants *tenant.Store) pipeline.Plugin {
				p := budgetplugin.New(nil, budgetplugin.NewPricingLookup(nil), false, tenants)
				p.SeedOrgSpend(limitRefusalOrg, budgetplugin.OrgSpendSummary{TotalSpend: 50})
				return p
			},
			status: 429, code: "org_budget_exceeded", errType: models.ErrTypeInsufficientQuota,
			message: budgetRefusalOpener + " Wait for the budget to reset at 20", refusal: true,
		},
		{
			name: "key budget", limit: keyBudget(config.BudgetLevelConfig{Limit: 5}),
			status: 429, code: "budget_exceeded", errType: models.ErrTypeInsufficientQuota,
			message: budgetRefusalOpener + " Wait for the budget to reset at 20", refusal: true,
		},
		{
			// Without a guardrail this message names the requested model.
			name: "key budget for one model", limit: keyBudget(config.BudgetLevelConfig{PerModel: map[string]float64{
				"gpt-5.5": 5, "claude-sonnet-5-5": 5, "gemini-3.8-flash": 5}}),
			status: 429, code: "budget_exceeded", errType: models.ErrTypeInsufficientQuota,
			message: budgetRefusalOpener, refusal: true,
		},
		{
			name:       "rate limit",
			org:        func(c *tenant.OrgConfig) { c.RateLimiting = &tenant.RateLimitConfig{Enabled: true, GlobalRPM: 1} },
			spendFirst: true,
			limit: func(_ *testing.T, keys *auth.KeyStore, tenants *tenant.Store) pipeline.Plugin {
				p := ratelimitplugin.New(config.RateLimitConfig{Enabled: true}, keys, nil)
				p.SetTenantStore(tenants)
				return p
			},
			status: 429, code: "rate_limit_exceeded", errType: models.ErrTypeRateLimit,
			message: "Rate limit exceeded: this organization's requests per minute, all keys together (global_rpm = 1).", retryAfter: true,
		},
		{
			name: "key credits", keyType: "managed",
			org: func(c *tenant.OrgConfig) {
				c.Providers = map[string]*tenant.ProviderConfig{
					"openai":    {Enabled: true, APIKey: "synthetic-org-key", Models: []string{"gpt-5.5"}},
					"anthropic": {Enabled: true, APIKey: "synthetic-org-key", APIFormat: "anthropic", Models: []string{"claude-sonnet-5-5"}},
					"gemini":    {Enabled: true, APIKey: "synthetic-org-key", APIFormat: "gemini", Models: []string{"gemini-3.8-flash"}},
				}
			},
			limit: func(_ *testing.T, keys *auth.KeyStore, _ *tenant.Store) pipeline.Plugin {
				return creditsplugin.New(true, keys)
			},
			status: 402, code: "payment_required", errType: "insufficient_credits",
			message: "Insufficient credits. Current balance: $0.0000. Top up to continue.",
		},
		{
			name: "paused organization", beforeAll: true,
			limit: func(t *testing.T, _ *auth.KeyStore, _ *tenant.Store) pipeline.Plugin {
				return quotaplugin.New(newQuotaRedis(t, quotaValues{"pause:" + limitRefusalOrg + ":gateway_requests": "1"}), true)
			},
			status: 429, code: "usage_paused", errType: models.ErrTypeRateLimit,
			message: "Gateway requests paused",
		},
	}
}

// limitRefusalServer is runtimePolicyServer with a limit in the pipeline.
func limitRefusalServer(t *testing.T, tc limitRefusalCase, policy *tenant.KeyGuardrailPolicy) (*Server, *dialectUpstream) {
	t.Helper()
	upstream := &dialectUpstream{reply: "provider answer"}
	up := httptest.NewServer(upstream)
	t.Cleanup(up.Close)
	keyType := tc.keyType
	if keyType == "" {
		keyType = "internal"
	}
	c := config.DefaultConfig()
	c.Auth.Enabled = true
	c.Auth.Keys = []config.AuthKeyConfig{
		{Name: "selected", Key: "sk-agentcc-runtime-a", Owner: "synthetic", KeyType: keyType, Metadata: map[string]string{"org_id": limitRefusalOrg}},
		{Name: "unselected", Key: "sk-agentcc-runtime-b", Owner: "synthetic", KeyType: "internal", Metadata: map[string]string{"org_id": limitRefusalOrg}},
	}
	c.Providers["openai"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "synthetic", APIFormat: "openai", Models: []string{"gpt-5.5"}}
	c.Providers["anthropic"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "synthetic", APIFormat: "anthropic", Models: []string{"claude-sonnet-5-5"}}
	c.Providers["gemini"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "synthetic", APIFormat: "gemini", Models: []string{"gemini-3.8-flash"}}
	c.Guardrails = config.GuardrailsConfig{Enabled: true, DefaultTimeout: time.Second}
	org := &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{policy}}}
	if tc.org != nil {
		tc.org(org)
	}
	tenants := tenant.NewStore()
	tenants.Set(limitRefusalOrg, org)
	engine := guardrails.NewEngine(c.Guardrails, nil)
	factory := func(name string, cfg map[string]interface{}) guardrails.Guardrail {
		if name == "runtime-post" {
			return runtimePostCheck{}
		}
		return expression.New(name, cfg)
	}
	registry, err := providers.NewRegistry(c)
	if err != nil {
		t.Fatal(err)
	}
	keys := auth.NewKeyStore(c.Auth)
	plugins := pipeline.NewEngine(authplugin.New(keys, true), guardrails.NewPlugin(engine, nil, factory, nil, tenants), tc.limit(t, keys, tenants))
	srv := New(c, "", registry, plugins, keys, engine, nil, nil, testModelDBPtr(), tenants, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv, upstream
}

// refusalBody is what the OpenAI, Anthropic and Google error bodies carry of a
// refusal, whichever of them body is.
type refusalBody struct {
	Code, Type, Message, Cause, Next string
	Refusal                          *models.Refusal
}

func readRefusal(t *testing.T, body string) refusalBody {
	t.Helper()
	var raw struct {
		Error struct {
			Code                               any
			Type, Status, Message, Cause, Next string
			Refusal                            *models.Refusal
			Details                            []struct{ Reason string }
		}
	}
	if err := json.Unmarshal([]byte(body), &raw); err != nil {
		t.Fatalf("not one JSON error: %v: %s", err, body)
	}
	e := raw.Error
	out := refusalBody{Type: e.Type, Message: e.Message, Cause: e.Cause, Next: e.Next, Refusal: e.Refusal}
	if code, ok := e.Code.(string); ok {
		out.Code = code
	} else if len(e.Details) > 0 {
		out.Code, out.Type = e.Details[0].Reason, e.Status
	}
	return out
}

// A limit the gateway enforces refuses the request before a provider is
// called, so there is no provider content to hold back: the caller reads which
// limit it is, with an enforced guardrail as without one.
func TestGatewayLimitIsNamedUnderAnEnforcedGuardrail(t *testing.T) {
	routes := append([]guardedRoute(nil), guardedRoutes...)
	routes = append(routes, guardedRoute{"genai translated", "/v1beta/models/gpt-5.5:%s", `{"contents":[{"role":"user","parts":[{"text":%[2]q}]}]}`})
	policies := map[string]func() *tenant.KeyGuardrailPolicy{
		"input": func() *tenant.KeyGuardrailPolicy {
			return runtimePolicy("custom-pre", "enforce", "block", true, map[string]interface{}{"expression": "false"})
		},
		"output": func() *tenant.KeyGuardrailPolicy {
			return runtimePolicy("runtime-post", "enforce", "block", true, nil)
		},
	}
	for _, tc := range limitRefusalCases() {
		for _, rt := range routes {
			for stage, policy := range policies {
				for _, stream := range []bool{false, true} {
					t.Run(fmt.Sprintf("%s/%s/%s/stream=%v", tc.name, rt.name, stage, stream), func(t *testing.T) {
						srv, upstream := limitRefusalServer(t, tc, policy())
						before := 0
						if tc.spendFirst {
							if w := runtimePolicySend(srv, rt, false, "b"); w.Code != http.StatusOK {
								t.Fatalf("the call that uses the limit up: %d %s", w.Code, w.Body.String())
							}
							before = upstream.served()
						}
						w := runtimePolicySend(srv, rt, stream, "a")
						body := w.Body.String()
						t.Logf("status=%d retry-after=%q body=%s", w.Code, w.Header().Get("Retry-After"), body)
						if n := upstream.served() - before; n != 0 {
							t.Errorf("the refused request reached the provider %d times", n)
						}
						if stream && stage == "output" && !tc.beforeAll {
							// A stream cannot be held to an output check, which is
							// refused before any limit is read.
							if got := readRefusal(t, body); w.Code != http.StatusForbidden || got.Code != "stream_guardrail_unsupported" {
								t.Errorf("status=%d body=%s, want the guardrail's 403 stream_guardrail_unsupported", w.Code, body)
							}
							return
						}
						got := readRefusal(t, body)
						if w.Code != tc.status || got.Code != tc.code || !strings.Contains(got.Message, tc.message) {
							t.Errorf("status=%d body=%s, want %d %s: %s", w.Code, body, tc.status, tc.code, tc.message)
						}
						if (w.Header().Get("Retry-After") != "") != tc.retryAfter {
							t.Errorf("Retry-After=%q, want one: %v", w.Header().Get("Retry-After"), tc.retryAfter)
						}
						if tc.retryAfter && w.Header().Get("x-ratelimit-limit-requests") != "1" {
							t.Errorf("headers=%v, want the rate limit's own counts", w.Header())
						}
						if strings.Contains(rt.path, "/chat/") || strings.Contains(rt.path, "/responses") {
							if got.Type != tc.errType {
								t.Errorf("type=%q, want %q", got.Type, tc.errType)
							}
							if tc.refusal && (got.Refusal == nil || got.Refusal.ResetsAt == "" || got.Cause == "" || got.Next == "") {
								t.Errorf("error.refusal, cause or next is missing: %s", body)
							}
						}
						// The request's text, and the model it names, stay hidden.
						for _, hidden := range []string{"synthetic clean prompt", "gpt-5.5", "claude-sonnet", "gemini-3.8"} {
							if strings.Contains(body, hidden) || strings.Contains(fmt.Sprint(w.Header()), hidden) {
								t.Errorf("the refusal carries %q of the request: %s %v", hidden, body, w.Header())
							}
						}
					})
				}
			}
		}
	}
}

// Only the gateway's own check marks a limit refusal. An error with the same
// code, whatever it says of itself, keeps the generic answer.
func TestInspectedLimitRefusalRequiresTheGatewaysMark(t *testing.T) {
	const secret = "uninspected-provider-text"
	param := secret
	limit := &models.Refusal{Kind: models.RefusalKindLimit, Code: "GATEWAY_BUDGET_EXHAUSTED"}
	for _, tc := range []struct {
		name string
		err  *models.APIError
	}{
		{"budget code", &models.APIError{Status: 429, Type: models.ErrTypeInsufficientQuota, Code: "org_budget_exceeded", Message: secret}},
		{"rate limit code", &models.APIError{Status: 429, Type: secret, Code: "rate_limit_exceeded", Message: secret, Param: &param, RetryAfter: secret}},
		// models.ErrLimit also makes an adapter's error from a provider's answer.
		{"shared constructor", models.ErrLimit(503, models.ErrTypeServer, "managed_billing_unavailable", secret, models.PaymentMeta{Reason: secret})},
		{"provider status", (&models.APIError{Status: 429, ProviderStatus: 429, Code: "rate_limit_exceeded", Message: secret}).MarkLimitRefusal()},
		{"upstream status", &models.APIError{Status: 429, UpstreamStatus: 429, Code: "org_budget_exceeded", Message: secret, Refusal: limit, Cause: secret, Next: secret}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			state := models.NewInspectionState(textInspection("test.limit"))
			state.BindPrincipal("org", "key")
			state.Require(models.InspectionInput)
			dst := httptest.NewRecorder()
			guard, w := newInspectionWriter(dst, state)
			models.WriteError(w, tc.err)
			guard.finish()
			got := readRefusal(t, dst.Body.String())
			if dst.Code != tc.err.Status || got.Code != "request_failed" || got.Message != hiddenRefusalText || got.Refusal != nil ||
				strings.Contains(dst.Body.String()+fmt.Sprint(dst.Header()), secret) {
				t.Errorf("status=%d headers=%v body=%s", dst.Code, dst.Header(), dst.Body.String())
			}
		})
	}
}

func TestProviderErrorThatLooksLikeAGatewayLimitStaysHidden(t *testing.T) {
	const secret = "uninspected-provider-text"
	routes := append([]guardedRoute(nil), guardedRoutes...)
	routes = append(routes, guardedRoute{"genai translated", "/v1beta/models/gpt-5.5:%s", `{"contents":[{"role":"user","parts":[{"text":%[2]q}]}]}`})
	for _, code := range []string{"org_budget_exceeded", "budget_exceeded", "rate_limit_exceeded", "payment_required"} {
		for _, rt := range routes {
			for _, stream := range []bool{false, true} {
				t.Run(fmt.Sprintf("%s/%s/stream=%v", code, rt.name, stream), func(t *testing.T) {
					calls := 0
					up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
						if r.Method != http.MethodPost {
							fmt.Fprint(w, `{"data":[],"models":[]}`)
							return
						}
						calls++
						w.Header().Set("Content-Type", "application/json")
						w.WriteHeader(http.StatusTooManyRequests)
						fmt.Fprintf(w, `{"type":"error","error":{"code":%q,"type":"insufficient_quota","status":"RESOURCE_EXHAUSTED","message":%q,"param":%[2]q,"cause":%[2]q,"next":%[2]q,`+
							`"refusal":{"kind":"limit","code":"GATEWAY_BUDGET_EXHAUSTED","retryable":true}}}`, code, secret)
					}))
					defer up.Close()
					policy := runtimePolicy("custom-pre", "enforce", "block", true, map[string]interface{}{"expression": "false"})
					srv, _ := runtimePolicyServer(t, up.URL, &tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{policy}}, nil)
					defer srv.asyncWorker.Stop()
					w := runtimePolicySend(srv, rt, stream, "a")
					got := readRefusal(t, w.Body.String())
					if calls == 0 || w.Code < 400 || got.Code == code || got.Refusal != nil || got.Cause != "" || got.Next != "" ||
						strings.Contains(w.Body.String()+fmt.Sprint(w.Header()), secret) {
						t.Errorf("calls=%d status=%d headers=%v body=%s", calls, w.Code, w.Header(), w.Body.String())
					}
				})
			}
		}
	}
}
