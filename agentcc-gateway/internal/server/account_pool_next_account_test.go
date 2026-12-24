package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	rbacplugin "github.com/futureagi/agentcc-gateway/internal/plugins/rbac"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// openRouterAccountModel is one that an OpenRouter account may list.
const openRouterAccountModel = "anthropic/claude-sonnet-5.5"

// nextAccountGateway is a gateway whose org-m has the named connected accounts,
// tried in that order. The account a sends "oa-<a>" and is of the provider that
// its name starts with ("xai-2" is a second one of xai).
func nextAccountGateway(t *testing.T, orgCfg *tenant.OrgConfig, up *poolUpstream, accounts ...string) (*restingGateway, map[string]string) {
	t.Helper()
	g := newRestingGateway(t, orgCfg)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Retry-After", "77")
		up.ServeHTTP(w, r)
	}))
	t.Cleanup(upstream.Close)
	mock := map[string]config.ProviderConfig{}
	for _, a := range accounts {
		id := strings.TrimSuffix(a, "-2")
		pc := config.ProviderConfig{BaseURL: upstream.URL, APIFormat: "openai"}
		if id == "openrouter" {
			pc.Type = id
		}
		mock[id] = pc
	}
	cache := providers.NewOrgProviderCache(mock, false)
	t.Cleanup(cache.EvictAll)
	g.srv.handlers.orgProviderCache = cache
	strategy := accountpool.StrategyPriorityFallback
	if _, err := g.srv.accountPoolMgr.UpdatePolicy(accountpool.Caller{WorkspaceID: "org-m", UserID: "admin", IsAdmin: true},
		accountpool.UpdatePolicyRequest{Strategy: &strategy}); err != nil {
		t.Fatalf("UpdatePolicy: %v", err)
	}
	ids := map[string]string{}
	for i, a := range accounts {
		ids[a] = g.connect(t, "admin", accountpool.ScopeWorkspacePool, func(r *accountpool.CreateAccountRequest) {
			r.Provider, r.OAuthAccessToken, r.Priority = strings.TrimSuffix(a, "-2"), "oa-"+a, i+1
			switch r.Provider {
			case "openrouter":
				r.Models = []string{openRouterAccountModel}
			case "custom":
				r.Models = append(r.Models, openRouterAccountModel)
			}
			r.DailyTokenCap = 100000 // so that a call reserves tokens
		})
	}
	return g, ids
}

// After a live 429 the request moves on to the next connected account that the
// organization's rules, the key and its role allow. An account they do not
// allow is not called and stays as it was.
func TestNextConnectedAccountFollowsTheRules(t *testing.T) {
	// sk-own is the key of the own provider that carries the attestation.
	limited := map[string]int{"oa-xai": http.StatusTooManyRequests, "sk-own": http.StatusTooManyRequests}
	for name, tc := range map[string]struct {
		org      tenant.OrgConfig
		key      []string // the providers of the key
		role     []string // the permissions of its role
		order    []string
		answered string // the account that serves, none for the 429
	}{
		"all allowed":                  {order: []string{"xai", "custom"}, answered: "custom"},
		"organization's provider lock": {org: tenant.OrgConfig{Routing: denyProviders("custom")}, order: []string{"xai", "custom"}},
		"organization's data policy": {org: tenant.OrgConfig{Routing: &tenant.RoutingConfig{DataPolicy: &tenant.DataPolicyConfig{ZDR: true}},
			Providers: map[string]*tenant.ProviderConfig{"xai": {Enabled: true, APIKey: "sk-own", Models: []string{"grok-4.6"}, ZDRAttested: true}}}, order: []string{"xai", "custom"}},
		"key's providers":                   {key: []string{"xai"}, order: []string{"xai", "custom"}},
		"role's providers":                  {role: []string{"models:*", "providers:xai"}, order: []string{"xai", "custom"}},
		"the one after the refused account": {org: tenant.OrgConfig{Routing: denyProviders("custom")}, order: []string{"xai", "custom", "xai-2"}, answered: "xai-2"},
	} {
		for _, path := range []string{"/v1/chat/completions", "/v1/messages"} {
			t.Run(name+path, func(t *testing.T) {
				up := &poolUpstream{status: limited, calls: map[string]int{}}
				g, ids := nextAccountGateway(t, &tc.org, up, tc.order...)
				if tc.role != nil {
					g.srv.handlers.engine = pipeline.NewEngine(authplugin.New(g.srv.keyStore, true), rbacplugin.New(fallbackRoleStore(tc.role...), true))
				}
				w := g.post(g.key(t, "alice", nil, tc.key), path, restingChat(restingModel))

				want := http.StatusTooManyRequests
				if tc.answered != "" {
					want = http.StatusOK
				}
				if w.Code != want {
					t.Fatalf("status = %d, want %d; body=%s", w.Code, want, w.Body.String())
				}
				if tc.answered == "" && w.Header().Get("Retry-After") != "77" {
					t.Errorf("Retry-After = %q, want that of the first account", w.Header().Get("Retry-After"))
				}
				quota := g.srv.accountPoolMgr.Quota()
				for _, p := range tc.order {
					if p == "xai" && tc.org.Providers != nil {
						continue // the call went out on the own key of the same provider
					}
					called := p == "xai" || p == tc.answered
					if got := up.callsOf("oa-" + p); (got == 1) != called || got > 1 {
						t.Errorf("%s got %d calls", p, got)
					}
					if got := quota.IsResting(ids[p], restingModel); got != (p == "xai") {
						t.Errorf("%s: cooling = %v", p, got)
					}
					if called {
						continue
					}
					acct := &accountpool.Account{ID: ids[p], DailyTokenCap: 100000}
					if view := quota.Snapshot(acct); view.TotalFailovers != 0 || view.TotalRequests != 0 {
						t.Errorf("%s was not called, but its record changed: %+v", p, view)
					}
					if _, ok := quota.Reserve(acct, acct.DailyTokenCap, 0); !ok {
						t.Errorf("%s was not called, but holds a reservation", p)
					}
				}
			})
		}
	}
}

