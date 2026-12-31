package server

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/async"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

func newAccountPoolQuotaHandlers(t *testing.T) (*Handlers, *accountpool.Manager, *accountpool.Account) {
	t.Helper()
	vault, err := accountpool.NewVault("0123456789abcdef0123456789abcdef")
	if err != nil {
		t.Fatalf("NewVault: %v", err)
	}
	store, err := accountpool.NewFileStore("")
	if err != nil {
		t.Fatalf("NewFileStore: %v", err)
	}
	mgr, err := accountpool.NewManager(vault, store, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	acct := &accountpool.Account{ID: "acct-genai", WorkspaceID: "ws-1", Provider: "google", DailyTokenCap: 1000, MonthlyUSDCap: 10}
	return &Handlers{accountPoolMgr: mgr}, mgr, acct
}

func newReservationModelDB(model string, maxOutput int, inPerTok, outPerTok float64) (*atomic.Pointer[modeldb.ModelDB], *modeldb.ModelDB) {
	db := modeldb.New(map[string]*modeldb.ModelInfo{
		model: {
			MaxInputTokens:  128000,
			MaxOutputTokens: maxOutput,
			Pricing: modeldb.PricingInfo{
				InputPerToken:  inPerTok,
				OutputPerToken: outPerTok,
			},
		},
	}, nil)
	var ptr atomic.Pointer[modeldb.ModelDB]
	ptr.Store(db)
	return &ptr, db
}

func pooledRC(acctID, reservationID string) *models.RequestContext {
	return &models.RequestContext{Metadata: map[string]string{
		"account_pool_id":           acctID,
		"account_pool_workspace_id": "ws-1",
		accountPoolReservationKey:   reservationID,
	}}
}

// The GenAI handler (stream and non-stream) reports every pooled outcome through
// recordAccountPoolOutcome; this pins that a success records usage and settles the reservation.
func TestAccountPoolQuota_PooledSuccessRecordsUsageAndSettlesReservation(t *testing.T) {
	h, mgr, acct := newAccountPoolQuotaHandlers(t)
	id, ok := mgr.Quota().Reserve(acct, 900, 0)
	if !ok || id == "" {
		t.Fatalf("reserve: ok=%v id=%q", ok, id)
	}
	rc := pooledRC(acct.ID, id)
	rc.Response = &models.ChatCompletionResponse{Usage: &models.Usage{PromptTokens: 40, CompletionTokens: 60, TotalTokens: 100}}
	h.recordAccountPoolOutcome(context.Background(), rc, nil)

	if got := mgr.Quota().Snapshot(acct).DailyTokensUsed; got != 100 {
		t.Fatalf("daily_tokens_used = %d, want 100", got)
	}
	if mgr.Quota().ReservationAccount(id) != "" {
		t.Fatalf("the reservation must be settled (dropped) after the outcome is recorded")
	}
	if _, present := rc.Metadata[accountPoolReservationKey]; present {
		t.Fatalf("reservation id must be cleared from the request metadata")
	}
	// 900 reserved tokens were freed: a large request fits again.
	if _, ok := mgr.Quota().Reserve(acct, 800, 0); !ok {
		t.Fatalf("settled reservation must free the headroom it held")
	}
}

func TestAccountPoolQuota_PooledUpstream429ReleasesReservationAndCoolsAccount(t *testing.T) {
	h, mgr, acct := newAccountPoolQuotaHandlers(t)
	id, ok := mgr.Quota().Reserve(acct, 1000, 0)
	if !ok {
		t.Fatalf("reserve should be admitted")
	}
	rc := pooledRC(acct.ID, id)
	h.recordAccountPoolOutcome(context.Background(), rc, &models.APIError{Status: http.StatusTooManyRequests, UpstreamStatus: http.StatusTooManyRequests, RetryAfterSec: 30})

	if !mgr.Quota().IsCooling(acct.ID) {
		t.Fatalf("an upstream 429 must put the account in cooldown")
	}
	if mgr.Quota().ReservationAccount(id) != "" {
		t.Fatalf("a failed request must release its reservation")
	}
	if got := mgr.Quota().Snapshot(acct).DailyTokensUsed; got != 0 {
		t.Fatalf("a failed request must not record usage, got %d", got)
	}
}

// Parallel calls without max_tokens must not be refused while the account's caps are almost
// unused, also on a model whose own output cap is a large part of the daily token cap.
func TestAccountPoolQuota_ParallelCallsWithoutMaxTokensAreAdmitted(t *testing.T) {
	const model = "gpt-5.3-codex"
	srv := newKeyAuthRouteServer(t)
	srv.handlers.modelDB, _ = newReservationModelDB(model, 128000, 1.75e-6, 14e-6)
	admin := accountpool.Caller{WorkspaceID: "org-parallel", UserID: "admin", IsAdmin: true}
	view, err := srv.accountPoolMgr.CreateAccount(admin, accountpool.CreateAccountRequest{
		Provider:         "openai",
		Label:            "Primary",
		AuthType:         accountpool.AuthTypeOAuth2,
		Scope:            accountpool.ScopeWorkspacePool,
		OAuthAccessToken: "oa-parallel-secret",
		Models:           []string{model},
		DailyTokenCap:    500000,
		MonthlyUSDCap:    5,
	})
	if err != nil {
		t.Fatalf("CreateAccount: %v", err)
	}

	caller := accountpool.Caller{WorkspaceID: "org-parallel", UserID: "alice", KeyID: "key-1"}
	for i := 1; i <= 8; i++ {
		// No call ends before the next one starts, so every reservation stays held.
		rc := &models.RequestContext{Request: &models.ChatCompletionRequest{
			Model:    model,
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
		}}
		_, _, ok, err := srv.handlers.selectAccountPoolProvider(t.Context(), rc, caller, model, nil, nil)
		if err != nil || !ok {
			t.Fatalf("parallel call %d: ok=%v err=%v, want the connected account", i, ok, err)
		}
		if got := srv.accountPoolMgr.Quota().ReservationAccount(rc.Metadata[accountPoolReservationKey]); got != view.ID {
			t.Fatalf("parallel call %d holds a reservation on %q, want %q", i, got, view.ID)
		}
	}
}

// A daily token cap and a monthly USD cap count what finished calls used. Calls that run at
// the same moment all get the account, however long their prompts and max_tokens are, until
// the recorded use has reached the cap.
func TestAccountPoolQuota_CapsCountRecordedUseOnly(t *testing.T) {
	const model = "gpt-5.3-codex"
	for _, tc := range []struct {
		name       string
		tokenCap   int64
		usdCap     float64
		usedTokens int64
		usedUSD    float64
		prompt     string
		maxTokens  int
		calls      int
		refused    bool
	}{
		{name: "long max_tokens", tokenCap: 200_000, prompt: "hi", maxTokens: 64_000, calls: 5},
		{name: "long prompts near the cap", tokenCap: 1_000_000, usedTokens: 990_000, prompt: strings.Repeat("word ", 8_000), maxTokens: 16, calls: 2},
		{name: "a monthly USD cap", usdCap: 1, prompt: "hi", maxTokens: 64_000, calls: 5},
		{name: "a used-up token cap", tokenCap: 200_000, usedTokens: 200_000, prompt: "hi", maxTokens: 16, calls: 1, refused: true},
		{name: "a used-up USD cap", usdCap: 1, usedUSD: 1, prompt: "hi", maxTokens: 16, calls: 1, refused: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv := newKeyAuthRouteServer(t)
			srv.handlers.modelDB, _ = newReservationModelDB(model, 128000, 1.75e-6, 14e-6)
			admin := accountpool.Caller{WorkspaceID: "org-caps", UserID: "admin", IsAdmin: true}
			view, err := srv.accountPoolMgr.CreateAccount(admin, accountpool.CreateAccountRequest{
				Provider:         "openai",
				Label:            "Primary",
				AuthType:         accountpool.AuthTypeOAuth2,
				Scope:            accountpool.ScopeWorkspacePool,
				OAuthAccessToken: "oa-caps-secret",
				Models:           []string{model},
				DailyTokenCap:    tc.tokenCap,
				MonthlyUSDCap:    tc.usdCap,
			})
			if err != nil {
				t.Fatalf("CreateAccount: %v", err)
			}
			fallbackOff := false
			if _, err := srv.accountPoolMgr.UpdatePolicy(admin, accountpool.UpdatePolicyRequest{FallbackToBYOK: &fallbackOff}); err != nil {
				t.Fatalf("UpdatePolicy: %v", err)
			}
			quota := srv.accountPoolMgr.Quota()
			quota.RecordUsage(view.ID, tc.usedTokens, tc.usedUSD)

			content, err := json.Marshal(tc.prompt)
			if err != nil {
				t.Fatal(err)
			}
			caller := accountpool.Caller{WorkspaceID: "org-caps", UserID: "alice", KeyID: "key-1"}
			for i := 1; i <= tc.calls; i++ {
				// No call ends before the next one starts.
				rc := &models.RequestContext{Request: &models.ChatCompletionRequest{
					Model: model, Messages: []models.Message{{Role: "user", Content: content}}, MaxTokens: &tc.maxTokens,
				}}
				_, _, ok, err := srv.handlers.selectAccountPoolProvider(t.Context(), rc, caller, model, nil, nil)
				if tc.refused {
					var refusal *models.APIError
					if ok || !errors.As(err, &refusal) || refusal.Status != http.StatusTooManyRequests || refusal.Code != codeAccountPoolExhausted {
						t.Fatalf("call %d: ok=%v err=%v, want 429 %s", i, ok, err, codeAccountPoolExhausted)
					}
					continue
				}
				if err != nil || !ok {
					t.Fatalf("call %d: ok=%v err=%v, want the connected account", i, ok, err)
				}
				if got := quota.OpenReservations(view.ID); got != i {
					t.Fatalf("%d open reservations during call %d", got, i)
				}
			}
		})
	}
}

