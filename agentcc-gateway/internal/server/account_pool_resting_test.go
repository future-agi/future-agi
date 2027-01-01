package server

import (
	"maps"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const restingModel = "grok-4.5"

// restingGateway is a managed test gateway whose org-m has connected accounts
// on a mock provider that answers 429 with Retry-After while limited is set.
type restingGateway struct {
	*managedTestGateway
	limited atomic.Bool
	calls   atomic.Int32
	ids     []string // connected accounts, which no answer may name
}

func newRestingGateway(t *testing.T, orgCfg *tenant.OrgConfig, configure ...func(*config.Config)) *restingGateway {
	t.Helper()
	opts := managedGatewayOptions{}
	if len(configure) > 0 {
		opts.configure = configure[0]
	}
	g := &restingGateway{managedTestGateway: newManagedTestGatewayWith(t, orgCfg, opts)}
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		g.calls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		if g.limited.Load() && strings.Contains(r.Header.Get("Authorization"), "oa-token-of-") {
			w.Header().Set("Retry-After", "120")
			w.WriteHeader(http.StatusTooManyRequests)
			_, _ = w.Write([]byte(`{"error":{"message":"rate limited","type":"rate_limit_error","code":"rate_limit_exceeded"}}`))
			return
		}
		_, _ = w.Write([]byte(`{"id":"c","object":"chat.completion","created":1,"model":"grok-4.5",` +
			`"choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],` +
			`"usage":{"prompt_tokens":4,"completion_tokens":2,"total_tokens":6}}`))
	}))
	t.Cleanup(upstream.Close)
	// Every provider a test connects is the mock, so no call leaves the machine.
	mock := config.ProviderConfig{BaseURL: upstream.URL, APIFormat: "openai"}
	cache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"xai": mock, "openai": mock, "azure": mock, "openrouter": mock,
	}, false)
	t.Cleanup(cache.EvictAll)
	g.srv.handlers.orgProviderCache = cache
	g.srv.handlers.allowConfigBaseURLForOAuth = true
	return g
}

func (g *restingGateway) connect(t *testing.T, owner string, scope accountpool.Scope, edit func(*accountpool.CreateAccountRequest)) string {
	t.Helper()
	req := accountpool.CreateAccountRequest{
		Provider: "xai", Label: "label-of-" + owner, AuthType: accountpool.AuthTypeOAuth2, Scope: scope,
		OAuthAccessToken: "oa-token-of-" + owner, Models: []string{restingModel}, Priority: 1,
	}
	if edit != nil {
		edit(&req)
	}
	acct, err := g.srv.accountPoolMgr.CreateAccount(accountpool.Caller{WorkspaceID: "org-m", UserID: owner, IsAdmin: true}, req)
	if err != nil {
		t.Fatalf("CreateAccount: %v", err)
	}
	g.ids = append(g.ids, acct.ID)
	return acct.ID
}

func (g *restingGateway) rest(id string, d time.Duration) {
	g.srv.accountPoolMgr.Quota().SetCooldown(id, d, "rate_limited_429")
}

func (g *restingGateway) key(t *testing.T, user string, models, allowedProviders []string) string {
	t.Helper()
	_, key := g.srv.keyStore.Create("resting-"+user, user, models, allowedProviders, map[string]string{"org_id": "org-m", "user_id": user})
	return key
}

func (g *restingGateway) post(key, path, body string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
	req.Header.Set("Authorization", "Bearer "+key)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, req)
	return w
}

func restingChat(model string) string {
	return `{"model":"` + model + `","max_tokens":8,"messages":[{"role":"user","content":"hi"}]}`
}