// The rules are applied to the account itself, whatever the gateway's own
// provider of the same name is: OpenRouter gets the caller's zdr with the call,
// any other provider needs the organization's attestation. The next account
// gets the verdict that it gets as the only one.
func TestNextConnectedAccountIsJudgedAsItself(t *testing.T) {
	openRouter := config.ProviderConfig{BaseURL: "http://127.0.0.1:1", APIKey: "sk-gateway", APIFormat: "openai", Type: "openrouter"}
	callerZDR := `{"model":"` + openRouterAccountModel + `","max_tokens":8,"provider":{"zdr":true},"messages":[{"role":"user","content":"hi"}]}`
	callerOnly := strings.Replace(callerZDR, `"zdr":true`, `"only":["anthropic"]`, 1)
	orgZDR := tenant.OrgConfig{Routing: &tenant.RoutingConfig{DataPolicy: &tenant.DataPolicyConfig{ZDR: true}},
		Providers: map[string]*tenant.ProviderConfig{"custom": {Enabled: true, APIKey: "sk-own", Models: []string{"grok-4.6"}, ZDRAttested: true}}}
	for name, tc := range map[string]struct {
		org         tenant.OrgConfig
		gateway     map[string]config.ProviderConfig
		body        string
		first, next string
		serves      bool
	}{
		"caller's zdr, OpenRouter account":                            {body: callerZDR, first: "openrouter", next: "openrouter-2", serves: true},
		"caller's zdr, OpenRouter account and gateway provider":       {gateway: map[string]config.ProviderConfig{"openrouter": openRouter}, body: callerZDR, first: "openrouter", next: "openrouter-2", serves: true},
		"caller's zdr, other account, OpenRouter as its namesake":     {gateway: map[string]config.ProviderConfig{"custom": openRouter}, body: callerZDR, first: "openrouter", next: "custom"},
		"caller's provider.only, OpenRouter account":                  {body: callerOnly, first: "openrouter", next: "openrouter-2", serves: true},
		"caller's provider.only, OpenRouter as the namesake":          {gateway: map[string]config.ProviderConfig{"custom": openRouter}, body: callerOnly, first: "openrouter", next: "custom"},
		"organization's zdr, OpenRouter account":                      {org: orgZDR, body: restingChat(openRouterAccountModel), first: "custom", next: "openrouter"},
		"organization's zdr, OpenRouter account and gateway provider": {org: orgZDR, gateway: map[string]config.ProviderConfig{"openrouter": openRouter}, body: restingChat(openRouterAccountModel), first: "custom", next: "openrouter"},
	} {
		t.Run(name, func(t *testing.T) {
			for _, accounts := range [][]string{{tc.next}, {tc.first, tc.next}} {
				up := &poolUpstream{status: map[string]int{"oa-" + tc.first: http.StatusTooManyRequests, "sk-own": http.StatusTooManyRequests}, calls: map[string]int{}}
				g, _ := nextAccountGateway(t, &tc.org, up, accounts...)
				registry, err := providers.NewRegistry(&config.Config{Providers: tc.gateway})
				if err != nil {
					t.Fatalf("registry: %v", err)
				}
				g.srv.handlers.registry = registry
				w := g.post(g.key(t, "alice", nil, nil), "/v1/chat/completions", tc.body)
				want := http.StatusOK
				switch {
				case tc.serves:
				case len(accounts) == 2:
					want = http.StatusTooManyRequests
				case tc.body == callerOnly:
					want = http.StatusNotFound
				default:
					want = http.StatusForbidden
				}
				if got := up.callsOf("oa-" + tc.next); w.Code != want || (got == 1) != tc.serves {
					t.Errorf("accounts %v: status = %d, want %d, %d calls to %s; body=%s", accounts, w.Code, want, got, tc.next, w.Body.String())
				}
			}
		})
	}
}

