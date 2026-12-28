package server

import (
	"encoding/json"
	"io"
	"maps"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const otherModel = "grok-4.6"

// modelLimits is a mock provider that refuses some models of some accounts.
type modelLimits struct {
	mu     sync.Mutex
	refuse map[string]int // "<token> <model>" to the status
	code   string
	calls  []string // "<token> <model>", in order
}

func (m *modelLimits) set(call string, status int) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.refuse = map[string]int{call: status}
}

func (m *modelLimits) taken() []string {
	m.mu.Lock()
	defer m.mu.Unlock()
	calls := m.calls
	m.calls = nil
	return calls
}

func (m *modelLimits) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	var body struct {
		Model  string `json:"model"`
		Stream bool   `json:"stream"`
	}
	raw, _ := io.ReadAll(r.Body)
	if json.Unmarshal(raw, &body) != nil || body.Model == "" {
		_, _ = io.WriteString(w, `{"object":"list","data":[]}`)
		return
	}
	call := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ") + " " + body.Model
	m.mu.Lock()
	m.calls = append(m.calls, call)
	status, code := m.refuse[call], m.code
	m.mu.Unlock()
	switch {
	case status != 0:
		w.Header().Set("Retry-After", "120")
		w.WriteHeader(status)
		_, _ = io.WriteString(w, `{"error":{"message":"refused","type":"rate_limit_error","code":"`+code+`"}}`)
	case body.Stream:
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, `data: {"id":"c","object":"chat.completion.chunk","model":"m","choices":[{"index":0,"delta":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`+"\n\ndata: [DONE]\n\n")
	default:
		_, _ = io.WriteString(w, `{"id":"c","object":"chat.completion","model":"m","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`)
	}
}

// modelRestGateway has one xai account with two models for each name, in that
// order of priority; the account a sends "oa-<a>".
func modelRestGateway(t *testing.T, accounts ...string) (*restingGateway, *modelLimits, []string) {
	t.Helper()
	g := newRestingGateway(t, &tenant.OrgConfig{}, func(cfg *config.Config) {
		cfg.Routing.AccessGroups = config.AccessGroupsConfig{"team": {
			Models: []string{restingModel, otherModel}, Aliases: map[string]string{"team-model": restingModel}}}
	})
	up := &modelLimits{code: "rate_limit_exceeded"}
	upstream := httptest.NewServer(up)
	t.Cleanup(upstream.Close)
	cache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{"xai": {BaseURL: upstream.URL, APIFormat: "openai"}}, false)
	t.Cleanup(cache.EvictAll)
	g.srv.handlers.orgProviderCache = cache
	strategy := accountpool.StrategyPriorityFallback
	if _, err := g.srv.accountPoolMgr.UpdatePolicy(accountpool.Caller{WorkspaceID: "org-m", UserID: "admin", IsAdmin: true},
		accountpool.UpdatePolicyRequest{Strategy: &strategy}); err != nil {
		t.Fatalf("UpdatePolicy: %v", err)
	}
	var ids []string
	for i, a := range accounts {
		ids = append(ids, g.connect(t, "admin", accountpool.ScopeWorkspacePool, func(r *accountpool.CreateAccountRequest) {
			r.OAuthAccessToken, r.Priority, r.Models = "oa-"+a, i+1, []string{restingModel, otherModel}
		}))
	}
	up.taken()
	return g, up, ids
}

func wantCalls(t *testing.T, up *modelLimits, want ...string) {
	t.Helper()
	if got := up.taken(); strings.Join(got, ", ") != strings.Join(want, ", ") {
		t.Fatalf("the provider got %q, want %q", got, want)
	}
}

