package server

import (
	"context"
	"encoding/json"
	"math"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/async"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/requestview"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tokenizer"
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

func TestAccountPoolQuota_ReservationEstimateFromRequest(t *testing.T) {
	h := &Handlers{}
	maxTokens := 256
	rc := &models.RequestContext{Request: &models.ChatCompletionRequest{MaxTokens: &maxTokens}}
	tokens, _ := h.estimateAccountPoolReservation(rc, "gemini-2.5-flash")
	if tokens < int64(maxTokens) {
		t.Fatalf("estimate %d must include max_tokens %d", tokens, maxTokens)
	}
	if tokens, usd := h.estimateAccountPoolReservation(&models.RequestContext{}, "x"); tokens != 0 || usd != 0 {
		t.Fatalf("no request body means a zero estimate, got %d/%v", tokens, usd)
	}
}

func TestAccountPoolQuota_ReservationEstimateGenAIWithMaxOutputTokens(t *testing.T) {
	const model = "gemini-2.5-flash"
	dbPtr, db := newReservationModelDB(model, 8192, 1e-6, 4e-6)
	h := &Handlers{modelDB: dbPtr}

	body := []byte(`{
		"systemInstruction": {"parts": [{"text": "You are concise."}]},
		"contents": [{"role": "user", "parts": [{"text": "Explain atomic quota reservations in detail."}]}],
		"generationConfig": {"maxOutputTokens": 512}
	}`)
	rc := &models.RequestContext{
		EndpointType: "genai_generate",
		PassThrough:  requestview.Gemini(body, model, false),
	}

	gotTokens, gotUSD := h.estimateAccountPoolReservation(rc, model)
	wantPrompt := tokenizer.EstimateTokens([]models.Message{
		{Role: "system", Content: json.RawMessage(`"You are concise."`)},
		{Role: "user", Content: json.RawMessage(`"Explain atomic quota reservations in detail."`)},
	})
	wantTokens := int64(wantPrompt + 512)
	wantUSD, _ := db.CalculateCost(model, wantPrompt, 512, modeldb.CostOptions{})

	if gotTokens != wantTokens {
		t.Fatalf("GenAI estimate with maxOutputTokens = %d, want %d (prompt=%d, out=512)", gotTokens, wantTokens, wantPrompt)
	}
	if gotUSD != wantUSD || gotUSD <= 0 {
		t.Fatalf("GenAI USD estimate = %v, want %v (> 0)", gotUSD, wantUSD)
	}
}

func TestAccountPoolQuota_ReservationEstimateGenAIWithoutMaxOutputTokensUsesModelCap(t *testing.T) {
	const model = "gemini-2.5-flash"
	const modelCap = 8192
	dbPtr, db := newReservationModelDB(model, modelCap, 1e-6, 4e-6)
	h := &Handlers{modelDB: dbPtr}

	cases := []struct {
		name string
		body string
	}{
		{
			name: "omitted",
			body: `{"contents":[{"role":"user","parts":[{"text":"Summarize the deployment architecture."}]}]}`,
		},
		{
			name: "zero",
			body: `{"contents":[{"role":"user","parts":[{"text":"Summarize the deployment architecture."}]}],"generationConfig":{"maxOutputTokens":0}}`,
		},
		{
			name: "negative",
			body: `{"contents":[{"role":"user","parts":[{"text":"Summarize the deployment architecture."}]}],"generationConfig":{"maxOutputTokens":-50}}`,
		},
	}

	wantPrompt := tokenizer.EstimateTokens([]models.Message{
		{Role: "user", Content: json.RawMessage(`"Summarize the deployment architecture."`)},
	})
	wantTokens := int64(wantPrompt + modelCap)
	wantUSD, _ := db.CalculateCost(model, wantPrompt, modelCap, modeldb.CostOptions{})

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			rc := &models.RequestContext{
				EndpointType: "genai_generate",
				PassThrough:  requestview.Gemini([]byte(tc.body), model, false),
			}
			gotTokens, gotUSD := h.estimateAccountPoolReservation(rc, model)
			if gotTokens != wantTokens {
				t.Fatalf("GenAI estimate (%s) = %d, want %d (prompt=%d, cap=%d)", tc.name, gotTokens, wantTokens, wantPrompt, modelCap)
			}
			if gotUSD != wantUSD || gotUSD <= 0 {
				t.Fatalf("GenAI USD (%s) = %v, want %v", tc.name, gotUSD, wantUSD)
			}
		})
	}
}

