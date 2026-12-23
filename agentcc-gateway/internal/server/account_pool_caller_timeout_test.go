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
	switch {
	case status == poolUpstreamHangs:
		<-r.Context().Done()
	case status >= 400:
		w.WriteHeader(status)
		_, _ = io.WriteString(w, `{"error":{"message":"upstream refused","type":"server_error"}}`)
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
func newPoolOutcomeServer(t *testing.T, up *poolUpstream, plugin *refusingPlugin, change func(*config.Config), tokens ...string) (*Server, []string) {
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
	engine := pipeline.NewEngine(authplugin.New(keyStore, true), plugin)
	srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, testModelDBPtr(), tenant.NewStore(), nil)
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
}

var poolRoutes = []poolRoute{
	{"chat", "/v1/chat/completions", `{"model":"grok-4.5","messages":[{"role":"user","content":"hi"}]}`, true},
	{"chat stream", "/v1/chat/completions", `{"model":"grok-4.5","stream":true,"messages":[{"role":"user","content":"hi"}]}`, true},
	{"messages", "/v1/messages", `{"model":"grok-4.5","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`, true},
	{"google", "/v1beta/models/grok-4.5:generateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`, false},
	{"google stream", "/v1beta/models/grok-4.5:streamGenerateContent?alt=sse", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`, true},
}

func (r poolRoute) send(ctx context.Context, srv *Server, timeout string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, r.path, strings.NewReader(r.body)).WithContext(ctx)
	req.Header.Set("Authorization", "Bearer "+poolOutcomeKey)
	req.Header.Set("Content-Type", "application/json")
	if timeout != "" {
		req.Header.Set("x-agentcc-timeout", timeout)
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
		cfg.Routing.ModelTimeouts = map[string]time.Duration{"grok-4.5": 500 * time.Millisecond}
	}
	cases := []struct {
		name          string
		upstream      int
		callerTimeout string
		callerLeaves  time.Duration
		change        func(*config.Config)
		refusal       refusingPlugin
		wantCalls     int
		wantCooling   bool
		wantReauth    bool
	}{
		{name: "the caller's own timeout", upstream: poolUpstreamHangs, callerTimeout: "500ms", wantCalls: 1},
		{name: "a caller that leaves", upstream: poolUpstreamHangs, callerLeaves: 500 * time.Millisecond, wantCalls: 1},
		{name: "a failed store before the call", refusal: refusingPlugin{before: &models.APIError{
			Status: http.StatusServiceUnavailable, Type: models.ErrTypeServer, Code: "service_unavailable", Message: "store failed"}}},
		{name: "a check that fails on the answer", refusal: refusingPlugin{after: models.ErrGuardrailUnavailable("check failed")}, wantCalls: 1},
		{name: "a budget throttle before the call", refusal: refusingPlugin{before: &models.APIError{
			Status: http.StatusTooManyRequests, Type: models.ErrTypeRateLimit, Code: "budget_throttled", Message: "throttled", RetryAfterSec: 30}}},
		{name: "a used-up budget before the call", refusal: refusingPlugin{before: &models.APIError{
			Status: http.StatusTooManyRequests, Type: models.ErrTypeInsufficientQuota, Code: "org_budget_exceeded", Message: "used up"}}},
		{name: "the gateway's timeout", upstream: poolUpstreamHangs, change: modelTimeout, wantCalls: 1, wantCooling: true},
		{name: "a caller limit above the gateway's timeout", upstream: poolUpstreamHangs, change: modelTimeout, callerTimeout: "750ms", wantCalls: 1, wantCooling: true},
		{name: "the account's 429", upstream: http.StatusTooManyRequests, wantCalls: 1, wantCooling: true},
		{name: "the account's 500", upstream: http.StatusInternalServerError, wantCalls: 1, wantCooling: true},
		{name: "the account's 401", upstream: http.StatusUnauthorized, wantCalls: 1, wantReauth: true},
	}
	for _, tc := range cases {
		for _, route := range poolRoutes {
			t.Run(tc.name+"/"+route.name, func(t *testing.T) {
				t.Parallel()
				up := &poolUpstream{status: map[string]int{token: tc.upstream}, calls: map[string]int{}}
				refusal := tc.refusal
				srv, ids := newPoolOutcomeServer(t, up, &refusal, tc.change, token)
				ctx := context.Background()
				if tc.callerLeaves > 0 {
					var leave context.CancelFunc
					ctx, leave = context.WithCancel(ctx)
					defer time.AfterFunc(tc.callerLeaves, leave).Stop()
				}
				w := route.send(ctx, srv, tc.callerTimeout)
				// A caller that left reads no answer, and a stream's status is
				// out before its answer is checked.
				if w.Code < 400 && tc.callerLeaves == 0 && tc.refusal.after == nil {
					t.Fatalf("answered %d, want an error: %s", w.Code, w.Body)
				}
				if got := up.callsOf(token); (got > 0) != (tc.wantCalls > 0) {
					t.Fatalf("the account got %d calls, want %d: %d %s", got, tc.wantCalls, w.Code, w.Body)
				}
				view := poolOutcomeView(t, srv, ids[0])
				if got := srv.accountPoolMgr.Quota().IsCooling(ids[0]); got != tc.wantCooling {
					t.Errorf("cooling = %v, want %v (answer %d %s)", got, tc.wantCooling, w.Code, w.Body)
				}
				if got := view.Quota.ConsecutiveFailures > 0; got != tc.wantCooling {
					t.Errorf("consecutive_failures = %d, want failures = %v", view.Quota.ConsecutiveFailures, tc.wantCooling)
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
	}, first, second)

	held := make(chan struct{})
	go func() { defer close(held); poolRoutes[0].send(context.Background(), srv, "3s") }()
	for deadline := time.Now().Add(2 * time.Second); up.callsOf(first) == 0; time.Sleep(5 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal("the first request never reached the account")
		}
	}
	w := poolRoutes[0].send(context.Background(), srv, "")
	if w.Code != http.StatusOK || up.callsOf(second) != 1 {
		t.Fatalf("answered %d with %d calls on the second account, want 200 from it: %s", w.Code, up.callsOf(second), w.Body)
	}
	if srv.accountPoolMgr.Quota().IsCooling(ids[0]) {
		t.Error("the busy account is cooling, though nothing was sent to it")
	}
	<-held
	if view := poolOutcomeView(t, srv, ids[0]); view.Quota.ConsecutiveFailures != 0 {
		t.Errorf("consecutive_failures = %d on the busy account, want 0", view.Quota.ConsecutiveFailures)
	}
}
