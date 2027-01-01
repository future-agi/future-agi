package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type responsesAccountUpstream struct {
	limitToken string
	mu         sync.Mutex
	calls      []string
}

func (u *responsesAccountUpstream) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	body, _ := io.ReadAll(r.Body)
	token := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
	u.mu.Lock()
	u.calls = append(u.calls, token)
	id := "resp_" + strconv.Itoa(len(u.calls))
	u.mu.Unlock()

	if token == u.limitToken {
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Retry-After", "120")
		w.WriteHeader(http.StatusTooManyRequests)
		_, _ = io.WriteString(w, `{"error":{"type":"rate_limit_error","code":"rate_limit_exceeded","message":"rate limited"}}`)
		return
	}

	if strings.Contains(string(body), `"stream":true`) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, "event: response.completed\n"+
			`data: {"type":"response.completed","response":{"id":"`+id+`","object":"response","status":"completed","model":"grok-4.5","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"ok"}]}],"usage":{"input_tokens":3,"output_tokens":2,"total_tokens":5}}}`+"\n\n")
		return
	}

	w.Header().Set("Content-Type", "application/json")
	_, _ = io.WriteString(w, `{"id":"`+id+`","object":"response","status":"completed","model":"grok-4.5","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"ok"}]}],"usage":{"input_tokens":3,"output_tokens":2,"total_tokens":5}}`)
}

func TestResponsesUsesConnectedAccount(t *testing.T) {
	const model = "grok-4.5"
	for _, tc := range []struct {
		name string
		body string
	}{
		{name: "non_stream", body: `{"model":"` + model + `","input":"hi"}`},
		{name: "stream", body: `{"model":"` + model + `","input":"hi","stream":true}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := newRestingGateway(t, &tenant.OrgConfig{})
			up := &responsesAccountUpstream{}
			upstream := httptest.NewServer(up)
			t.Cleanup(upstream.Close)

			cache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
				"xai": {BaseURL: upstream.URL, APIFormat: "openai"},
			}, false)
			t.Cleanup(cache.EvictAll)
			g.srv.handlers.orgProviderCache = cache

			id := g.connect(t, "admin", accountpool.ScopeWorkspacePool, func(r *accountpool.CreateAccountRequest) {
				r.Provider = "xai"
				r.OAuthAccessToken = "oa-responses-1"
				r.Models = []string{model}
				r.DailyTokenCap = 100000
			})

			key := g.key(t, "alice", nil, nil)
			rec := g.post(key, "/v1/responses", tc.body)
			if rec.Code != http.StatusOK {
				t.Fatalf("status = %d, want 200; body=%s", rec.Code, rec.Body.String())
			}
			if got := strings.Join(up.calls, " "); got != "oa-responses-1" {
				t.Fatalf("upstream calls = %q, want %q", got, "oa-responses-1")
			}

			// The account continues the response that it made.
			rec = g.post(key, "/v1/responses", strings.Replace(tc.body, "{", `{"previous_response_id":"resp_1",`, 1))
			if rec.Code != http.StatusOK {
				t.Fatalf("continued: status = %d, want 200; body=%s", rec.Code, rec.Body.String())
			}
			if got := strings.Join(up.calls, " "); got != "oa-responses-1 oa-responses-1" {
				t.Fatalf("upstream calls = %q, want two of the account", got)
			}
			if got := g.srv.accountPoolMgr.Quota().OpenReservations(id); got != 0 {
				t.Fatalf("%d reservations of the account are open", got)
			}
		})
	}
}

func TestResponsesRateLimitRestsModelAndPointsToNextAccount(t *testing.T) {
	const model = "grok-4.5"
	for _, tc := range []struct {
		name string
		body string
	}{
		{name: "non_stream", body: `{"model":"` + model + `","input":"hi"}`},
		{name: "stream", body: `{"model":"` + model + `","input":"hi","stream":true}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := newRestingGateway(t, &tenant.OrgConfig{})
			up := &responsesAccountUpstream{limitToken: "oa-one"}
			upstream := httptest.NewServer(up)
			t.Cleanup(upstream.Close)

			cache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
				"xai": {BaseURL: upstream.URL, APIFormat: "openai"},
			}, false)
			t.Cleanup(cache.EvictAll)
			g.srv.handlers.orgProviderCache = cache

			strategy := accountpool.StrategyPriorityFallback
			if _, err := g.srv.accountPoolMgr.UpdatePolicy(
				accountpool.Caller{WorkspaceID: "org-m", UserID: "admin", IsAdmin: true},
				accountpool.UpdatePolicyRequest{Strategy: &strategy},
			); err != nil {
				t.Fatal(err)
			}

			var ids []string
			for i, token := range []string{"oa-one", "oa-two"} {
				ids = append(ids, g.connect(t, "admin", accountpool.ScopeWorkspacePool, func(r *accountpool.CreateAccountRequest) {
					r.Provider = "xai"
					r.OAuthAccessToken = token
					r.Priority = i + 1
					r.Models = []string{model}
				}))
			}

			key := g.key(t, "alice", nil, nil)
			g.wantResting(t, g.post(key, "/v1/responses", tc.body), 1, 1)
			if !g.srv.accountPoolMgr.Quota().IsResting(ids[0], model) {
				t.Fatal("first account model was not rested after 429 on /v1/responses")
			}

			rec := g.post(key, "/v1/responses", tc.body)
			if rec.Code != http.StatusOK {
				t.Fatalf("second request status = %d, want 200; body=%s", rec.Code, rec.Body.String())
			}
			if got := strings.Join(up.calls, " "); got != "oa-one oa-two" {
				t.Fatalf("upstream calls = %q, want %q", got, "oa-one oa-two")
			}
		})
	}
}