// wantResting checks a 429 whose Retry-After is within [min,max] seconds.
func (g *restingGateway) wantResting(t *testing.T, w *httptest.ResponseRecorder, min, max int) {
	t.Helper()
	if w.Code != http.StatusTooManyRequests {
		t.Fatalf("status = %d, want 429; body=%s", w.Code, w.Body.String())
	}
	secs, err := strconv.Atoi(w.Header().Get("Retry-After"))
	if err != nil || secs < min || secs > max {
		t.Fatalf("Retry-After = %q, want %d..%d; body=%s", w.Header().Get("Retry-After"), min, max, w.Body.String())
	}
	for _, private := range append([]string{"label-of-", "oa-token-of-"}, g.ids...) {
		if strings.Contains(w.Body.String(), private) {
			t.Fatalf("answer names account details (%q): %s", private, w.Body.String())
		}
	}
}

func setPoolFallback(t *testing.T, g *restingGateway, on bool) {
	t.Helper()
	if _, err := g.srv.accountPoolMgr.UpdatePolicy(accountpool.Caller{WorkspaceID: "org-m", UserID: "admin", IsAdmin: true},
		accountpool.UpdatePolicyRequest{FallbackToBYOK: &on}); err != nil {
		t.Fatalf("UpdatePolicy: %v", err)
	}
}

// A provider's 429 rests the account; the requests after it are told to wait,
// not that the model does not exist, whether fallback is on or off.
func TestRestingAccountAnswers429AfterProviderRateLimit(t *testing.T) {
	for _, fallback := range []bool{true, false} {
		t.Run("fallback="+strconv.FormatBool(fallback), func(t *testing.T) {
			g := newRestingGateway(t, &tenant.OrgConfig{})
			g.connect(t, "admin", accountpool.ScopeWorkspacePool, nil)
			setPoolFallback(t, g, fallback)
			key := g.key(t, "alice", nil, nil)

			g.limited.Store(true)
			if w := g.post(key, "/v1/chat/completions", restingChat(restingModel)); w.Code != http.StatusTooManyRequests {
				t.Fatalf("first request = %d, want the provider's 429; body=%s", w.Code, w.Body.String())
			}
			calls := g.calls.Load()
			w := g.post(key, "/v1/chat/completions", restingChat(restingModel))
			g.wantResting(t, w, 110, 120)
			if !strings.Contains(w.Body.String(), "account_pool_exhausted") {
				t.Fatalf("code is not account_pool_exhausted: %s", w.Body.String())
			}
			if g.calls.Load() != calls {
				t.Fatal("a resting account was called")
			}
		})
	}
}

// Every route that selects a connected account gives the same answer, in its
// own dialect.
func TestRestingAccountAnswers429OnEveryRoute(t *testing.T) {
	g := newRestingGateway(t, &tenant.OrgConfig{})
	id := g.connect(t, "admin", accountpool.ScopeWorkspacePool, nil)
	key := g.key(t, "alice", nil, nil)
	g.rest(id, 90*time.Second)

	genai := `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`
	for name, call := range map[string][2]string{
		"chat":             {"/v1/chat/completions", restingChat(restingModel)},
		"chat stream":      {"/v1/chat/completions", strings.Replace(restingChat(restingModel), "{", `{"stream":true,`, 1)},
		"provider prefix":  {"/v1/chat/completions", restingChat("xai/" + restingModel)},
		"routing variant":  {"/v1/chat/completions", restingChat(restingModel + ":nitro")},
		"messages":         {"/v1/messages", restingChat(restingModel)},
		"count tokens":     {"/v1/messages/count_tokens", restingChat(restingModel)},
		"gemini":           {"/v1beta/models/" + restingModel + ":generateContent", genai},
		"gemini streaming": {"/v1beta/models/" + restingModel + ":streamGenerateContent", genai},
	} {
		t.Run(name, func(t *testing.T) {
			g.wantResting(t, g.post(key, call[0], call[1]), 80, 90)
		})
	}
}