func TestAccountPoolQuota_ReservationEstimateChatWithoutMaxTokensUsesModelCap(t *testing.T) {
	const model = "gpt-4o"
	const modelCap = 16384
	dbPtr, db := newReservationModelDB(model, modelCap, 2.5e-6, 10e-6)
	h := &Handlers{modelDB: dbPtr}

	msgs := []models.Message{{Role: "user", Content: json.RawMessage(`"Write a short summary of rate limiting."`)}}
	wantPrompt := tokenizer.EstimateTokens(msgs)
	wantTokens := int64(wantPrompt + modelCap)
	wantUSD, _ := db.CalculateCost(model, wantPrompt, modelCap, modeldb.CostOptions{})

	zero := 0
	neg := -10
	for _, tc := range []struct {
		name      string
		maxTokens *int
	}{
		{name: "omitted", maxTokens: nil},
		{name: "zero", maxTokens: &zero},
		{name: "negative", maxTokens: &neg},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := &models.RequestContext{
				Request: &models.ChatCompletionRequest{
					Model:     model,
					Messages:  msgs,
					MaxTokens: tc.maxTokens,
				},
			}
			gotTokens, gotUSD := h.estimateAccountPoolReservation(rc, model)
			if gotTokens != wantTokens {
				t.Fatalf("chat estimate (%s) = %d, want %d (prompt=%d, cap=%d)", tc.name, gotTokens, wantTokens, wantPrompt, modelCap)
			}
			if gotUSD != wantUSD || gotUSD <= 0 {
				t.Fatalf("chat USD (%s) = %v, want %v", tc.name, gotUSD, wantUSD)
			}
		})
	}
}

func TestAccountPoolQuota_ReservationEstimateChatWithMaxTokensUnchanged(t *testing.T) {
	const model = "gpt-4o"
	dbPtr, db := newReservationModelDB(model, 16384, 2.5e-6, 10e-6)
	h := &Handlers{modelDB: dbPtr}

	msgs := []models.Message{{Role: "user", Content: json.RawMessage(`"Hello world"`)}}
	maxTok := 256
	rc := &models.RequestContext{
		Request: &models.ChatCompletionRequest{
			Model:     model,
			Messages:  msgs,
			MaxTokens: &maxTok,
		},
	}
	wantPrompt := tokenizer.EstimateTokens(msgs)
	wantTokens := int64(wantPrompt + maxTok)
	wantUSD, _ := db.CalculateCost(model, wantPrompt, maxTok, modeldb.CostOptions{})

	gotTokens, gotUSD := h.estimateAccountPoolReservation(rc, model)
	if gotTokens != wantTokens {
		t.Fatalf("chat estimate with max_tokens = %d, want %d", gotTokens, wantTokens)
	}
	if gotUSD != wantUSD || gotUSD <= 0 {
		t.Fatalf("chat USD with max_tokens = %v, want %v", gotUSD, wantUSD)
	}
}

// Without max_tokens the reserved output is the model's cap, at most the gateway's default hold.
func TestAccountPoolQuota_ReservationEstimateWithoutMaxTokensIsBoundedByDefaultHold(t *testing.T) {
	const model = "gpt-5.3-codex"
	defaultHold := config.DefaultConfig().Managed.ReserveDefaultOutputTokens
	msgs := []models.Message{{Role: "user", Content: json.RawMessage(`"Write a short summary of rate limiting."`)}}
	wantPrompt := tokenizer.EstimateTokens(msgs)

	for _, tc := range []struct {
		name     string
		modelCap int
		wantOut  int
	}{
		{name: "model cap above the default hold", modelCap: 128000, wantOut: defaultHold},
		{name: "model cap below the default hold", modelCap: 1024, wantOut: 1024},
		{name: "model cap unknown", modelCap: 0, wantOut: defaultHold},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dbPtr, db := newReservationModelDB(model, tc.modelCap, 1.75e-6, 14e-6)
			h := &Handlers{modelDB: dbPtr, reserveDefaultOutputTokens: defaultHold}
			rc := &models.RequestContext{Request: &models.ChatCompletionRequest{Model: model, Messages: msgs}}
			gotTokens, gotUSD := h.estimateAccountPoolReservation(rc, model)
			if want := int64(wantPrompt + tc.wantOut); gotTokens != want {
				t.Fatalf("estimate = %d, want %d (prompt=%d, out=%d)", gotTokens, want, wantPrompt, tc.wantOut)
			}
			wantUSD, _ := db.CalculateCost(model, wantPrompt, tc.wantOut, modeldb.CostOptions{})
			if gotUSD != wantUSD || gotUSD <= 0 {
				t.Fatalf("USD estimate = %v, want %v (> 0)", gotUSD, wantUSD)
			}
		})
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