// newResponsesGateway is a gateway in front of one upstream that has the Responses
// API, for each provider of the tests.
func newResponsesGateway(t *testing.T, org *tenant.OrgConfig, configure ...func(*config.Config)) (*restingGateway, *responsesAccountUpstream) {
	t.Helper()
	g := newRestingGateway(t, org, configure...)
	up := &responsesAccountUpstream{}
	upstream := httptest.NewServer(up)
	t.Cleanup(upstream.Close)
	mock := config.ProviderConfig{BaseURL: upstream.URL, APIFormat: "openai"}
	cache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{"xai": mock, "openai": mock, "openrouter": mock}, false)
	t.Cleanup(cache.EvictAll)
	g.srv.handlers.orgProviderCache = cache
	return g, up
}

// turn sends one turn, continuing previous when it is not empty. It returns the
// status, the credential that served it, the ID of the response and the body.
func (u *responsesAccountUpstream) turn(g *restingGateway, key, model, previous string, stream bool) (status int, by, id, body string) {
	request := `{"model":"` + model + `","input":"hi","stream":` + strconv.FormatBool(stream)
	if previous != "" {
		request += `,"previous_response_id":"` + previous + `"`
	}
	before := len(u.calls)
	rec := g.post(key, "/v1/responses", request+`}`)
	if len(u.calls) > before {
		by, id = strings.Join(u.calls[before:], " "), "resp_"+strconv.Itoa(len(u.calls))
	}
	return rec.Code, by, id, rec.Body.String()
}

// A model that the organization's model_map sends to its own provider is served
// there, on every turn, whatever connected account has the model as well.
func TestResponsesMappedOwnProviderGoesBeforeAnAccount(t *testing.T) {
	connect := func(provider, model string) func(*testing.T, *restingGateway) string {
		return func(t *testing.T, g *restingGateway) string {
			return g.connect(t, "admin", accountpool.ScopeWorkspacePool, func(r *accountpool.CreateAccountRequest) {
				r.Provider, r.Models = provider, []string{model}
			})
		}
	}
	nothing := func(*testing.T, *restingGateway) string { return "" }
	for _, tc := range []struct {
		name, model   string
		before, after func(*testing.T, *restingGateway) string // the first turn
		rests         bool                                     // the account, at the first turn
	}{
		{name: "an account from the start", model: restingModel, before: connect("xai", restingModel), after: nothing},
		{name: "an account that comes after the first turn", model: restingModel, before: nothing, after: connect("xai", restingModel)},
		{name: "an account that rests at the first turn", model: restingModel, before: connect("xai", restingModel), after: nothing, rests: true},
		{name: "a ChatGPT account", model: "gpt-5.3-codex", before: connect("openai", "gpt-5.3-codex"), after: nothing},
	} {
		for _, fallback := range []bool{true, false} {
			for _, stream := range []bool{false, true} {
				t.Run(tc.name+"/fallback="+strconv.FormatBool(fallback)+"/stream="+strconv.FormatBool(stream), func(t *testing.T) {
					g, up := newResponsesGateway(t, &tenant.OrgConfig{ModelMap: map[string]string{tc.model: "openrouter"},
						Providers: map[string]*tenant.ProviderConfig{"openrouter": {Enabled: true, APIKey: "own-key", Models: []string{"x", "y"}}}})
					setPoolFallback(t, g, fallback)
					key := g.key(t, "alice", nil, nil)
					account := tc.before(t, g)
					if tc.rests {
						g.rest(account, time.Hour)
					}
					status, by, first, body := up.turn(g, key, tc.model, "", stream)
					if status != http.StatusOK || by != "own-key" {
						t.Fatalf("first turn: %d by %q, want the organization's key: %s", status, by, body)
					}
					tc.after(t, g)
					if tc.rests {
						g.srv.accountPoolMgr.Quota().ObserveResponse(account, tc.model, http.StatusOK, nil)
						if g.srv.accountPoolMgr.Quota().IsResting(account, tc.model) {
							t.Fatal("the account still rests")
						}
					}
					for turn := 2; turn <= 3; turn++ {
						if status, by, _, body := up.turn(g, key, tc.model, first, stream); status != http.StatusOK || by != "own-key" {
							t.Errorf("turn %d: %d by %q, want the organization's key: %s", turn, status, by, body)
						}
					}
				})
			}
		}
	}
}