// The wait is the time until the first account is free, of those the caller
// may use.
func TestRestingAccountRetryAfterIsTheFirstFreeAccount(t *testing.T) {
	g := newRestingGateway(t, &tenant.OrgConfig{})
	g.rest(g.connect(t, "admin", accountpool.ScopeWorkspacePool, nil), 200*time.Second)
	g.rest(g.connect(t, "alice", accountpool.ScopePersonal, nil), 100*time.Second)
	g.rest(g.connect(t, "bob", accountpool.ScopePersonal, nil), 20*time.Second)

	g.wantResting(t, g.post(g.key(t, "alice", nil, nil), "/v1/chat/completions", restingChat(restingModel)), 90, 100)
	g.wantResting(t, g.post(g.key(t, "carol", nil, nil), "/v1/chat/completions", restingChat(restingModel)), 190, 200)
}

// A caller learns nothing about accounts it may not use, and a model nobody
// serves stays a 404.
func TestRestingAccountIsNotShownToOtherCallers(t *testing.T) {
	g := newRestingGateway(t, &tenant.OrgConfig{})
	g.rest(g.connect(t, "alice", accountpool.ScopePersonal, nil), 100*time.Second)

	for name, tc := range map[string]struct {
		key, model string
		status     int
	}{
		"another person's account":     {g.key(t, "bob", nil, nil), restingModel, http.StatusNotFound},
		"provider the key may not use": {g.key(t, "alice", nil, []string{"openai"}), restingModel, http.StatusNotFound},
		"model the key may not use":    {g.key(t, "alice", []string{"gpt-only-this"}, nil), restingModel, http.StatusForbidden},
		"unknown model":                {g.key(t, "alice", nil, nil), "no-such-model", http.StatusNotFound},
	} {
		t.Run(name, func(t *testing.T) {
			w := g.post(tc.key, "/v1/chat/completions", restingChat(tc.model))
			if w.Code != tc.status || w.Header().Get("Retry-After") != "" {
				t.Fatalf("status = %d, Retry-After = %q, want %d without one; body=%s", w.Code, w.Header().Get("Retry-After"), tc.status, w.Body.String())
			}
		})
	}
}

// A model that Future AGI credits or the gateway's own provider would serve, but
// not for this organization, is refused with 403. While the caller's account
// for it rests, waiting is enough, so the caller is told to wait.
func TestRestingAccountIsNotAnsweredAsAPermission(t *testing.T) {
	g := newRestingGateway(t, &tenant.OrgConfig{})
	alice, bob := g.key(t, "alice", nil, nil), g.key(t, "bob", nil, nil)
	for name, tc := range map[string]struct{ provider, model, code string }{
		"credits are off":        {"openrouter", "anthropic/claude-sonnet-5.5", codeFutureAGICreditsOff},
		"only the gateway's own": {"openai", "gpt-4o", "permission_denied"},
	} {
		t.Run(name, func(t *testing.T) {
			g.rest(g.connect(t, "alice", accountpool.ScopePersonal, func(r *accountpool.CreateAccountRequest) {
				r.Provider, r.Models = tc.provider, []string{tc.model}
			}), 100*time.Second)
			g.wantResting(t, g.post(alice, "/v1/chat/completions", restingChat(tc.model)), 90, 100)
			if w := g.post(bob, "/v1/chat/completions", restingChat(tc.model)); w.Code != http.StatusForbidden || !strings.Contains(w.Body.String(), tc.code) {
				t.Fatalf("a caller without the account = %d, want 403 %s; body=%s", w.Code, tc.code, w.Body.String())
			}
		})
	}
}

// Waiting does not bring back an account that needs a new sign-in, so it is
// not answered as a rate limit.
func TestAccountThatWaitingDoesNotFreeStays404(t *testing.T) {
	g := newRestingGateway(t, &tenant.OrgConfig{})
	id := g.connect(t, "admin", accountpool.ScopeWorkspacePool, nil)
	key := g.key(t, "alice", nil, nil)
	g.rest(id, 100*time.Second)
	g.srv.accountPoolMgr.MarkReauthRequired(id, true)
	if w := g.post(key, "/v1/chat/completions", restingChat(restingModel)); w.Code != http.StatusNotFound {
		t.Fatalf("account that needs a sign-in = %d, want 404; body=%s", w.Code, w.Body.String())
	}
}