// A rate limit on one model leaves the account's other models in use, on every
// route, and its rest is the same however the model is asked for.
func TestRateLimitOnOneModelLeavesTheOthersOfTheAccount(t *testing.T) {
	stream := func(body string) string { return strings.Replace(body, "{", `{"stream":true,`, 1) }
	for name, route := range map[string]struct {
		path string
		body func(string) string
	}{
		"chat":        {"/v1/chat/completions", restingChat},
		"chat stream": {"/v1/chat/completions", func(m string) string { return stream(restingChat(m)) }},
		"messages":    {"/v1/messages", restingChat},
	} {
		t.Run(name, func(t *testing.T) {
			g, up, _ := modelRestGateway(t, "one")
			key := g.key(t, "alice", nil, nil)
			post := func(model string) *httptest.ResponseRecorder { return g.post(key, route.path, route.body(model)) }

			up.set("oa-one "+restingModel, http.StatusTooManyRequests)
			g.wantResting(t, post(restingModel), 110, 120)
			wantCalls(t, up, "oa-one "+restingModel)

			if w := post(otherModel); w.Code != http.StatusOK {
				t.Fatalf("the other model = %d, want 200; body=%s", w.Code, w.Body.String())
			}
			wantCalls(t, up, "oa-one "+otherModel)

			for _, asked := range []string{restingModel, "xai/" + restingModel, restingModel + ":nitro"} {
				g.wantResting(t, post(asked), 100, 120)
			}
			wantCalls(t, up)
		})
	}
}

// A limit reached under a variant, a prefix or an alias rests the model itself.
func TestRateLimitRestsTheModelBehindTheAskedName(t *testing.T) {
	for _, asked := range []string{"xai/" + restingModel, restingModel + ":nitro", "team-model"} {
		t.Run(asked, func(t *testing.T) {
			g, up, ids := modelRestGateway(t, "one")
			key := g.key(t, "alice", nil, nil)
			if asked == "team-model" {
				_, key = g.srv.keyStore.Create("team", "alice", nil, nil, map[string]string{"org_id": "org-m", "user_id": "alice", "access_groups": "team"})
			}
			up.set("oa-one "+restingModel, http.StatusTooManyRequests)
			g.wantResting(t, g.post(key, "/v1/chat/completions", restingChat(asked)), 110, 120)
			up.taken()
			g.wantResting(t, g.post(key, "/v1/chat/completions", restingChat(restingModel)), 100, 120)
			wantCalls(t, up)
			if g.srv.accountPoolMgr.Quota().IsCooling(ids[0]) {
				t.Fatal("the whole account rests")
			}
		})
	}
}

// Used-up quota and a failing provider concern every model of the account.
func TestFailureOfTheWholeAccountRestsAllItsModels(t *testing.T) {
	for name, tc := range map[string]struct {
		status int
		code   string
	}{
		"used-up quota":  {http.StatusTooManyRequests, "insufficient_quota"},
		"provider error": {http.StatusInternalServerError, "server_error"},
		"overloaded":     {529, "overloaded"},
	} {
		t.Run(name, func(t *testing.T) {
			g, up, _ := modelRestGateway(t, "one")
			key := g.key(t, "alice", nil, nil)
			up.code = tc.code
			up.set("oa-one "+restingModel, tc.status)
			if w := g.post(key, "/v1/chat/completions", restingChat(restingModel)); w.Code < 400 {
				t.Fatalf("status = %d, want an error", w.Code)
			}
			up.taken()
			g.wantResting(t, g.post(key, "/v1/chat/completions", restingChat(otherModel)), 1, 120)
			wantCalls(t, up)
		})
	}
}

// With two accounts, both models go to the one without a rest. Without it, the
// first still serves the model that is not limited.
func TestAccountWithALimitedModelIsTriedLast(t *testing.T) {
	g, up, ids := modelRestGateway(t, "one", "two")
	key := g.key(t, "alice", nil, nil)
	ok := func(model string) {
		t.Helper()
		if w := g.post(key, "/v1/chat/completions", restingChat(model)); w.Code != http.StatusOK {
			t.Fatalf("%s = %d, want 200; body=%s", model, w.Code, w.Body.String())
		}
	}
	up.set("oa-one "+restingModel, http.StatusTooManyRequests)
	ok(restingModel)
	wantCalls(t, up, "oa-one "+restingModel, "oa-two "+restingModel)
	ok(otherModel)
	ok(restingModel)
	wantCalls(t, up, "oa-two "+otherModel, "oa-two "+restingModel)

	g.rest(ids[1], time.Minute)
	ok(otherModel)
	wantCalls(t, up, "oa-one "+otherModel)
	g.wantResting(t, g.post(key, "/v1/chat/completions", restingChat(restingModel)), 50, 60)
	wantCalls(t, up)
}