// Two Messages requests at once are both answered by the account, though max_tokens of one is
// more than the account's whole daily cap.
func TestAnthropicRouteServesParallelCallsWithinTheRecordedUse(t *testing.T) {
	const model = "llama-3.3-70b"
	srv := newKeyAuthRouteServer(t)
	started, finish := make(chan struct{}, 2), make(chan struct{})
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		started <- struct{}{}
		<-finish
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"c","object":"chat.completion","created":1,"model":"` + model + `","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15}}`))
	}))
	defer upstream.Close()
	orgCache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"groq": {BaseURL: upstream.URL, APIFormat: "openai", Type: "groq"},
	}, false)
	t.Cleanup(orgCache.EvictAll)
	srv.handlers.orgProviderCache = orgCache
	_, key := srv.keyStore.Create("parallel-member", "alice", nil, nil, map[string]string{"org_id": "org-messages", "user_id": "alice"})
	view, err := srv.accountPoolMgr.CreateAccount(accountpool.Caller{WorkspaceID: "org-messages", UserID: "admin", IsAdmin: true}, accountpool.CreateAccountRequest{
		Provider: "groq", Label: "Primary", AuthType: accountpool.AuthTypeOAuth2, Scope: accountpool.ScopeWorkspacePool,
		OAuthAccessToken: "oa-messages-secret", Models: []string{model}, DailyTokenCap: 1000,
	})
	if err != nil {
		t.Fatalf("CreateAccount: %v", err)
	}

	answers := make(chan *httptest.ResponseRecorder, 2)
	send := func() {
		req := httptest.NewRequest(http.MethodPost, "/v1/messages",
			strings.NewReader(`{"model":"`+model+`","max_tokens":64000,"messages":[{"role":"user","content":"hi"}]}`))
		req.Header.Set("Authorization", "Bearer "+key)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		answers <- w
	}
	var early *httptest.ResponseRecorder
	for i := 1; i <= 2 && early == nil; i++ {
		go send()
		select {
		case <-started:
		case early = <-answers:
		case <-time.After(5 * time.Second):
			t.Errorf("call %d did not reach the account", i)
		}
	}
	close(finish)
	if early != nil {
		t.Fatalf("a call ended before the account answered: %d %s", early.Code, early.Body)
	}
	for range 2 {
		if w := <-answers; w.Code != http.StatusOK {
			t.Errorf("answered %d, want 200: %s", w.Code, w.Body)
		}
	}
	if got := srv.accountPoolMgr.Quota().OpenReservations(view.ID); got != 0 {
		t.Errorf("%d reservations are open after both calls", got)
	}
}