func TestAccountPoolQuota_ReservationEstimateNoOverflowAndNoOutputActions(t *testing.T) {
	const model = "gemini-2.5-flash"
	dbPtr, _ := newReservationModelDB(model, 8192, 1e-6, 4e-6)
	h := &Handlers{modelDB: dbPtr}

	huge := math.MaxInt
	rcOverflow := &models.RequestContext{
		Request: &models.ChatCompletionRequest{
			Model:     model,
			Messages:  []models.Message{{Role: "user", Content: json.RawMessage(`"overflow guard check"`)}},
			MaxTokens: &huge,
		},
	}
	gotOverflow, _ := h.estimateAccountPoolReservation(rcOverflow, model)
	if gotOverflow < 0 || gotOverflow != math.MaxInt64 {
		t.Fatalf("overflow estimate = %d, want math.MaxInt64 (non-negative)", gotOverflow)
	}

	embedBody := []byte(`{"content":{"parts":[{"text":"embed this sentence"}]}}`)
	rcEmbed := &models.RequestContext{
		EndpointType: "genai_embed",
		PassThrough:  requestview.GeminiEmbedContent(embedBody, model),
	}
	gotEmbed, _ := h.estimateAccountPoolReservation(rcEmbed, model)
	if gotEmbed <= 0 || gotEmbed >= 8192 {
		t.Fatalf("embed estimate = %d, want > 0 and without output cap 8192", gotEmbed)
	}
}

// A chat request refused after a pooled account was selected must not keep the
// quota it reserved: the reservation would otherwise pin the account's caps until it expires.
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

	acct := &accountpool.Account{ID: view.ID, WorkspaceID: "org-refusal", Provider: "github-models", DailyTokenCap: dailyCap}
	id, ok := srv.accountPoolMgr.Quota().Reserve(acct, 1, 0)
	if !ok {
		t.Fatalf("the refused request must release its reservation so the account has headroom under its daily cap again")
	}
	srv.accountPoolMgr.Quota().Release(id)
}

// A 202-accepted async chat request must transfer its pooled-account quota
// reservation to the background job so concurrent requests cannot exceed the
// account's cap while the job runs, and must release the hold once the job finishes.
// If queueing fails (SubmitErr error), the HTTP handler must still release the hold.
func TestChatCompletionAsyncAcceptedHoldsAccountPoolReservationUntilFinished(t *testing.T) {
	srv := newKeyAuthRouteServer(t)

	started := make(chan struct{}, 2)
	releaseUpstream := make(chan struct{})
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

	// 1. First async request is accepted with 202 and starts executing upstream.
	w1 := httptest.NewRecorder()
	handler.ServeHTTP(w1, makeReq())
	if w1.Code != http.StatusAccepted {
		t.Fatalf("first async request = %d, want 202; body=%s", w1.Code, w1.Body.String())
	}
	var accepted struct {
		JobID string `json:"job_id"`
	}
	if err := json.Unmarshal(w1.Body.Bytes(), &accepted); err != nil || accepted.JobID == "" {
		t.Fatalf("decode 202 response: err=%v body=%s", err, w1.Body.String())
	}

	select {
	case <-started:
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for async job to reach upstream")
	}

	// 2. While job 1 is still running, its reservation must block an excess concurrent request.
	w2 := httptest.NewRecorder()
	handler.ServeHTTP(w2, makeReq())
	if w2.Code != http.StatusTooManyRequests || !strings.Contains(w2.Body.String(), "account_pool_exhausted") {
		t.Fatalf("concurrent request past pool cap = %d, want 429 account_pool_exhausted; body=%s", w2.Code, w2.Body.String())
	}

	// 3. Unblock upstream and wait for the job to complete; reservation must be released.
	close(releaseUpstream)
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		if snap := store.Get(accepted.JobID); snap != nil && snap.Status == async.StatusCompleted {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}
	snap := store.Get(accepted.JobID)
	if snap == nil || snap.Status != async.StatusCompleted {
		t.Fatalf("async job did not complete cleanly: %+v", snap)
	}

	acct := &accountpool.Account{ID: view.ID, WorkspaceID: "org-async-pool", Provider: "groq", DailyTokenCap: dailyCap}
	resvID, ok := srv.accountPoolMgr.Quota().Reserve(acct, 1, 0)
	if !ok {
		t.Fatalf("reservation must be released after async job completes so account has headroom again")
	}
	srv.accountPoolMgr.Quota().Release(resvID)

	// 4. If SubmitErr fails (stopped worker), the handler defer must still release the reservation.
	worker.Stop()
	w3 := httptest.NewRecorder()
	handler.ServeHTTP(w3, makeReq())
	if w3.Code != http.StatusServiceUnavailable {
		t.Fatalf("stopped worker submit = %d, want 503; body=%s", w3.Code, w3.Body.String())
	}
	resvID2, ok := srv.accountPoolMgr.Quota().Reserve(acct, 1, 0)
	if !ok {
		t.Fatalf("failed async submission must release its reservation immediately")
	}
	srv.accountPoolMgr.Quota().Release(resvID2)
}