// When something else serves the models too, a provider limit that all of the
// account's models share costs one 429 for each model, and that 429 does not
// send the caller away for the account's rest. The next request is served.
func TestLimitedModelMovesOnAfterOne429(t *testing.T) {
	const first, second = "anthropic/claude-sonnet-5.5", "openai/gpt-6-sol"
	for name, fallbackOff := range map[string]bool{"credits": false, "credits, with the fallback off": true} {
		for _, stream := range []bool{false, true} {
			t.Run(name+"/stream="+strconv.FormatBool(stream), func(t *testing.T) {
				g := newRestingGateway(t, managedOptIn())
				g.ledger.SetMicros("org-m", auth.USDToMicros(1))
				g.connect(t, "admin", accountpool.ScopeWorkspacePool, func(r *accountpool.CreateAccountRequest) {
					r.Provider, r.Models = "openrouter", []string{first, second}
				})
				if fallbackOff {
					setPoolFallback(t, g, false)
				}
				key := g.key(t, "alice", nil, nil)
				g.limited.Store(true)
				post := func(model string) *httptest.ResponseRecorder {
					body := restingChat(model)
					if stream {
						body = strings.Replace(body, "{", `{"stream":true,`, 1)
					}
					return g.post(key, "/v1/chat/completions", body)
				}
				for _, model := range []string{first, second} {
					if fallbackOff {
						g.wantResting(t, post(model), 120, 120)
						g.wantResting(t, post(model), 110, 120)
						continue
					}
					g.wantResting(t, post(model), 1, 1)
					if w := post(model); w.Code != http.StatusOK {
						t.Fatalf("next request for %s = %d, want 200; body=%s", model, w.Code, w.Body.String())
					}
				}
			})
		}
	}
}

// The organization's own key takes the next request too, with no credits left:
// its model list leaves the model out, so the account comes before it.
func TestLimitedModelMovesOnToTheOwnKey(t *testing.T) {
	const model = "x-ai/" + restingModel // a name that the account and the catalog of the own key's provider have
	for _, stream := range []bool{false, true} {
		t.Run("stream="+strconv.FormatBool(stream), func(t *testing.T) {
			org := managedOptIn()
			org.Providers = map[string]*tenant.ProviderConfig{"openrouter": {APIKey: "sk-org-own", Enabled: true, Models: []string{"openai/gpt-4o"}}}
			g := newRestingGateway(t, org)
			g.ledger.SetMicros("org-m", 0)
			listed := maps.Clone(testCatalogModels)
			listed[model] = &catalog.Model{ID: model, Created: 1790000000, ContextLength: 1000000, MaxOutputTokens: 64000,
				InputModalities: []string{"text"}, OutputModalities: []string{"text"}, InputPerToken: 2e-6, OutputPerToken: 10e-6}
			g.srv.handlers.catalog.Put(&catalog.Snapshot{ProviderID: "openrouter", Source: "bundled", CatalogSource: catalog.SourceOpenRouter,
				FetchedAt: time.Now(), Models: listed})
			up := &modelLimits{code: "rate_limit_exceeded"}
			upstream := httptest.NewServer(up)
			t.Cleanup(upstream.Close)
			mock := config.ProviderConfig{BaseURL: upstream.URL, APIFormat: "openai"}
			cache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{"xai": mock, "openrouter": mock}, false)
			t.Cleanup(cache.EvictAll)
			g.srv.handlers.orgProviderCache = cache
			g.connect(t, "admin", accountpool.ScopeWorkspacePool, nil)
			key := g.key(t, "alice", nil, nil)
			body := restingChat(model)
			if stream {
				body = strings.Replace(body, "{", `{"stream":true,`, 1)
			}
			up.taken()
			up.set("oa-token-of-admin "+model, http.StatusTooManyRequests)
			first := g.post(key, "/v1/chat/completions", body)
			next := g.post(key, "/v1/chat/completions", body)
			wantCalls(t, up, "oa-token-of-admin "+model, "sk-org-own "+model)
			if next.Code != http.StatusOK || next.Header().Get("X-Agentcc-Billing-Mode") != "byok" {
				t.Fatalf("next request = %d, billing %q, want 200 on the own key; body=%s", next.Code, next.Header().Get("X-Agentcc-Billing-Mode"), next.Body.String())
			}
			g.wantResting(t, first, 1, 1)
		})
	}
}