// An OpenRouter account has no type, only its base URL, and is OpenRouter by
// that, also beside an own key of the organization for the same provider.
func TestNextConnectedAccountIsJudgedByItsHost(t *testing.T) {
	const model = "openai/gpt-6.2-sol"
	only := func(rc *models.RequestContext) {
		rc.Routing.Provider = &models.ProviderPrefs{Only: []string{"openai"}}
	}
	// A tool call signed in OpenRouter's form, which only OpenRouter reads.
	toolHistory := func(rc *models.RequestContext) {
		rc.Request.Messages = []models.Message{{Role: "assistant", ToolCalls: []models.ToolCall{{ID: "call_1",
			ExtraContent: json.RawMessage(`{"google":{"thought_signature":"synthetic"}}`)}}}}
	}
	ownKey := &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"openrouter": {Enabled: true, APIKey: "sk-own", BaseURL: "https://203.0.113.9/v1", APIFormat: "openai"}}}
	for name, tc := range map[string]struct {
		org     *tenant.OrgConfig
		request func(*models.RequestContext)
		next    string
		taken   bool
	}{
		"provider.only":                        {request: only, next: "openrouter", taken: true},
		"provider.only, beside an own key":     {org: ownKey, request: only, next: "openrouter", taken: true},
		"tool history":                         {request: toolHistory, next: "openrouter", taken: true},
		"provider.only, an account of another": {request: only, next: "custom"},
		"tool history, an account of another":  {request: toolHistory, next: "custom"},
	} {
		t.Run(name, func(t *testing.T) {
			if tc.org == nil {
				tc.org = &tenant.OrgConfig{}
			}
			g := newRestingGateway(t, tc.org)
			h := g.srv.handlers
			registry, err := providers.NewRegistry(&config.Config{})
			if err != nil {
				t.Fatalf("registry: %v", err)
			}
			h.registry = registry
			h.thoughtSignatureModels = []string{model}
			// Real hosts, which are only looked at: the test makes no call.
			h.orgProviderCache = providers.NewOrgProviderCache(map[string]config.ProviderConfig{
				"openrouter": {BaseURL: accountpool.ResolveOAuthInferenceConfig(&accountpool.Account{Provider: "openrouter"}, accountpool.CredentialMaterial{}).BaseURL, APIFormat: "openai"},
				"custom":     {BaseURL: "https://203.0.113.8/v1", APIFormat: "openai"},
			}, false)
			t.Cleanup(h.orgProviderCache.EvictAll)
			ids := map[string]string{}
			for i, provider := range []string{"openrouter", tc.next} {
				ids[[]string{"first", "next"}[i]] = g.connect(t, "admin", accountpool.ScopeWorkspacePool, func(r *accountpool.CreateAccountRequest) {
					r.Provider, r.OAuthAccessToken, r.Models, r.Priority = provider, "oa-"+strconv.Itoa(i), []string{model}, i+1
				})
			}
			if pc := tc.org.Providers["openrouter"]; pc != nil {
				if _, err := h.orgProviderCache.GetOrCreateWithTenantConfig("org-m", "openrouter", pc.APIKey, pc); err != nil {
					t.Fatalf("own provider: %v", err)
				}
			}
			var ctx context.Context
			r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
			r.Header.Set("Authorization", "Bearer "+g.key(t, "alice", nil, nil))
			middleware.KeyAuth(g.srv.keyStore, true, nil)(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) { ctx = r.Context() })).ServeHTTP(httptest.NewRecorder(), r)

			rc := &models.RequestContext{Model: model, Provider: "openrouter", EndpointType: "chat", Request: &models.ChatCompletionRequest{Model: model},
				Metadata: map[string]string{"org_id": "org-m", "billing_mode": billingBYOK, "account_pool_id": ids["first"], "account_pool_workspace_id": "org-m"}}
			tc.request(rc)
			_, ok := h.failoverAccountPoolAttempt(ctx, rc, "org-m", tc.org, model, map[string]bool{}, &models.APIError{Status: http.StatusTooManyRequests, RetryAfterSec: 60})
			if ok != tc.taken || (rc.Metadata["account_pool_id"] == ids["next"]) != tc.taken {
				t.Errorf("taken = %t, want %t", ok, tc.taken)
			}
		})
	}
}

// The only account is of a provider that the rules refuse: their 403, without a
// call and without credits.
func TestOnlyConnectedAccountOfARefusedProviderIs403(t *testing.T) {
	cfg := &tenant.OrgConfig{ManagedModels: managedOptIn().ManagedModels, Routing: denyProviders("custom")}
	up := &poolUpstream{calls: map[string]int{}}
	g, _ := nextAccountGateway(t, cfg, up, "custom")
	before := g.account(t, "org-m")
	w := g.post(g.key(t, "alice", nil, nil), "/v1/chat/completions", restingChat(restingModel))
	if w.Code != http.StatusForbidden || !strings.Contains(w.Body.String(), codeModelNotPermitted) {
		t.Fatalf("status = %d, want the 403 of the rules; body=%s", w.Code, w.Body.String())
	}
	if up.callsOf("oa-custom") != 0 || len(g.managed.models) != 0 || g.account(t, "org-m") != before {
		t.Fatalf("%d account calls, credit calls %v, credits %+v", up.callsOf("oa-custom"), g.managed.models, g.account(t, "org-m"))
	}
}