// With several accounts for a model, the one that made a response continues it.
func TestResponsesAccountContinuesItsOwnResponse(t *testing.T) {
	owners := []string{"one", "two", "three"}
	for _, stream := range []bool{false, true} {
		t.Run("stream="+strconv.FormatBool(stream), func(t *testing.T) {
			g, up := newResponsesGateway(t, &tenant.OrgConfig{})
			roundRobin := accountpool.StrategyRoundRobin
			if _, err := g.srv.accountPoolMgr.UpdatePolicy(accountpool.Caller{WorkspaceID: "org-m", UserID: "admin", IsAdmin: true},
				accountpool.UpdatePolicyRequest{Strategy: &roundRobin}); err != nil {
				t.Fatal(err)
			}
			for _, owner := range owners {
				g.connect(t, owner, accountpool.ScopeWorkspacePool, func(r *accountpool.CreateAccountRequest) { r.DailyTokenCap = 100000 })
			}
			key := g.key(t, "alice", nil, nil)
			made := map[string]string{} // account -> a response that it made
			for range 2 * len(owners) {
				status, by, id, body := up.turn(g, key, restingModel, "", stream)
				if status != http.StatusOK {
					t.Fatalf("first turn: %d %s", status, body)
				}
				made[by] = id
			}
			if len(made) != len(owners) {
				t.Fatalf("first turns by %v, want one of each account", made)
			}
			for account, previous := range made {
				for turn := 2; turn <= 5; turn++ { // each turn continues the one before
					status, by, id, body := up.turn(g, key, restingModel, previous, stream)
					if status != http.StatusOK || by != account {
						t.Fatalf("turn %d: %d by %q, want %q: %s", turn, status, by, account, body)
					}
					previous = id
				}
			}
			for _, id := range g.ids {
				if got := g.srv.accountPoolMgr.Quota().OpenReservations(id); got != 0 {
					t.Errorf("%d reservations of an account are open", got)
				}
			}
		})
	}
}

// A response whose account is gone or has another token is refused as one that
// cannot be continued, whatever other account has the model: no other gets it, and
// the client is not told to wait.
func TestResponsesAccountThatCannotContinueIsRefused(t *testing.T) {
	admin := accountpool.Caller{WorkspaceID: "org-m", UserID: "one", IsAdmin: true}
	for _, tc := range []struct {
		name   string
		other  bool // another account has the model
		change func(*testing.T, *restingGateway, string)
	}{
		{name: "disconnected", other: true, change: func(t *testing.T, g *restingGateway, id string) {
			if err := g.srv.accountPoolMgr.DeleteAccount(admin, id); err != nil {
				t.Fatal(err)
			}
		}},
		{name: "another token", change: func(t *testing.T, g *restingGateway, id string) {
			if err := g.srv.accountPoolMgr.DeleteAccount(admin, id); err != nil {
				t.Fatal(err)
			}
			if err := g.srv.accountPoolMgr.RehydrateAccount("org-m", "one", accountpool.RehydrateAccountPayload{
				ID: id, Provider: "xai", AuthType: accountpool.AuthTypeOAuth2, Scope: accountpool.ScopeWorkspacePool, Models: []string{restingModel},
				Credentials: accountpool.CredentialMaterial{AccessToken: "oa-token-of-one-renewed"},
			}); err != nil {
				t.Fatal(err)
			}
		}},
	} {
		for _, fallback := range []bool{true, false} {
			for _, listed := range []bool{true, false} { // the gateway has a provider of the same name
				t.Run(tc.name+"/fallback="+strconv.FormatBool(fallback)+"/gateway provider="+strconv.FormatBool(listed), func(t *testing.T) {
					g, up := newResponsesGateway(t, &tenant.OrgConfig{}, func(cfg *config.Config) {
						if listed {
							cfg.Providers["xai"] = config.ProviderConfig{BaseURL: "http://127.0.0.1:1", APIKey: "k", APIFormat: "openai", Models: []string{"z"}}
						}
					})
					setPoolFallback(t, g, fallback)
					account := g.connect(t, "one", accountpool.ScopeWorkspacePool, nil)
					key := g.key(t, "alice", nil, nil)
					status, _, first, body := up.turn(g, key, restingModel, "", false)
					if status != http.StatusOK {
						t.Fatalf("first turn: %d %s", status, body)
					}
					if tc.other {
						g.connect(t, "two", accountpool.ScopeWorkspacePool, nil)
					}
					tc.change(t, g, account)
					status, by, _, body := up.turn(g, key, restingModel, first, false)
					if want := map[bool]int{true: http.StatusNotFound, false: http.StatusServiceUnavailable}[listed]; status != want || by != "" || strings.Contains(body, codeAccountPoolExhausted) {
						t.Errorf("continued: %d by %q, want %d and no call: %s", status, by, want, body)
					}
					if status, _, _, body := up.turn(g, key, restingModel, "", false); status != http.StatusOK {
						t.Errorf("a new conversation: %d %s", status, body)
					}
				})
			}
		}
	}
}