// A chat request refused after a pooled account was selected must not keep its reservation.
func TestChatCompletionRefusalReleasesAccountPoolReservation(t *testing.T) {
	srv := newKeyAuthRouteServer(t)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Errorf("a refused request must not reach the upstream provider")
	}))
	defer upstream.Close()
	orgCache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"github-models": {BaseURL: upstream.URL, APIFormat: "openai", Type: "github-models"},
	}, false)
	t.Cleanup(orgCache.EvictAll)
	srv.handlers.orgProviderCache = orgCache
	// A name whose first part is no provider passes the key's group, and is refused once the
	// account is chosen and before the pipeline runs, which gives a reservation back in a
	// way of its own.
	srv.handlers.accessGroupChecker = routing.NewAccessGroupChecker(config.AccessGroupsConfig{"g1": {Models: []string{"meta/llama-4-maverick"}}})

	_, key := srv.keyStore.Create("refusal-member", "alice", nil, nil, map[string]string{
		"org_id":        "org-refusal",
		"user_id":       "alice",
		"access_groups": "g1",
	})
	adminCaller := accountpool.Caller{WorkspaceID: "org-refusal", UserID: "admin", IsAdmin: true}
	const dailyCap = 1000
	view, err := srv.accountPoolMgr.CreateAccount(adminCaller, accountpool.CreateAccountRequest{
		Provider:         "github-models",
		Label:            "Primary",
		AuthType:         accountpool.AuthTypeOAuth2,
		Scope:            accountpool.ScopeWorkspacePool,
		OAuthAccessToken: "oa-refusal-secret",
		Models:           []string{"meta/llama-4-maverick"},
		DailyTokenCap:    dailyCap,
	})
	if err != nil {
		t.Fatalf("CreateAccount: %v", err)
	}

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
		strings.NewReader(`{"model":"meta/llama-4-maverick","max_tokens":1000,"messages":[{"role":"user","content":"hi"}]}`))
	req.Header.Set("Authorization", "Bearer "+key)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusForbidden || !strings.Contains(w.Body.String(), "is not available for this API key") {
		t.Fatalf("expected the refusal of the name, got %d; body=%s", w.Code, w.Body.String())
	}

	if got := srv.accountPoolMgr.Quota().OpenReservations(view.ID); got != 0 {
		t.Fatalf("%d reservations are open after the refusal", got)
	}
	acct := &accountpool.Account{ID: view.ID, WorkspaceID: "org-refusal", Provider: "github-models", DailyTokenCap: dailyCap}
	if _, ok := srv.accountPoolMgr.Quota().Reserve(acct, 1, 0); !ok {
		t.Fatalf("the refused request must release its reservation so the account has headroom under its daily cap again")
	}
}