// An account at its own cap is answered as a used-up budget: the cap and its
// reset, and no Retry-After. An account that only rests comes back sooner, so
// its wait is the answer when there is one.
func TestCappedAccountNamesTheCap(t *testing.T) {
	g := newRestingGateway(t, &tenant.OrgConfig{})
	key := g.key(t, "alice", nil, nil)
	id := g.connect(t, "admin", accountpool.ScopeWorkspacePool, func(r *accountpool.CreateAccountRequest) { r.DailyTokenCap = 10 })
	g.srv.accountPoolMgr.Quota().RecordUsage(id, 10, 0)

	w := g.post(key, "/v1/chat/completions", restingChat(restingModel))
	reset := time.Now().UTC().AddDate(0, 0, 1).Format("2006-01-02 00:00 UTC")
	if w.Code != http.StatusTooManyRequests || w.Header().Get("Retry-After") != "" ||
		!strings.Contains(w.Body.String(), `"insufficient_quota"`) || !strings.Contains(w.Body.String(), "daily token cap, which resets at "+reset) {
		t.Fatalf("status = %d, Retry-After = %q, want a 429 that names the cap and %s; body=%s", w.Code, w.Header().Get("Retry-After"), reset, w.Body.String())
	}

	g.rest(g.connect(t, "alice", accountpool.ScopePersonal, nil), 100*time.Second)
	g.wantResting(t, g.post(key, "/v1/chat/completions", restingChat(restingModel)), 90, 100)
}

// Calls in flight can hold the rest of a cap that is not used up yet.
func TestAccountFullOfCallsInFlightSaysSo(t *testing.T) {
	g := newRestingGateway(t, &tenant.OrgConfig{})
	id := g.connect(t, "admin", accountpool.ScopeWorkspacePool, func(r *accountpool.CreateAccountRequest) { r.DailyTokenCap = 10 })
	q := g.srv.accountPoolMgr.Quota()
	held, ok := q.Reserve(&accountpool.Account{ID: id, DailyTokenCap: 10}, 10, 0)
	if !ok {
		t.Fatal("Reserve refused the first call")
	}
	key := g.key(t, "alice", nil, nil)
	w := g.post(key, "/v1/chat/completions", restingChat(restingModel))
	g.wantResting(t, w, 1, 1)
	if !strings.Contains(w.Body.String(), "no room right now") {
		t.Fatalf("message does not name the calls in flight: %s", w.Body.String())
	}
	q.Release(held)
	if w := g.post(key, "/v1/chat/completions", restingChat(restingModel)); w.Code != http.StatusOK {
		t.Fatalf("after the call ended = %d, want 200; body=%s", w.Code, w.Body.String())
	}
}

// When something else serves the model the request still goes there: Future
// AGI credits here, unless the pool's fallback is off.
func TestRestingAccountStillFallsBackToCredits(t *testing.T) {
	const model = "anthropic/claude-sonnet-5.5"
	g := newRestingGateway(t, managedOptIn())
	g.ledger.SetMicros("org-m", auth.USDToMicros(1))
	id := g.connect(t, "admin", accountpool.ScopeWorkspacePool, func(r *accountpool.CreateAccountRequest) {
		r.Provider, r.Models = "openrouter", []string{model}
	})
	g.rest(id, 100*time.Second)
	key := g.key(t, "alice", nil, nil)

	if w := g.post(key, "/v1/chat/completions", restingChat(model)); w.Code != http.StatusOK {
		t.Fatalf("fallback to credits = %d, want 200; body=%s", w.Code, w.Body.String())
	}
	if g.calls.Load() != 0 {
		t.Fatal("the resting account was called")
	}
	if len(g.managed.models) != 1 {
		t.Fatalf("managed provider calls = %v, want 1", g.managed.models)
	}
	setPoolFallback(t, g, false)
	g.wantResting(t, g.post(key, "/v1/chat/completions", restingChat(model)), 90, 100)
}