// Where the key or the organization's rules leave the mapped provider out, the
// connected account serves the model. Rules scoped to chat and Messages only
// still leave /v1/responses on the organization's mapped provider.
func TestResponsesAccountServesWhereTheMappedProviderMayNot(t *testing.T) {
	for _, tc := range []struct {
		name    string
		allowed []string
		routing *tenant.RoutingConfig
		want    string
	}{
		{name: "the key's providers", allowed: []string{"xai"}, want: "oa-token-of-admin"},
		{name: "the organization's provider lock", routing: &tenant.RoutingConfig{ProviderLock: &tenant.ProviderLockConfig{Enabled: true, DenyProviders: []string{"openrouter"}}, ProviderRulesAllEndpoints: &onAllEndpoints}, want: "oa-token-of-admin"},
		{name: "the organization's provider lock on chat and Messages only", routing: &tenant.RoutingConfig{ProviderLock: &tenant.ProviderLockConfig{Enabled: true, DenyProviders: []string{"openrouter"}}}, want: "own-key"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g, up := newResponsesGateway(t, &tenant.OrgConfig{ModelMap: map[string]string{restingModel: "openrouter"}, Routing: tc.routing,
				Providers: map[string]*tenant.ProviderConfig{"openrouter": {Enabled: true, APIKey: "own-key", Models: []string{"x", "y"}}}})
			g.connect(t, "admin", accountpool.ScopeWorkspacePool, nil)
			key := g.key(t, "alice", nil, tc.allowed)
			previous := ""
			for turn := 1; turn <= 2; turn++ {
				status, by, id, body := up.turn(g, key, restingModel, previous, false)
				if status != http.StatusOK || by != tc.want {
					t.Fatalf("turn %d: %d by %q, want %q: %s", turn, status, by, tc.want, body)
				}
				previous = id
			}
		})
	}
}

func TestResponsesRestingAccountHonorsFallbackOff(t *testing.T) {
	const model = "grok-4.5"
	g := newRestingGateway(t, &tenant.OrgConfig{})
	up := &responsesAccountUpstream{}
	upstream := httptest.NewServer(up)
	t.Cleanup(upstream.Close)

	cache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"xai": {BaseURL: upstream.URL, APIFormat: "openai"},
	}, false)
	t.Cleanup(cache.EvictAll)
	g.srv.handlers.orgProviderCache = cache

	fallbackOff := false
	if _, err := g.srv.accountPoolMgr.UpdatePolicy(
		accountpool.Caller{WorkspaceID: "org-m", UserID: "admin", IsAdmin: true},
		accountpool.UpdatePolicyRequest{FallbackToBYOK: &fallbackOff},
	); err != nil {
		t.Fatal(err)
	}

	acctID := g.connect(t, "admin", accountpool.ScopeWorkspacePool, func(r *accountpool.CreateAccountRequest) {
		r.Provider = "xai"
		r.OAuthAccessToken = "oa-resting"
		r.Models = []string{model}
	})
	g.rest(acctID, 2*time.Minute)

	key := g.key(t, "alice", nil, nil)
	rec := g.post(key, "/v1/responses", `{"model":"`+model+`","input":"hi"}`)
	g.wantResting(t, rec, 60, 120)
	if !strings.Contains(rec.Body.String(), codeAccountPoolExhausted) {
		t.Fatalf("body = %s, want code %q", rec.Body.String(), codeAccountPoolExhausted)
	}
}