// The same for a request that the pipeline refuses, before anything is sent.
func TestChatCompletionPipelineRefusalReleasesAccountPoolReservation(t *testing.T) {
	srv := newKeyAuthRouteServer(t)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Errorf("a refused request must not reach the upstream provider")
	}))
	defer upstream.Close()
	orgCache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"groq": {BaseURL: upstream.URL, APIFormat: "openai", Type: "groq"},
	}, false)
	t.Cleanup(orgCache.EvictAll)
	srv.handlers.orgProviderCache = orgCache
	// Refuses the request after routing selected the account, before dispatch.
	srv.handlers.engine = pipeline.NewEngine(refusingCredits{})

	_, key := srv.keyStore.Create("refusal-member", "alice", nil, nil, map[string]string{
		"org_id":  "org-refusal",
		"user_id": "alice",
	})
	adminCaller := accountpool.Caller{WorkspaceID: "org-refusal", UserID: "admin", IsAdmin: true}
	const dailyCap = 1000
	view, err := srv.accountPoolMgr.CreateAccount(adminCaller, accountpool.CreateAccountRequest{
		Provider:         "groq",
		Label:            "Primary",
		AuthType:         accountpool.AuthTypeOAuth2,
		Scope:            accountpool.ScopeWorkspacePool,
		OAuthAccessToken: "oa-refusal-secret",
		Models:           []string{"llama-3.3-70b"},
		DailyTokenCap:    dailyCap,
	})
	if err != nil {
		t.Fatalf("CreateAccount: %v", err)
	}

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
		strings.NewReader(`{"model":"llama-3.3-70b","max_tokens":1000,"messages":[{"role":"user","content":"hi"}]}`))
	req.Header.Set("Authorization", "Bearer "+key)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusPaymentRequired || !strings.Contains(w.Body.String(), "managed_credits_insufficient") {
		t.Fatalf("expected the pre-dispatch refusal, got %d; body=%s", w.Code, w.Body.String())
	}

	acct := &accountpool.Account{ID: view.ID, WorkspaceID: "org-refusal", Provider: "groq", DailyTokenCap: dailyCap}
	id, ok := srv.accountPoolMgr.Quota().Reserve(acct, 1, 0)
	if !ok {
		t.Fatalf("the refused request must release its reservation, so that the account has headroom under its daily cap again")
	}
	srv.accountPoolMgr.Quota().Release(id)
}

