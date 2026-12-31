package server

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// delegatedPoolServer is a gateway whose key store holds no key of the
// delegated caller, with an organization that has no provider of its own and
// no managed models: only a connected account can serve restingModel.
func delegatedPoolServer(t *testing.T, up *poolUpstream, org *tenant.OrgConfig) *Server {
	t.Helper()
	srv := newDelegated733Server(t)
	readyEpoch733(srv)
	if err := srv.handlers.tenantStore.Set(delegated733Org, org); err != nil {
		t.Fatal(err)
	}
	upstream := httptest.NewServer(up)
	t.Cleanup(upstream.Close)
	cache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"xai": {BaseURL: upstream.URL, APIFormat: "openai"},
	}, false)
	t.Cleanup(cache.EvictAll)
	srv.handlers.orgProviderCache = cache
	srv.handlers.allowConfigBaseURLForOAuth = true
	return srv
}

func connectDelegated(t *testing.T, srv *Server, org, user, token string, scope accountpool.Scope, priority int) string {
	t.Helper()
	acct, err := srv.accountPoolMgr.CreateAccount(accountpool.Caller{WorkspaceID: org, UserID: user, IsAdmin: true}, accountpool.CreateAccountRequest{
		Provider: "xai", AuthType: accountpool.AuthTypeOAuth2, Scope: scope, OAuthAccessToken: token,
		Models: []string{restingModel}, Priority: priority,
	})
	if err != nil {
		t.Fatalf("CreateAccount: %v", err)
	}
	return acct.ID
}

// A Console run and a playground call are served by the connected account of
// the person their grant names, streamed or not, and say so.
func TestDelegatedCallUsesTheConnectedAccount(t *testing.T) {
	send := map[string]func(*Server, string) *httptest.ResponseRecorder{
		"console run": func(srv *Server, body string) *httptest.ResponseRecorder {
			return crE2EConsoleRun(srv, body, []string{restingModel})
		},
		"playground": func(srv *Server, body string) *httptest.ResponseRecorder { return crE2EPlayground(srv, body) },
	}
	for kind, call := range send {
		for _, stream := range []bool{false, true} {
			name := kind
			if stream {
				name += ", streamed"
			}
			t.Run(name, func(t *testing.T) {
				up := &poolUpstream{calls: map[string]int{}}
				srv := delegatedPoolServer(t, up, &tenant.OrgConfig{})
				id := connectDelegated(t, srv, delegated733Org, delegated733User, "oa-own", accountpool.ScopePersonal, 1)

				w := call(srv, crE2EBody(restingModel, stream))
				if w.Code != http.StatusOK {
					t.Fatalf("status = %d, want 200 from the connected account: %s", w.Code, w.Body.String())
				}
				if n := up.callsOf("oa-own"); n != 1 {
					t.Errorf("the connected account was sent %d calls, want 1", n)
				}
				if got := w.Header().Values("x-agentcc-billing-mode"); len(got) != 1 || got[0] != "byos" {
					t.Errorf("x-agentcc-billing-mode = %q, want byos", got)
				}
				if snap := srv.accountPoolMgr.Quota().Snapshot(&accountpool.Account{ID: id}); snap.TotalRequests != 1 {
					t.Errorf("the account's record has %d requests, want 1", snap.TotalRequests)
				}
			})
		}
	}
}

// The person is the grant's alone. Another person's own account, and another
// organization's shared one, never serve the call, also when a header names
// their owner.
func TestDelegatedCallNeverUsesAnotherPersonsAccount(t *testing.T) {
	const otherUser, otherOrg = "44444444-4444-4444-8444-444444444444", "55555555-5555-4555-8555-555555555555"
	up := &poolUpstream{calls: map[string]int{}}
	srv := delegatedPoolServer(t, up, &tenant.OrgConfig{})
	connectDelegated(t, srv, delegated733Org, otherUser, "oa-other-person", accountpool.ScopePersonal, 1)
	connectDelegated(t, srv, otherOrg, otherUser, "oa-other-org", accountpool.ScopeWorkspacePool, 1)

	for name, headers := range map[string][]string{
		"no header":            nil,
		"names another person": {"X-Account-Pool-User-Id", otherUser, "X-Workspace-User-Id", otherUser},
		"names another org":    {"X-Account-Pool-Workspace-Id", otherOrg, "X-Account-Pool-User-Id", otherUser, "X-Account-Pool-Role", "admin"},
	} {
		t.Run(name, func(t *testing.T) {
			w := crE2EConsoleRun(srv, crE2EBody(restingModel, false), []string{restingModel}, headers...)
			if w.Code == http.StatusOK {
				t.Errorf("status = 200, want a refusal: the caller has no account: %s", w.Body.String())
			}
			for _, token := range []string{"oa-other-person", "oa-other-org"} {
				if n := up.callsOf(token); n != 0 {
					t.Errorf("%s was sent %d calls", token, n)
				}
			}
		})
	}
}