// restingOwnModel is served by the organization's own key.
const restingOwnModel = "own-model"

func restingOwnProvider() map[string]*tenant.ProviderConfig {
	return map[string]*tenant.ProviderConfig{"openai": {APIKey: "sk-org-own", Enabled: true, Models: []string{restingOwnModel}}}
}

// The request's fallback plan serves it while the account rests as it does
// after the account's own live 429, also for a model that credits, which are
// off, would serve, and under the same switches.
func TestRestingAccountUsesTheFallbackPlanAsALive429(t *testing.T) {
	chain := func(model string) map[string][]string { return map[string][]string{model: {restingOwnModel}} }
	for _, model := range []string{restingModel, "anthropic/claude-sonnet-5.5"} {
		for name, tc := range map[string]struct {
			org    *tenant.RoutingConfig
			node   func(*config.Config)
			models bool
			want   int
		}{
			"models[]":            {models: true, want: http.StatusOK},
			"org chain":           {org: &tenant.RoutingConfig{FallbackEnabled: true, ModelFallbacks: chain(model)}, want: http.StatusOK},
			"org chain, not 429s": {org: &tenant.RoutingConfig{FallbackEnabled: true, ModelFallbacks: chain(model), Failover: &tenant.FailoverConfig{Enabled: true, OnStatusCodes: []int{503}}}, want: http.StatusTooManyRequests},
			"config.yaml chain": {node: func(cfg *config.Config) {
				cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2, OnStatusCodes: []int{429}}
				cfg.Routing.DefaultStrategy = "round-robin" // a node failover needs a router
				cfg.Routing.ModelFallbacks = chain(model)
			}, want: http.StatusOK},
			"no plan": {want: http.StatusTooManyRequests},
		} {
			t.Run(model+"/"+name, func(t *testing.T) {
				if tc.node == nil {
					tc.node = func(*config.Config) {}
				}
				g := newRestingGateway(t, &tenant.OrgConfig{Providers: restingOwnProvider(), Routing: tc.org}, tc.node)
				g.connect(t, "admin", accountpool.ScopeWorkspacePool, func(r *accountpool.CreateAccountRequest) {
					if model != restingModel {
						r.Provider, r.Models = "openrouter", []string{model}
					}
				})
				key := g.key(t, "alice", nil, nil)
				body := restingChat(model)
				if tc.models {
					body = strings.Replace(body, "{", `{"models":["`+restingOwnModel+`"],`, 1)
				}
				g.limited.Store(true)
				for _, when := range []string{"live 429", "rest"} {
					if w := g.post(key, "/v1/chat/completions", body); w.Code != tc.want {
						t.Fatalf("%s = %d, want %d; body=%s", when, w.Code, tc.want, w.Body.String())
					}
				}
			})
		}
	}
}

// The request started on the organization's own account, so a configured chain
// does not move it to credits, during the rest as after a live 429.
func TestRestingAccountsChainDoesNotSpendCredits(t *testing.T) {
	org := managedOptIn()
	org.Routing = &tenant.RoutingConfig{FallbackEnabled: true, ModelFallbacks: map[string][]string{restingModel: {"anthropic/claude-sonnet-5.5"}}}
	g := newRestingGateway(t, org)
	g.ledger.SetMicros("org-m", auth.USDToMicros(1))
	g.connect(t, "admin", accountpool.ScopeWorkspacePool, nil)
	key := g.key(t, "alice", nil, nil)
	g.limited.Store(true)
	for _, when := range []string{"live 429", "rest"} {
		if w := g.post(key, "/v1/chat/completions", restingChat(restingModel)); w.Code != http.StatusTooManyRequests {
			t.Fatalf("%s = %d, want 429; body=%s", when, w.Code, w.Body.String())
		}
	}
	if len(g.managed.models) != 0 {
		t.Fatalf("the chain used credits: %v", g.managed.models)
	}
}