// A 202-accepted async chat request hands its pooled-account reservation to the
// background job, which releases it when it has finished. Jobs that run at the
// same time each have their own, and none keeps the account from another job.
// If queueing fails (SubmitErr error), the HTTP handler must still release it.
func TestChatCompletionAsyncAcceptedHoldsAccountPoolReservationUntilFinished(t *testing.T) {
	srv := newKeyAuthRouteServer(t)

	started := make(chan struct{}, 2)
	releaseUpstream := make(chan struct{})
	release := sync.OnceFunc(func() { close(releaseUpstream) })
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		select {
		case started <- struct{}{}:
		default:
		}
		<-releaseUpstream
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"chatcmpl-async","object":"chat.completion","created":1,"model":"llama-3.3-70b","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15}}`))
	}))
	defer upstream.Close()
	defer release() // also when the test stops early
	orgCache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"groq": {BaseURL: upstream.URL, APIFormat: "openai", Type: "groq"},
	}, false)
	t.Cleanup(orgCache.EvictAll)
	srv.handlers.orgProviderCache = orgCache
	// Authenticate with middleware.KeyAuth (to populate KeyIdentity for workspace
	// account-pool routing) while leaving srv.handlers.keyStore nil so
	// AsyncMiddleware accepts 202 on this branch.
	authKS := srv.keyStore
	_, key := authKS.Create("async-pool-member", "alice", nil, nil, map[string]string{
		"org_id":  "org-async-pool",
		"user_id": "alice",
	})
	srv.handlers.keyStore = nil
	handler := middleware.KeyAuth(authKS, true, nil, "/v1")(http.HandlerFunc(srv.handlers.ChatCompletion))

	srv.asyncWorker.Stop()
	store := async.NewStore()
	worker := async.NewWorker(store, async.WorkerConfig{
		MaxWorkers:       2,
		MaxWorkersPerOrg: 2,
		MaxJobTimeout:    10 * time.Second,
	})
	worker.Start()
	t.Cleanup(worker.Stop)
	srv.handlers.asyncStore = store
	srv.handlers.asyncWorker = worker

	adminCaller := accountpool.Caller{WorkspaceID: "org-async-pool", UserID: "admin", IsAdmin: true}
	const dailyCap = 1000
	view, err := srv.accountPoolMgr.CreateAccount(adminCaller, accountpool.CreateAccountRequest{
		Provider:         "groq",
		Label:            "Primary",
		AuthType:         accountpool.AuthTypeOAuth2,
		Scope:            accountpool.ScopeWorkspacePool,
		OAuthAccessToken: "oa-async-secret",
		Models:           []string{"llama-3.3-70b"},
		DailyTokenCap:    dailyCap,
	})
	if err != nil {
		t.Fatalf("CreateAccount: %v", err)
	}
	fallbackOff := false
	if _, err := srv.accountPoolMgr.UpdatePolicy(adminCaller, accountpool.UpdatePolicyRequest{FallbackToBYOK: &fallbackOff}); err != nil {
		t.Fatalf("UpdatePolicy: %v", err)
	}

	makeReq := func() *http.Request {
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
			strings.NewReader(`{"model":"llama-3.3-70b","max_tokens":1000,"messages":[{"role":"user","content":"hi"}]}`))
		req.Header.Set("Authorization", "Bearer "+key)
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("x-agentcc-async", "true")
		return req
	}

	quota := srv.accountPoolMgr.Quota()

	// 1. Two async requests are accepted with 202 and run at the same time, each with its
	// reservation.
	var jobs []string
	for i := 1; i <= 2; i++ {
		w := httptest.NewRecorder()
		handler.ServeHTTP(w, makeReq())
		if w.Code != http.StatusAccepted {
			t.Fatalf("async request %d = %d, want 202; body=%s", i, w.Code, w.Body.String())
		}
		var accepted struct {
			JobID string `json:"job_id"`
		}
		if err := json.Unmarshal(w.Body.Bytes(), &accepted); err != nil || accepted.JobID == "" {
			t.Fatalf("decode 202 response: err=%v body=%s", err, w.Body.String())
		}
		jobs = append(jobs, accepted.JobID)

		select {
		case <-started:
		case <-time.After(3 * time.Second):
			t.Fatalf("timed out waiting for async job %d to reach upstream", i)
		}
		if got := quota.OpenReservations(view.ID); got != i {
			t.Fatalf("%d open reservations while %d jobs run", got, i)
		}
	}

	// 2. Unblock upstream and wait for both jobs to complete; no reservation stays.
	release()
	deadline := time.Now().Add(3 * time.Second)
	for _, id := range jobs {
		for time.Now().Before(deadline) {
			if snap := store.Get(id); snap != nil && snap.Status == async.StatusCompleted {
				break
			}
			time.Sleep(10 * time.Millisecond)
		}
		if snap := store.Get(id); snap == nil || snap.Status != async.StatusCompleted {
			t.Fatalf("async job did not complete cleanly: %+v", snap)
		}
	}
	for quota.OpenReservations(view.ID) != 0 && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	if got := quota.OpenReservations(view.ID); got != 0 {
		t.Fatalf("%d reservations are open after the jobs have finished", got)
	}

	// 3. If SubmitErr fails (stopped worker), the handler defer must still release the reservation.
	worker.Stop()
	w3 := httptest.NewRecorder()
	handler.ServeHTTP(w3, makeReq())
	if w3.Code != http.StatusServiceUnavailable {
		t.Fatalf("stopped worker submit = %d, want 503; body=%s", w3.Code, w3.Body.String())
	}
	if got := quota.OpenReservations(view.ID); got != 0 {
		t.Fatalf("%d reservations are open after a job that was not accepted", got)
	}
}