// A delegated call moves to the person's next account after a 429, and is told
// to wait when every account rests.
func TestDelegatedCallMovesOnFromARestingAccount(t *testing.T) {
	up := &poolUpstream{calls: map[string]int{}, status: map[string]int{"oa-first": http.StatusTooManyRequests}}
	srv := delegatedPoolServer(t, up, &tenant.OrgConfig{})
	strategy := accountpool.StrategyPriorityFallback
	if _, err := srv.accountPoolMgr.UpdatePolicy(accountpool.Caller{WorkspaceID: delegated733Org, UserID: delegated733User, IsAdmin: true},
		accountpool.UpdatePolicyRequest{Strategy: &strategy}); err != nil {
		t.Fatal(err)
	}
	connectDelegated(t, srv, delegated733Org, delegated733User, "oa-first", accountpool.ScopePersonal, 1)
	second := connectDelegated(t, srv, delegated733Org, delegated733User, "oa-second", accountpool.ScopePersonal, 2)
	run := func() *httptest.ResponseRecorder {
		return crE2EConsoleRun(srv, crE2EBody(restingModel, false), []string{restingModel})
	}

	w := run()
	if w.Code != http.StatusOK || up.callsOf("oa-first") != 1 || up.callsOf("oa-second") != 1 {
		t.Fatalf("status = %d with %d and %d calls, want 200 from the second account: %s",
			w.Code, up.callsOf("oa-first"), up.callsOf("oa-second"), w.Body.String())
	}
	if got := w.Header().Get("x-agentcc-billing-mode"); got != "byos" {
		t.Errorf("x-agentcc-billing-mode = %q, want byos", got)
	}

	srv.accountPoolMgr.Quota().SetCooldown(second, 90*time.Second, "rate_limited_429")
	if w := run(); w.Code != http.StatusTooManyRequests || !strings.Contains(w.Body.String(), codeAccountPoolExhausted) || w.Header().Get("Retry-After") == "" {
		t.Errorf("status = %d, Retry-After = %q, want 429 %s: %s", w.Code, w.Header().Get("Retry-After"), codeAccountPoolExhausted, w.Body.String())
	}
}

// The organization's own provider key still comes before a connected account,
// and is told apart from it.
func TestDelegatedCallPrefersTheOwnProviderKey(t *testing.T) {
	up := &poolUpstream{calls: map[string]int{}}
	srv := delegatedPoolServer(t, up, &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"xai": {Enabled: true, APIKey: "sk-own", Models: []string{restingModel}},
	}})
	connectDelegated(t, srv, delegated733Org, delegated733User, "oa-own", accountpool.ScopePersonal, 1)

	w := crE2EConsoleRun(srv, crE2EBody(restingModel, false), []string{restingModel})
	if w.Code != http.StatusOK || up.callsOf("sk-own") != 1 || up.callsOf("oa-own") != 0 {
		t.Fatalf("status = %d with %d own-key and %d account calls: %s", w.Code, up.callsOf("sk-own"), up.callsOf("oa-own"), w.Body.String())
	}
	if got := w.Header().Get("x-agentcc-billing-mode"); got != "byok" {
		t.Errorf("x-agentcc-billing-mode = %q, want byok", got)
	}
}

// A call with an ordinary gateway key says byos too.
func TestKeyCallOnAConnectedAccountIsBYOS(t *testing.T) {
	g := newRestingGateway(t, &tenant.OrgConfig{})
	g.connect(t, "alice", accountpool.ScopePersonal, nil)
	w := g.post(g.key(t, "alice", nil, nil), "/v1/chat/completions", restingChat(restingModel))
	if w.Code != http.StatusOK {
		t.Fatalf("status = %d: %s", w.Code, w.Body.String())
	}
	if got := w.Header().Values("x-agentcc-billing-mode"); len(got) != 1 || got[0] != "byos" {
		t.Errorf("x-agentcc-billing-mode = %q, want byos", got)
	}
}

func TestServedBillingMode(t *testing.T) {
	for name, tc := range map[string]struct {
		metadata map[string]string
		want     string
	}{
		"none":                            {map[string]string{}, ""},
		"own key":                         {map[string]string{"billing_mode": "byok"}, "byok"},
		"managed":                         {map[string]string{"billing_mode": "managed"}, "managed"},
		"account, unsent":                 {map[string]string{"billing_mode": "byok", "account_pool_id": "a"}, "byos"},
		"account, sent":                   {map[string]string{"billing_mode": "byok", "account_pool_id": "a", metaAccountPoolAttempt: "a"}, "byos"},
		"own key after the account":       {map[string]string{"billing_mode": "byok", "account_pool_id": "a", metaAccountPoolAttempt: ""}, "byok"},
		"managed model after the account": {map[string]string{"billing_mode": "managed", "account_pool_id": "a", metaAccountPoolAttempt: ""}, "managed"},
	} {
		if got := servedBillingMode(&models.RequestContext{Metadata: tc.metadata}); got != tc.want {
			t.Errorf("%s: %q, want %q", name, got, tc.want)
		}
	}
}