// With the pool's fallback off, no hold lets the request go on to credits, and
// the answer says what holds the account.
func TestPoolFallbackOffNeverUsesCredits(t *testing.T) {
	const model = "x-ai/" + restingModel // a name that both the account and credits serve
	g := newRestingGateway(t, managedOptIn())
	g.ledger.SetMicros("org-m", auth.USDToMicros(1))
	listed := maps.Clone(testCatalogModels)
	listed[model] = &catalog.Model{ID: model, Created: 1790000000, ContextLength: 1000000, MaxOutputTokens: 64000,
		InputModalities: []string{"text"}, OutputModalities: []string{"text"}, InputPerToken: 2e-6, OutputPerToken: 10e-6}
	g.srv.handlers.catalog.Put(&catalog.Snapshot{ProviderID: "openrouter", Source: "bundled", CatalogSource: catalog.SourceOpenRouter,
		FetchedAt: time.Now(), Models: listed})
	id := g.connect(t, "admin", accountpool.ScopeWorkspacePool, nil)
	g.srv.accountPoolMgr.MarkReauthRequired(id, true)
	anyProvider, creditsOnly := g.key(t, "alice", nil, nil), g.key(t, "bob", nil, []string{"openrouter"})

	if w := g.post(anyProvider, "/v1/chat/completions", restingChat(model)); w.Code != http.StatusOK || len(g.managed.models) != 1 {
		t.Fatalf("fallback on = %d with %d credit calls, want 200 with 1; body=%s", w.Code, len(g.managed.models), w.Body.String())
	}
	setPoolFallback(t, g, false)
	for name, tc := range map[string]struct {
		key, says string
		status    int
	}{
		"needs a new sign-in":          {anyProvider, "Re-authenticate", http.StatusBadGateway},
		"provider the key may not use": {creditsOnly, "API key does not have access to any provider for this model", http.StatusForbidden},
		"model the key may not use":    {g.key(t, "carol", []string{"gpt-only-this"}, nil), "model_not_permitted", http.StatusForbidden},
	} {
		t.Run(name, func(t *testing.T) {
			w := g.post(tc.key, "/v1/chat/completions", restingChat(model))
			if w.Code != tc.status || !strings.Contains(w.Body.String(), tc.says) || w.Header().Get("Retry-After") != "" {
				t.Fatalf("status = %d, Retry-After = %q, want %d saying %q; body=%s", w.Code, w.Header().Get("Retry-After"), tc.status, tc.says, w.Body.String())
			}
		})
	}
	if len(g.managed.models) != 1 {
		t.Fatalf("credits were used with the fallback off: %v", g.managed.models)
	}
}

// The key's model list is read for the model as the request names it.
func TestPoolFallbackOffReadsTheKeyForTheNamedModel(t *testing.T) {
	g := newRestingGateway(t, &tenant.OrgConfig{})
	g.rest(g.connect(t, "admin", accountpool.ScopeWorkspacePool, nil), 100*time.Second)
	setPoolFallback(t, g, false)
	body := restingChat(restingModel + ":nitro")
	g.wantResting(t, g.post(g.key(t, "alice", []string{restingModel + ":nitro"}, nil), "/v1/chat/completions", body), 90, 100)
	if w := g.post(g.key(t, "bob", []string{restingModel}, nil), "/v1/chat/completions", body); w.Code != http.StatusForbidden || !strings.Contains(w.Body.String(), "model_not_permitted") {
		t.Fatalf("status = %d, want 403 model_not_permitted; body=%s", w.Code, w.Body.String())
	}
}

