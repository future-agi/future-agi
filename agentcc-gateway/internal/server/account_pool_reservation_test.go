package server

import (
	"encoding/json"
	"math"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/requestview"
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
	h.recordAccountPoolOutcome(rc, nil)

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
	h.recordAccountPoolOutcome(rc, &models.APIError{Status: http.StatusTooManyRequests, UpstreamStatus: http.StatusTooManyRequests, RetryAfterSec: 30})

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
		PassThrough:  requestview.GeminiEmbedContent(embedBody),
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
		"groq": {BaseURL: upstream.URL, APIFormat: "openai", Type: "groq"},
	}, false)
	t.Cleanup(orgCache.EvictAll)
	srv.handlers.orgProviderCache = orgCache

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
		strings.NewReader(`{"model":"llama-3.3-70b","n":2,"max_tokens":1000,"messages":[{"role":"user","content":"hi"}]}`))
	req.Header.Set("Authorization", "Bearer "+key)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusBadRequest || !strings.Contains(w.Body.String(), "unsupported_parameter") {
		t.Fatalf("expected the n > 1 refusal, got %d; body=%s", w.Code, w.Body.String())
	}

	acct := &accountpool.Account{ID: view.ID, WorkspaceID: "org-refusal", Provider: "groq", DailyTokenCap: dailyCap}
	id, ok := srv.accountPoolMgr.Quota().Reserve(acct, 1, 0)
	if !ok {
		t.Fatalf("the refused request must release its reservation so the account has headroom under its daily cap again")
	}
	srv.accountPoolMgr.Quota().Release(id)
}