// The organization's own key for the account's provider takes the account's
// calls, also for a model that only the account lists. Its 429 is not the
// account's: the account does not rest.
func TestOwnKeyOfTheAccountsProviderTakesItsCalls(t *testing.T) {
	const model = "openai/gpt-6.2-sol"
	for _, stream := range []bool{false, true} {
		t.Run("stream="+strconv.FormatBool(stream), func(t *testing.T) {
			org := managedOptIn()
			org.Providers = map[string]*tenant.ProviderConfig{"openrouter": {APIKey: "sk-org-own", Enabled: true, Models: []string{"openai/gpt-4o"}}}
			g := newRestingGateway(t, org)
			up := &modelLimits{code: "rate_limit_exceeded"}
			upstream := httptest.NewServer(up)
			t.Cleanup(upstream.Close)
			cache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{"openrouter": {BaseURL: upstream.URL, APIFormat: "openai"}}, false)
			t.Cleanup(cache.EvictAll)
			g.srv.handlers.orgProviderCache = cache
			id := g.connect(t, "admin", accountpool.ScopeWorkspacePool, func(r *accountpool.CreateAccountRequest) {
				r.Provider, r.Models = "openrouter", []string{model}
			})
			key := g.key(t, "alice", nil, nil)
			up.taken()
			up.set("sk-org-own "+model, http.StatusTooManyRequests)
			for _, name := range []string{"openrouter/" + model, model} {
				body := restingChat(name)
				if stream {
					body = strings.Replace(body, "{", `{"stream":true,`, 1)
				}
				g.wantResting(t, g.post(key, "/v1/chat/completions", body), 120, 120)
				wantCalls(t, up, "sk-org-own "+model)
			}
			snap := g.srv.accountPoolMgr.Quota().Snapshot(&accountpool.Account{ID: id})
			if g.srv.accountPoolMgr.Quota().IsCooling(id) || snap.ConsecutiveFailures != 0 {
				t.Fatalf("the account rests after %d failures: %+v", snap.ConsecutiveFailures, snap)
			}
			// No model of it rests either: without the own key, the account serves.
			org.Providers["openrouter"].Enabled = false
			if w := g.post(key, "/v1/chat/completions", restingChat(model)); w.Code != http.StatusOK {
				t.Fatalf("without the own key = %d, want 200; body=%s", w.Code, w.Body.String())
			}
			wantCalls(t, up, "oa-token-of-admin "+model)

			if stream {
				return
			}
			// Chat moves on to another account after the own key's 429. The
			// first one was not called, so it does not rest.
			org.Providers["openrouter"].Enabled = true
			g.connect(t, "admin", accountpool.ScopeWorkspacePool, func(r *accountpool.CreateAccountRequest) {
				r.Provider, r.Models, r.OAuthAccessToken, r.Priority = "openrouter", []string{model}, "oa-second", 9
			})
			if w := g.post(key, "/v1/chat/completions", restingChat(model)); w.Code != http.StatusOK {
				t.Fatalf("with a second account = %d, want 200; body=%s", w.Code, w.Body.String())
			}
			wantCalls(t, up, "sk-org-own "+model, "oa-second "+model)
			if g.srv.accountPoolMgr.Quota().IsResting(id, model) {
				t.Fatal("the first account rests for the own key's 429")
			}
		})
	}
}

// A stream does not move to the next account by itself, so its 429 says that
// the next call will be served there.
func TestLimitedStreamPointsToTheNextAccount(t *testing.T) {
	g, up, _ := modelRestGateway(t, "one", "two")
	key := g.key(t, "alice", nil, nil)
	body := strings.Replace(restingChat(restingModel), "{", `{"stream":true,`, 1)
	up.set("oa-one "+restingModel, http.StatusTooManyRequests)
	g.wantResting(t, g.post(key, "/v1/chat/completions", body), 1, 1)
	if w := g.post(key, "/v1/chat/completions", body); w.Code != http.StatusOK {
		t.Fatalf("next stream = %d, want 200; body=%s", w.Code, w.Body.String())
	}
	wantCalls(t, up, "oa-one "+restingModel, "oa-two "+restingModel)
}