// An allowed account that only rests is the answer, whatever holds the others.
func TestPoolFallbackOffPrefersTheAccountThatRests(t *testing.T) {
	const model = "gpt-4o"
	for name, reauth := range map[string]bool{"other provider not allowed": false, "other needs a new sign-in": true} {
		t.Run(name, func(t *testing.T) {
			g := newRestingGateway(t, &tenant.OrgConfig{})
			setPoolFallback(t, g, false)
			account := func(provider string) string {
				return g.connect(t, "admin", accountpool.ScopeWorkspacePool, func(r *accountpool.CreateAccountRequest) {
					r.Provider, r.Models = provider, []string{model}
				})
			}
			g.rest(account("openai"), 100*time.Second)
			other := account("azure")
			g.rest(other, 20*time.Second)
			var allowed []string
			if reauth {
				g.srv.accountPoolMgr.MarkReauthRequired(other, true)
			} else {
				allowed = []string{"openai"}
			}
			g.wantResting(t, g.post(g.key(t, "alice", nil, allowed), "/v1/chat/completions", restingChat(model)), 90, 100)
		})
	}
}

// An internal key acting for a person (e.g. Console with X-Gateway-Admin-Token
// + X-Account-Pool-User-Id) resolves through the gateway's global registry when
// FallbackToBYOK is on. When no registry provider serves the model, a resting
// connected account must still answer 429 account_pool_exhausted rather than
// 404 model_not_found across every route, while honoring fallback switches and
// key model restrictions.
func TestRestingAccountAnswers429ForInternalPersonCalls(t *testing.T) {
	const (
		internalKey   = "sk-resting-internal-console"
		restrictedKey = "sk-resting-internal-xai-only"
		sandboxKey    = "sk-resting-platform-sandbox"
		claudeModel   = "claude-opus-5-6"
	)

	addInternalKeys := func(extra func(*config.Config)) func(*config.Config) {
		return func(cfg *config.Config) {
			cfg.Auth.Keys = append(cfg.Auth.Keys,
				config.AuthKeyConfig{
					Name:     "internal-console",
					Key:      internalKey,
					Owner:    "console",
					KeyType:  "internal",
					Metadata: map[string]string{"org_id": "org-m"},
				},
				config.AuthKeyConfig{
					Name:      "internal-xai-only",
					Key:       restrictedKey,
					Owner:     "console",
					KeyType:   "internal",
					Providers: []string{"xai"},
					Metadata:  map[string]string{"org_id": "org-m"},
				},
				config.AuthKeyConfig{
					Name:     "platform-sandbox",
					Key:      sandboxKey,
					Owner:    "alice",
					KeyType:  auth.KeyTypePlatformSandbox,
					Models:   []string{"gpt-4o"},
					Metadata: map[string]string{"org_id": "org-m", "user_id": "alice"},
				},
			)
			if extra != nil {
				extra(cfg)
			}
		}
	}

	postForPerson := func(g *restingGateway, key, path, body string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+key)
		req.Header.Set("X-Gateway-Admin-Token", adminToken)
		req.Header.Set("X-Account-Pool-Workspace-Id", "org-m")
		req.Header.Set("X-Account-Pool-User-Id", "alice")
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		g.srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	t.Run("live 429 then rest returns 429 account_pool_exhausted with FallbackToBYOK on", func(t *testing.T) {
		g := newRestingGateway(t, &tenant.OrgConfig{}, addInternalKeys(nil))
		g.connect(t, "admin", accountpool.ScopeWorkspacePool, nil)

		g.limited.Store(true)
		if w := postForPerson(g, internalKey, "/v1/chat/completions", restingChat(restingModel)); w.Code != http.StatusTooManyRequests {
			t.Fatalf("first request = %d, want provider 429; body=%s", w.Code, w.Body.String())
		}
		calls := g.calls.Load()
		w := postForPerson(g, internalKey, "/v1/chat/completions", restingChat(restingModel))
		g.wantResting(t, w, 110, 120)
		if !strings.Contains(w.Body.String(), codeAccountPoolExhausted) {
			t.Fatalf("code is not %s: %s", codeAccountPoolExhausted, w.Body.String())
		}
		if g.calls.Load() != calls {
			t.Fatal("a resting account was called")
		}
	})

	t.Run("resting anthropic/claude-opus-5-6 answers 429 across every route and keeps unknown 404", func(t *testing.T) {
		g := newRestingGateway(t, &tenant.OrgConfig{}, addInternalKeys(nil))
		id := g.connect(t, "admin", accountpool.ScopeWorkspacePool, func(r *accountpool.CreateAccountRequest) {
			r.Provider = "anthropic"
			r.Models = []string{claudeModel}
		})
		g.rest(id, 90*time.Second)

		qualified := "anthropic/" + claudeModel
		for name, call := range map[string][2]string{
			"chat":         {"/v1/chat/completions", restingChat(qualified)},
			"chat stream":  {"/v1/chat/completions", strings.Replace(restingChat(qualified), "{", `{"stream":true,`, 1)},
			"variant":      {"/v1/chat/completions", restingChat(qualified + ":nitro")},
			"messages":     {"/v1/messages", restingChat(qualified)},
			"count tokens": {"/v1/messages/count_tokens", restingChat(qualified)},
			"responses":    {"/v1/responses", `{"model":"` + qualified + `","input":"hi"}`},
		} {
			t.Run(name, func(t *testing.T) {
				w := postForPerson(g, internalKey, call[0], call[1])
				g.wantResting(t, w, 80, 90)
			})
		}

		// A model no account or global provider serves still answers 404 without Retry-After.
		w := postForPerson(g, internalKey, "/v1/chat/completions", restingChat("anthropic/no-such-model"))
		if w.Code != http.StatusNotFound || w.Header().Get("Retry-After") != "" {
			t.Fatalf("unknown model = %d Retry-After=%q, want 404 without Retry-After; body=%s", w.Code, w.Header().Get("Retry-After"), w.Body.String())
		}
	})

	t.Run("org fallback chain respects failover on_status_codes and refused fallback yields 429", func(t *testing.T) {
		org := &tenant.OrgConfig{
			Routing: &tenant.RoutingConfig{
				FallbackEnabled: true,
				ModelFallbacks:  map[string][]string{restingModel: {"gpt-4o"}},
				Failover:        &tenant.FailoverConfig{Enabled: true, OnStatusCodes: []int{503}},
			},
		}
		g := newRestingGateway(t, org, addInternalKeys(nil))
		id := g.connect(t, "admin", accountpool.ScopeWorkspacePool, nil)
		g.rest(id, 90*time.Second)

		// Org chain configured only for 503 must NOT jump to gpt-4o while account is resting on 429.
		w := postForPerson(g, internalKey, "/v1/chat/completions", restingChat(restingModel))
		g.wantResting(t, w, 80, 90)

		// Explicit caller models[] falls back to global operator gpt-4o.
		withFallback := strings.Replace(restingChat(restingModel), "{", `{"models":["gpt-4o"],`, 1)
		if w := postForPerson(g, internalKey, "/v1/chat/completions", withFallback); w.Code != http.StatusOK {
			t.Fatalf("explicit models[] fallback = %d, want 200; body=%s", w.Code, w.Body.String())
		}

		// When the explicit fallback's provider is refused for the key, the resting account's 429 still answers.
		wRefused := postForPerson(g, restrictedKey, "/v1/chat/completions", withFallback)
		g.wantResting(t, wRefused, 80, 90)
	})

	t.Run("platform_sandbox key allowed_models restriction still returns 403 without leaking resting account", func(t *testing.T) {
		g := newRestingGateway(t, &tenant.OrgConfig{}, addInternalKeys(nil))
		id := g.connect(t, "admin", accountpool.ScopeWorkspacePool, nil)
		g.rest(id, 90*time.Second)

		w := g.post(sandboxKey, "/v1/chat/completions", restingChat(restingModel))
		if w.Code != http.StatusForbidden || w.Header().Get("Retry-After") != "" || !strings.Contains(w.Body.String(), "model_not_permitted") {
			t.Fatalf("restricted sandbox key = %d Retry-After=%q, want 403 model_not_permitted without Retry-After; body=%s",
				w.Code, w.Header().Get("Retry-After"), w.Body.String())
		}
	})
}
