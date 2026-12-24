package server

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// refusingPlugin refuses a request before the provider call (before), or
// withholds its answer after it (after).
type refusingPlugin struct{ before, after *models.APIError }

func (*refusingPlugin) Name() string  { return "test-refusal" }
func (*refusingPlugin) Priority() int { return 500 }
func (p *refusingPlugin) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	if p.before != nil {
		return pipeline.ResultError(p.before)
	}
	return pipeline.ResultContinue()
}
func (p *refusingPlugin) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	if p.after != nil {
		return pipeline.ResultError(p.after)
	}
	return pipeline.ResultContinue()
}

// poolUpstream answers each connected account by its token: with a status, or
// not at all for hang.
type poolUpstream struct {
	mu     sync.Mutex
	status map[string]int
	calls  map[string]int
	code   string // the error code of a refusal
	onCall func() // runs when a call arrives
}

const poolUpstreamHangs = -1

func (u *poolUpstream) callsOf(token string) int {
	u.mu.Lock()
	defer u.mu.Unlock()
	return u.calls[token]
}

func (u *poolUpstream) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	if !strings.HasSuffix(r.URL.Path, "/chat/completions") {
		_, _ = io.WriteString(w, `{"object":"list","data":[]}`)
		return
	}
	body, _ := io.ReadAll(r.Body)
	token := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
	u.mu.Lock()
	u.calls[token]++
	status := u.status[token]
	u.mu.Unlock()
	if u.onCall != nil {
		u.onCall()
	}
	switch {
	case status == poolUpstreamHangs:
		<-r.Context().Done()
	case status >= 400:
		w.WriteHeader(status)
		_, _ = io.WriteString(w, `{"error":{"message":"upstream refused","type":"server_error","code":"`+u.code+`"}}`)
	case strings.Contains(string(body), `"stream":true`):
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, `data: {"id":"c1","object":"chat.completion.chunk","model":"grok-4.5","choices":[{"index":0,"delta":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`+"\n\ndata: [DONE]\n\n")
	default:
		_, _ = io.WriteString(w, `{"id":"c1","object":"chat.completion","model":"grok-4.5","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`)
	}
}

const (
	poolOutcomeOrg = "org-pool-outcome"
	poolOutcomeKey = "sk-agentcc-pool-outcome-0123456789abcdef"
	poolOutcomeCap = 1_000_000
)

// newPoolOutcomeServer is a gateway whose key uses one connected account per
// token, in order of priority.
func newPoolOutcomeServer(t *testing.T, up *poolUpstream, plugin *refusingPlugin, change func(*config.Config), retries bool, tokens ...string) (*Server, []string) {
	t.Helper()
	upstream := httptest.NewServer(up)
	t.Cleanup(upstream.Close)
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Providers["xai"] = config.ProviderConfig{
		BaseURL: upstream.URL + "/v1", APIKey: "op-unused", APIFormat: "openai", Models: []string{"grok-4.5"},
	}
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name: "pool-key", Key: poolOutcomeKey, Owner: "admin", KeyType: "customer",
		Metadata: map[string]string{"org_id": poolOutcomeOrg},
	}}
	if change != nil {
		change(cfg)
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { registry.Close() })
	keyStore := auth.NewKeyStore(cfg.Auth)
	// A long wait before a retry, for a request that ends in it.
	orgs := tenant.NewStore()
	orgs.Set(poolOutcomeOrg, &tenant.OrgConfig{Routing: &tenant.RoutingConfig{Retry: &tenant.RetryConfig{
		Enabled: retries, MaxRetries: 1, InitialDelay: "30s", MaxDelay: "30s", OnStatusCodes: []int{http.StatusBadGateway}}}})
	engine := pipeline.NewEngine(authplugin.New(keyStore, true), plugin)
	srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, testModelDBPtr(), orgs, nil)
	srv.handlers.allowConfigBaseURLForOAuth = true
	srv.ready.Store(true)
	t.Cleanup(func() { srv.Shutdown(context.Background()) })

	caller := accountpool.Caller{WorkspaceID: poolOutcomeOrg, UserID: "admin", IsAdmin: true}
	byok, strategy := false, accountpool.StrategyPriorityFallback
	if _, err := srv.accountPoolMgr.UpdatePolicy(caller, accountpool.UpdatePolicyRequest{FallbackToBYOK: &byok, Strategy: &strategy}); err != nil {
		t.Fatal(err)
	}
	ids := make([]string, len(tokens))
	for i, token := range tokens {
		account, err := srv.accountPoolMgr.CreateAccount(caller, accountpool.CreateAccountRequest{
			Provider: "xai", Label: token, AuthType: accountpool.AuthTypeOAuth2, Scope: accountpool.ScopeWorkspacePool,
			OAuthAccessToken: token, Models: []string{"grok-4.5"}, Priority: i + 1, DailyTokenCap: poolOutcomeCap,
		})
		if err != nil {
			t.Fatal(err)
		}
		ids[i] = account.ID
	}
	return srv, ids
}

func poolOutcomeView(t *testing.T, srv *Server, id string) accountpool.AccountView {
	t.Helper()
	view, err := srv.accountPoolMgr.GetAccount(accountpool.Caller{WorkspaceID: poolOutcomeOrg, UserID: "admin", IsAdmin: true}, id)
	if err != nil {
		t.Fatal(err)
	}
	return *view
}

type poolRoute struct {
	name, path, body string
	notesAccount     bool // the route says whose credential its failed call used
	hasDeadline      bool // the route applies x-agentcc-deadline-ms
}

var poolRoutes = []poolRoute{
	{"chat", "/v1/chat/completions", `{"model":"grok-4.5","messages":[{"role":"user","content":"hi"}]}`, true, true},
	{"chat stream", "/v1/chat/completions", `{"model":"grok-4.5","stream":true,"messages":[{"role":"user","content":"hi"}]}`, true, true},
	{"messages", "/v1/messages", `{"model":"grok-4.5","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`, true, false},
	{"google", "/v1beta/models/grok-4.5:generateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`, false, false},
	{"google stream", "/v1beta/models/grok-4.5:streamGenerateContent?alt=sse", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`, true, false},
}

func (r poolRoute) send(ctx context.Context, srv *Server, headers map[string]string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, r.path, strings.NewReader(r.body)).WithContext(ctx)
	req.Header.Set("Authorization", "Bearer "+poolOutcomeKey)
	req.Header.Set("Content-Type", "application/json")
	for name, value := range headers {
		req.Header.Set(name, value)
	}
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	return w
}

// A connected account serves every caller of its workspace. Only its own
// failure starts its cooldown: never one caller's short timeout, nor a call the
// gateway refused itself.
func TestAccountPoolCooldownIsOnlyForTheAccountsOwnFailure(t *testing.T) {
	const token = "oa-pool-outcome-1"
	modelTimeout := func(cfg *config.Config) {
		cfg.Routing.ModelTimeouts = map[string]time.Duration{"grok-4.5": 2 * time.Second}
	}
	timeout := func(v string) map[string]string { return map[string]string{"x-agentcc-timeout": v} }
	deadline := func(ms string) map[string]string { return map[string]string{"x-agentcc-deadline-ms": ms} }
	const ownDeadline = "the caller's own deadline"
	cases := []struct {
		name         string
		upstream     int
		headers      map[string]string
		callerLeaves bool // once its call is with the provider
		code         string
		retries      bool
		change       func(*config.Config)
		refusal      refusingPlugin
		wantCalls    int
		wantCooling  bool
		wantReauth   bool
	}{
		{name: "the caller's own timeout", upstream: poolUpstreamHangs, headers: timeout("1s"), wantCalls: 1},
		{name: ownDeadline, upstream: poolUpstreamHangs, change: modelTimeout, headers: deadline("1000"), wantCalls: 1},
		{name: "a caller that leaves", upstream: poolUpstreamHangs, callerLeaves: true, wantCalls: 1},
		{name: "a failed store before the call", refusal: refusingPlugin{before: &models.APIError{
			Status: http.StatusServiceUnavailable, Type: models.ErrTypeServer, Code: "service_unavailable", Message: "store failed"}}},
		{name: "a check that fails on the answer", refusal: refusingPlugin{after: models.ErrGuardrailUnavailable("check failed")}, wantCalls: 1},
		{name: "a budget throttle before the call", refusal: refusingPlugin{before: &models.APIError{
			Status: http.StatusTooManyRequests, Type: models.ErrTypeRateLimit, Code: "budget_throttled", Message: "throttled", RetryAfterSec: 30}}},
		{name: "a used-up budget before the call", refusal: refusingPlugin{before: &models.APIError{
			Status: http.StatusTooManyRequests, Type: models.ErrTypeInsufficientQuota, Code: "org_budget_exceeded", Message: "used up"}}},
		{name: "the gateway's timeout", upstream: poolUpstreamHangs, change: modelTimeout, wantCalls: 1, wantCooling: true},
		{name: "a caller limit above the gateway's timeout", upstream: poolUpstreamHangs, change: modelTimeout, headers: timeout("3s"), wantCalls: 1, wantCooling: true},
		{name: "a caller deadline above the gateway's timeout", upstream: poolUpstreamHangs, change: modelTimeout, headers: deadline("30000"), wantCalls: 1, wantCooling: true},
		{name: "the account's 429 under a deadline", upstream: http.StatusTooManyRequests, headers: deadline("30000"), wantCalls: 1, wantCooling: true},
		{name: "the account's 500 under a deadline", upstream: http.StatusInternalServerError, headers: deadline("30000"), wantCalls: 1, wantCooling: true},
		{name: "the account's used-up quota", upstream: http.StatusTooManyRequests, code: "insufficient_quota", wantCalls: 1, wantCooling: true},
		{name: "a caller limit in the wait after the account's 502", upstream: http.StatusBadGateway, retries: true, headers: timeout("1s"), wantCalls: 1, wantCooling: true},
		{name: "the account's 429", upstream: http.StatusTooManyRequests, wantCalls: 1, wantCooling: true},
		{name: "the account's 500", upstream: http.StatusInternalServerError, wantCalls: 1, wantCooling: true},
		{name: "the account's 401", upstream: http.StatusUnauthorized, wantCalls: 1, wantReauth: true},
	}
	for _, tc := range cases {
		for _, route := range poolRoutes {
			t.Run(tc.name+"/"+route.name, func(t *testing.T) {
				t.Parallel()
				up := &poolUpstream{status: map[string]int{token: tc.upstream}, calls: map[string]int{}, code: tc.code}
				ctx := context.Background()
				if tc.callerLeaves {
					ctx, up.onCall = context.WithCancel(ctx)
				}
				refusal := tc.refusal
				srv, ids := newPoolOutcomeServer(t, up, &refusal, tc.change, tc.retries, token)
				w := route.send(ctx, srv, tc.headers)
				// A caller that left reads no answer, and a stream's status is
				// out before its answer is checked.
				if w.Code < 400 && !tc.callerLeaves && tc.refusal.after == nil {
					t.Fatalf("answered %d, want an error: %s", w.Code, w.Body)
				}
				if tc.upstream == poolUpstreamHangs && !tc.callerLeaves && w.Code != http.StatusGatewayTimeout {
					t.Fatalf("answered %d, want 504 for a time limit: %s", w.Code, w.Body)
				}
				if got := up.callsOf(token); (got > 0) != (tc.wantCalls > 0) {
					t.Fatalf("the account got %d calls, want %d: %d %s", got, tc.wantCalls, w.Code, w.Body)
				}
				// Without the deadline, the gateway's timeout ends the call.
				wantCooling := tc.wantCooling || (tc.name == ownDeadline && !route.hasDeadline)
				view := poolOutcomeView(t, srv, ids[0])
				if got := srv.accountPoolMgr.Quota().IsResting(ids[0], "grok-4.5"); got != wantCooling {
					t.Errorf("cooling = %v, want %v (answer %d %s)", got, wantCooling, w.Code, w.Body)
				}
				if got := view.Quota.ConsecutiveFailures > 0; got != wantCooling {
					t.Errorf("consecutive_failures = %d, want failures = %v", view.Quota.ConsecutiveFailures, wantCooling)
				}
				// A route without the note cannot tie a 401 to the account.
				if want := tc.wantReauth && route.notesAccount; view.ReauthRequired != want {
					t.Errorf("reauth_required = %v, want %v", view.ReauthRequired, want)
				}
				account := &accountpool.Account{ID: ids[0], DailyTokenCap: poolOutcomeCap}
				if _, free := srv.accountPoolMgr.Quota().Reserve(account, poolOutcomeCap-view.Quota.DailyTokensUsed, 0); !free {
					t.Error("the request's reservation was not released")
				}
			})
		}
	}
}

// The gateway's own refusal of an account's call (no free slot) moves the
// request to the next account and leaves the first one out of cooldown.
func TestAccountPoolBusyAccountFailsOverWithoutCooldown(t *testing.T) {
	const first, second = "oa-pool-busy-1", "oa-pool-busy-2"
	up := &poolUpstream{status: map[string]int{first: poolUpstreamHangs}, calls: map[string]int{}}
	srv, ids := newPoolOutcomeServer(t, up, &refusingPlugin{}, func(cfg *config.Config) {
		xai := cfg.Providers["xai"]
		xai.MaxConcurrent, xai.QueueTimeout = 1, 50*time.Millisecond
		cfg.Providers["xai"] = xai
	}, false, first, second)

	held := make(chan struct{})
	go func() {
		defer close(held)
		poolRoutes[0].send(context.Background(), srv, map[string]string{"x-agentcc-timeout": "3s"})
	}()
	for deadline := time.Now().Add(2 * time.Second); up.callsOf(first) == 0; time.Sleep(5 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal("the first request never reached the account")
		}
	}
	w := poolRoutes[0].send(context.Background(), srv, nil)
	if w.Code != http.StatusOK || up.callsOf(second) != 1 {
		t.Fatalf("answered %d with %d calls on the second account, want 200 from it: %s", w.Code, up.callsOf(second), w.Body)
	}
	if srv.accountPoolMgr.Quota().IsResting(ids[0], "grok-4.5") {
		t.Error("the busy account is cooling, though nothing was sent to it")
	}
	<-held
	if view := poolOutcomeView(t, srv, ids[0]); view.Quota.ConsecutiveFailures != 0 {
		t.Errorf("consecutive_failures = %d on the busy account, want 0", view.Quota.ConsecutiveFailures)
	}
}

// A request whose time is over before the next account's call leaves that
// account, and every one after it, as it was. Only the account that answered
// 429 cools down.
func TestAccountPoolFailoverPastTheDeadlineCoolsOnlyTheCalledAccount(t *testing.T) {
	const first, second, third = "oa-pool-late-1", "oa-pool-late-2", "oa-pool-late-3"
	up := &poolUpstream{status: map[string]int{first: http.StatusTooManyRequests}, calls: map[string]int{}}
	srv, ids := newPoolOutcomeServer(t, up, &refusingPlugin{}, nil, false, first, second, third)
	srv.handlers.hookObserver = func(hook, detail string, rc *models.RequestContext) {
		if hook == hookBeginAttempt && strings.HasPrefix(detail, string(models.AttemptFailover)+" ") {
			rc.StartTime = rc.StartTime.Add(-time.Hour) // the deadline is over now
		}
	}
	w := poolRoutes[0].send(context.Background(), srv, map[string]string{"x-agentcc-deadline-ms": "60000"})
	if w.Code < 400 || up.callsOf(first) != 1 || up.callsOf(second)+up.callsOf(third) != 0 {
		t.Fatalf("answered %d with %d, %d and %d calls, want an error and one call to the first account: %s",
			w.Code, up.callsOf(first), up.callsOf(second), up.callsOf(third), w.Body)
	}
	for i, id := range ids {
		if got, want := srv.accountPoolMgr.Quota().IsResting(id, "grok-4.5"), i == 0; got != want {
			t.Errorf("account %d: cooling = %v, want %v", i+1, got, want)
		}
		if failures := poolOutcomeView(t, srv, id).Quota.ConsecutiveFailures; (failures > 0) != (i == 0) {
			t.Errorf("account %d: consecutive_failures = %d", i+1, failures)
		}
	}
}

// The request was already sent to another account, so it reads as dispatched:
// the gateway's refusal of the next account's call must still not cool that one.
func TestAccountPoolRefusalAfterAnotherAccountsCallDoesNotCool(t *testing.T) {
	for _, tc := range []struct {
		name        string
		err         *models.APIError
		wantCooling bool
	}{
		{"the gateway's budget throttle", &models.APIError{Status: http.StatusTooManyRequests, Type: models.ErrTypeRateLimit, Code: "budget_throttled"}, false},
		{"the gateway's used-up budget", &models.APIError{Status: http.StatusTooManyRequests, Type: models.ErrTypeInsufficientQuota, Code: "org_budget_exceeded"}, false},
		{"the provider's used-up quota", &models.APIError{Status: http.StatusTooManyRequests, Type: models.ErrTypeRateLimit, Code: "insufficient_quota",
			UpstreamStatus: http.StatusTooManyRequests}, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv, ids := newPoolOutcomeServer(t, &poolUpstream{calls: map[string]int{}}, &refusingPlugin{}, nil, false, "oa-pool-refused-1")
			ctx, _ := models.WithRequestScope(context.Background(), "")
			models.MarkDispatched(ctx)
			rc := &models.RequestContext{Metadata: map[string]string{"account_pool_id": ids[0], "account_pool_workspace_id": poolOutcomeOrg}}
			srv.handlers.recordAccountPoolOutcome(ctx, rc, tc.err)
			if got := srv.accountPoolMgr.Quota().IsCooling(ids[0]); got != tc.wantCooling {
				t.Errorf("cooling = %v, want %v", got, tc.wantCooling)
			}
		})
	}
}
