package server

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pii"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func newCallerAPITestServer(t *testing.T, upstreamURL string) (*Server, *auth.KeyStore, *tenant.Store) {
	t.Helper()
	return newCallerAPITestServerWith(t, upstreamURL, config.DefaultConfig())
}

// newCallerAPITestServerWith is newCallerAPITestServer on settings of the
// test's own.
func newCallerAPITestServerWith(t *testing.T, upstreamURL string, cfg *config.Config) (*Server, *auth.KeyStore, *tenant.Store) {
	t.Helper()
	cfg.Auth.Enabled = true
	cfg.Admin.Token = "admin-caller-api-token"
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL:   upstreamURL,
		APIKey:    "sk-upstream-test",
		APIFormat: "openai",
		Models:    []string{"gpt-4o", "gpt-4o-mini"},
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	ks := auth.NewKeyStore(cfg.Auth)
	ts := tenant.NewStore()
	engine := pipeline.NewEngine(authplugin.New(ks, true))
	srv := New(cfg, "", registry, engine, ks, nil, nil, nil, testModelDBPtr(), ts, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv, ks, ts
}

func callerAPIReq(t *testing.T, srv *Server, method, path, rawKey string, body any, headers ...string) *httptest.ResponseRecorder {
	t.Helper()
	var buf bytes.Buffer
	if body != nil {
		if s, ok := body.(string); ok {
			buf.WriteString(s)
		} else if err := json.NewEncoder(&buf).Encode(body); err != nil {
			t.Fatalf("encode body: %v", err)
		}
	}
	req := httptest.NewRequest(method, path, &buf)
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if rawKey != "" {
		req.Header.Set("Authorization", "Bearer "+rawKey)
	}
	for i := 0; i+1 < len(headers); i += 2 {
		req.Header.Set(headers[i], headers[i+1])
	}
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	return w
}

func TestGetCallerKeyInfoAndSecurity(t *testing.T) {
	up := startHookUpstream(t, 0)
	srv, ks, ts := newCallerAPITestServer(t, up.URL)

	exp := time.Now().Add(24 * time.Hour).UTC().Truncate(time.Second)
	managedKey, rawManaged := ks.Create("managed-key", "alice", []string{"gpt-4o"}, []string{"openai"}, map[string]string{"org_id": "org-alpha"})
	managedKey.KeyType = "managed"
	managedKey.RateLimitRPM = 60
	managedKey.RateLimitTPM = 100000
	managedKey.ExpiresAt = &exp
	managedKey.AllowedTools = []string{"search_*"}
	managedKey.DeniedTools = []string{"shell_*"}
	managedKey.MCPAllowedTools = []string{"github.*"}
	managedKey.SetBalanceMicros(12_500_000)

	capLimit := 25.0
	hardTrue := true
	ts.Set("org-alpha", &tenant.OrgConfig{
		Budgets: &tenant.BudgetsConfig{
			Enabled:              true,
			AdmissionCapsEnabled: true,
			DefaultPeriod:        "monthly",
			Keys: map[string]*tenant.BudgetLevelConfig{
				managedKey.ID: {Limit: 100.0, Period: "monthly", Hard: &hardTrue, Action: "block"},
			},
			KeyIDs: map[string]*tenant.AdmissionCapConfig{
				managedKey.ID: {Limit: &capLimit, Period: "daily", Hard: &hardTrue, Action: "block"},
			},
		},
	})

	t.Run("unauthenticated returns 401", func(t *testing.T) {
		w := callerAPIReq(t, srv, http.MethodGet, "/v1/key", "", nil)
		if w.Code != http.StatusUnauthorized {
			t.Fatalf("status = %d, want 401; body=%s", w.Code, w.Body.String())
		}
	})

	t.Run("authenticated key returns non-secret metadata credits and caps", func(t *testing.T) {
		w := callerAPIReq(t, srv, http.MethodGet, "/v1/key", rawManaged, nil)
		if w.Code != http.StatusOK {
			t.Fatalf("status = %d, want 200; body=%s", w.Code, w.Body.String())
		}
		if cc := w.Header().Get("Cache-Control"); cc != "no-store" {
			t.Fatalf("Cache-Control = %q, want no-store", cc)
		}
		bodyStr := w.Body.String()
		if strings.Contains(bodyStr, rawManaged) || strings.Contains(bodyStr, managedKey.KeyHash) {
			t.Fatalf("GET /v1/key leaked secret key or key hash: %s", bodyStr)
		}

		var resp struct {
			Object string        `json:"object"`
			Data   callerKeyInfo `json:"data"`
		}
		if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
			t.Fatalf("unmarshal: %v", err)
		}
		if resp.Object != "api_key" || resp.Data.ID != managedKey.ID || resp.Data.Name != "managed-key" {
			t.Fatalf("unexpected key identity: %+v", resp)
		}
		if resp.Data.OrgID != "org-alpha" || !resp.Data.IsManaged || resp.Data.IsExpired {
			t.Fatalf("unexpected org/managed/expired flags: %+v", resp.Data)
		}
		if resp.Data.RateLimits.RPM != 60 || resp.Data.RateLimits.TPM != 100000 {
			t.Fatalf("unexpected rate limits: %+v", resp.Data.RateLimits)
		}
		if resp.Data.Credits == nil || resp.Data.Credits.BalanceUSD != 12.5 || resp.Data.Credits.BalanceMicros != 12_500_000 {
			t.Fatalf("unexpected credits: %+v", resp.Data.Credits)
		}
		if resp.Data.Budget == nil || resp.Data.Budget.LimitUSD != 100.0 || resp.Data.Budget.Period != "monthly" || resp.Data.Budget.Currency != "USD" {
			t.Fatalf("unexpected budget: %+v", resp.Data.Budget)
		}
		if resp.Data.AdmissionCap == nil || resp.Data.AdmissionCap.LimitUSD != 25.0 || resp.Data.AdmissionCap.Period != "daily" {
			t.Fatalf("unexpected admission cap: %+v", resp.Data.AdmissionCap)
		}
		if len(resp.Data.AllowedModels) != 1 || resp.Data.AllowedModels[0] != "gpt-4o" {
			t.Fatalf("unexpected allowed_models: %+v", resp.Data.AllowedModels)
		}
		if len(resp.Data.MCPAllowedTools) != 1 || resp.Data.MCPAllowedTools[0] != "github.*" {
			t.Fatalf("unexpected mcp_allowed_tools: %+v", resp.Data.MCPAllowedTools)
		}
	})

	t.Run("revoked key cannot inspect itself", func(t *testing.T) {
		k, rawRevoke := ks.Create("temp-key", "bob", nil, nil, map[string]string{"org_id": "org-alpha"})
		ks.Revoke(k.ID)
		w := callerAPIReq(t, srv, http.MethodGet, "/v1/key", rawRevoke, nil)
		if w.Code != http.StatusUnauthorized {
			t.Fatalf("revoked key status = %d, want 401", w.Code)
		}
	})

	t.Run("GET /v1/key stays exempt from capAdmissionGuard even when daily cap is 0", func(t *testing.T) {
		zeroCap := 0.0
		cappedKey, rawCapped := ks.Create("capped-key", "carol", nil, nil, map[string]string{"org_id": "org-capped"})
		ts.Set("org-capped", &tenant.OrgConfig{
			Budgets: &tenant.BudgetsConfig{
				AdmissionCapsEnabled: true,
				KeyIDs: map[string]*tenant.AdmissionCapConfig{
					cappedKey.ID: {Limit: &zeroCap, Period: "daily", Hard: &hardTrue},
				},
			},
		})
		w := callerAPIReq(t, srv, http.MethodGet, "/v1/key", rawCapped, nil)
		if w.Code != http.StatusOK {
			t.Fatalf("capped key GET /v1/key status = %d, want 200; body=%s", w.Code, w.Body.String())
		}
	})
}

func TestCallerBatchesLifecycleAndIsolation(t *testing.T) {
	up := startHookUpstream(t, 0)
	srv, ks, _ := newCallerAPITestServer(t, up.URL)

	keyA1, rawA1 := ks.Create("orgA-key1", "alice", nil, nil, map[string]string{"org_id": "org-a"})
	keyA1.KeyType = "internal"
	keyA2, rawA2 := ks.Create("orgA-key2", "bob", nil, nil, map[string]string{"org_id": "org-a"})
	keyA2.KeyType = "internal"
	keyB1, rawB1 := ks.Create("orgB-key1", "carol", nil, nil, map[string]string{"org_id": "org-b"})
	keyB1.KeyType = "internal"

	submitBody := map[string]any{
		"max_concurrency": 2,
		"requests": []map[string]any{
			{"model": "gpt-4o", "messages": []map[string]string{{"role": "user", "content": "one"}}},
			{"model": "gpt-4o", "messages": []map[string]string{{"role": "user", "content": "two"}}},
		},
	}

	t.Run("unauthenticated POST /v1/batches returns 401", func(t *testing.T) {
		w := callerAPIReq(t, srv, http.MethodPost, "/v1/batches", "", submitBody)
		if w.Code != http.StatusUnauthorized {
			t.Fatalf("status = %d, want 401", w.Code)
		}
	})

	t.Run("max-charge header refused on POST /v1/batches", func(t *testing.T) {
		w := callerAPIReq(t, srv, http.MethodPost, "/v1/batches", rawA1, submitBody, "x-agentcc-max-charge", "0.10")
		if w.Code != http.StatusPaymentRequired {
			t.Fatalf("status = %d, want 402; body=%s", w.Code, w.Body.String())
		}
	})

	wSub := callerAPIReq(t, srv, http.MethodPost, "/v1/batches", rawA1, submitBody)
	if wSub.Code != http.StatusAccepted {
		t.Fatalf("submit status = %d, want 202; body=%s", wSub.Code, wSub.Body.String())
	}
	var subResp struct {
		Object  string `json:"object"`
		ID      string `json:"id"`
		BatchID string `json:"batch_id"`
		OrgID   string `json:"org_id"`
		KeyID   string `json:"key_id"`
		Total   int    `json:"total"`
	}
	if err := json.Unmarshal(wSub.Body.Bytes(), &subResp); err != nil {
		t.Fatalf("decode submit: %v", err)
	}
	if subResp.Object != "batch" || subResp.ID == "" || subResp.ID != subResp.BatchID || subResp.OrgID != "org-a" || subResp.KeyID != keyA1.ID || subResp.Total != 2 {
		t.Fatalf("unexpected submit resp: %+v", subResp)
	}

	// Poll until completed.
	deadline := time.Now().Add(5 * time.Second)
	var finalBody map[string]any
	for time.Now().Before(deadline) {
		wGet := callerAPIReq(t, srv, http.MethodGet, "/v1/batches/"+subResp.ID, rawA1, nil)
		if wGet.Code != http.StatusOK {
			t.Fatalf("get own batch status = %d, want 200; body=%s", wGet.Code, wGet.Body.String())
		}
		if err := json.Unmarshal(wGet.Body.Bytes(), &finalBody); err != nil {
			t.Fatalf("decode get: %v", err)
		}
		if finalBody["status"] == "completed" {
			break
		}
		time.Sleep(15 * time.Millisecond)
	}
	if finalBody["status"] != "completed" {
		t.Fatalf("batch did not complete; last=%+v", finalBody)
	}
	results, _ := finalBody["results"].([]any)
	if len(results) != 2 {
		t.Fatalf("expected 2 results, got %d", len(results))
	}
	for i, rawItem := range results {
		item, _ := rawItem.(map[string]any)
		if item["status"] != "success" {
			t.Fatalf("item %d status = %v, want success (%+v)", i, item["status"], item)
		}
	}

	// Own key sees batch in GET /v1/batches.
	wListOwn := callerAPIReq(t, srv, http.MethodGet, "/v1/batches", rawA1, nil)
	if wListOwn.Code != http.StatusOK || !strings.Contains(wListOwn.Body.String(), subResp.ID) {
		t.Fatalf("own list = %d %s, want %s", wListOwn.Code, wListOwn.Body.String(), subResp.ID)
	}

	// Same-org different key AND different-org key MUST NOT see, get, or cancel keyA1's batch.
	for name, otherKey := range map[string]string{"same-org-other-key": rawA2, "other-org-key": rawB1} {
		t.Run("isolation "+name, func(t *testing.T) {
			wList := callerAPIReq(t, srv, http.MethodGet, "/v1/batches", otherKey, nil)
			if wList.Code != http.StatusOK {
				t.Fatalf("list status = %d, want 200", wList.Code)
			}
			if strings.Contains(wList.Body.String(), subResp.ID) {
				t.Fatalf("%s list leaked another key's batch: %s", name, wList.Body.String())
			}
			wGet := callerAPIReq(t, srv, http.MethodGet, "/v1/batches/"+subResp.ID, otherKey, nil)
			if wGet.Code != http.StatusNotFound {
				t.Fatalf("%s get status = %d, want 404", name, wGet.Code)
			}
			wCancel := callerAPIReq(t, srv, http.MethodPost, "/v1/batches/"+subResp.ID+"/cancel", otherKey, nil)
			if wCancel.Code != http.StatusNotFound {
				t.Fatalf("%s cancel status = %d, want 404", name, wCancel.Code)
			}
		})
	}
}

func TestCallerBatchStopsQueuedItemsOnMidBatchKeyRevocation(t *testing.T) {
	firstStarted := make(chan struct{}, 1)
	releaseFirst := make(chan struct{})
	var mu sync.Mutex
	var hits int

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			w.WriteHeader(http.StatusOK)
			return
		}
		mu.Lock()
		hits++
		n := hits
		mu.Unlock()
		if n == 1 {
			select {
			case firstStarted <- struct{}{}:
			default:
			}
			<-releaseFirst
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(&models.ChatCompletionResponse{
			ID:     "chatcmpl-batch-rev",
			Object: "chat.completion",
			Model:  "gpt-4o",
			Choices: []models.Choice{{
				Index:        0,
				Message:      models.Message{Role: "assistant", Content: json.RawMessage(`"ok"`)},
				FinishReason: "stop",
			}},
		})
	}))
	defer upstream.Close()

	srv, ks, _ := newCallerAPITestServer(t, upstream.URL)
	key, rawKey := ks.Create("revokable-key", "alice", nil, nil, map[string]string{"org_id": "org-rev"})
	key.KeyType = "internal"
	otherKey, rawSameOrgOther := ks.Create("other-key", "bob", nil, nil, map[string]string{"org_id": "org-rev"})
	otherKey.KeyType = "internal"

	submitBody := map[string]any{
		"max_concurrency": 1,
		"requests": []map[string]any{
			{"model": "gpt-4o", "messages": []map[string]string{{"role": "user", "content": "item 1"}}},
			{"model": "gpt-4o", "messages": []map[string]string{{"role": "user", "content": "item 2"}}},
			{"model": "gpt-4o", "messages": []map[string]string{{"role": "user", "content": "item 3"}}},
		},
	}
	wSub := callerAPIReq(t, srv, http.MethodPost, "/v1/batches", rawKey, submitBody)
	if wSub.Code != http.StatusAccepted {
		t.Fatalf("submit status = %d, want 202; body=%s", wSub.Code, wSub.Body.String())
	}
	var sub struct {
		ID string `json:"id"`
	}
	if err := json.Unmarshal(wSub.Body.Bytes(), &sub); err != nil {
		t.Fatalf("decode submit: %v", err)
	}

	// Wait until item 1 is in flight, verify another key in same org cannot cancel it, then revoke owner key.
	select {
	case <-firstStarted:
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for first batch item to start")
	}

	wCrossCancel := callerAPIReq(t, srv, http.MethodPost, "/v1/batches/"+sub.ID+"/cancel", rawSameOrgOther, nil)
	if wCrossCancel.Code != http.StatusNotFound {
		t.Fatalf("same-org other key cancel = %d, want 404", wCrossCancel.Code)
	}

	// Revoke key while item 1 is still running; queued items 2 and 3 must not hit upstream.
	ks.Revoke(key.ID)
	close(releaseFirst)

	deadline := time.Now().Add(5 * time.Second)
	var finalStatus string
	var finalErrCode string
	for time.Now().Before(deadline) {
		b, err := srv.batchProcessor.GetFor(sub.ID, "org-rev")
		if err != nil {
			t.Fatalf("GetFor: %v", err)
		}
		snap := b.Snapshot()
		if snap.Status != "processing" {
			finalStatus = snap.Status
			finalErrCode = snap.ErrorCode
			break
		}
		time.Sleep(15 * time.Millisecond)
	}
	if finalStatus != "cancelled" || finalErrCode != "key_revoked" {
		t.Fatalf("post-revocation batch = (%q, %q), want (cancelled, key_revoked)", finalStatus, finalErrCode)
	}
	mu.Lock()
	gotHits := hits
	mu.Unlock()
	if gotHits != 1 {
		t.Fatalf("upstream received %d calls after mid-batch revocation, want 1", gotHits)
	}

	// Confirm cancelled status via admin route and that revoked key can no longer poll /v1/batches.
	wRevokedPoll := callerAPIReq(t, srv, http.MethodGet, "/v1/batches/"+sub.ID, rawKey, nil)
	if wRevokedPoll.Code != http.StatusUnauthorized {
		t.Fatalf("revoked key poll = %d, want 401", wRevokedPoll.Code)
	}
	_ = context.Background()
}

func TestCallerBatchGuardrailBlocksDisallowedText(t *testing.T) {
	calls := &upstreamCalls{}
	upstream := startLeakUpstreamWith(t, calls.record)
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Guardrails = config.GuardrailsConfig{
		Enabled:        true,
		DefaultTimeout: 2 * time.Second,
		Rules: []config.GuardrailRuleConfig{
			{Name: requestCheck, Stage: "pre", Mode: "sync", Action: "block", Threshold: 0.5},
		},
	}
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL:   upstream.URL,
		APIKey:    "sk-upstream-test",
		APIFormat: "openai",
		Models:    []string{"gpt-4o"},
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	ks := auth.NewKeyStore(cfg.Auth)
	key, rawKey := ks.Create("gr-batch-key", "alice", nil, nil, map[string]string{"org_id": "org-gr"})
	key.KeyType = "internal"
	grRegistry := map[string]guardrails.Guardrail{requestCheck: pii.New(nil)}
	grEngine := guardrails.NewEngine(cfg.Guardrails, grRegistry)
	policies := policy.NewStore()
	engine := pipeline.NewEngine(authplugin.New(ks, true), guardrails.NewPlugin(grEngine, grRegistry, nil, policies, nil))
	srv := New(cfg, "", registry, engine, ks, grEngine, policies, nil, testModelDBPtr(), tenant.NewStore(), nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)

	submitBody := map[string]any{
		"requests": []map[string]any{
			{"model": "gpt-4o", "messages": []map[string]string{{"role": "user", "content": "my email is alice@example.com"}}},
		},
	}
	wSub := callerAPIReq(t, srv, http.MethodPost, "/v1/batches", rawKey, submitBody)
	if wSub.Code != http.StatusAccepted {
		t.Fatalf("submit status = %d, want 202; body=%s", wSub.Code, wSub.Body.String())
	}
	var sub struct {
		ID string `json:"id"`
	}
	if err := json.Unmarshal(wSub.Body.Bytes(), &sub); err != nil {
		t.Fatalf("decode submit: %v", err)
	}

	deadline := time.Now().Add(5 * time.Second)
	var finalBody map[string]any
	for time.Now().Before(deadline) {
		wGet := callerAPIReq(t, srv, http.MethodGet, "/v1/batches/"+sub.ID, rawKey, nil)
		if wGet.Code != http.StatusOK {
			t.Fatalf("get status = %d, want 200", wGet.Code)
		}
		if err := json.Unmarshal(wGet.Body.Bytes(), &finalBody); err != nil {
			t.Fatalf("decode get: %v", err)
		}
		if finalBody["status"] == "completed" || finalBody["status"] == "failed" {
			break
		}
		time.Sleep(15 * time.Millisecond)
	}
	if finalBody["status"] != "completed" && finalBody["status"] != "failed" {
		t.Fatalf("batch did not finish: %+v", finalBody)
	}
	if calls.count() != 0 {
		t.Fatalf("upstream called %d times despite guardrail block, want 0", calls.count())
	}
	results, _ := finalBody["results"].([]any)
	if len(results) != 1 {
		t.Fatalf("expected 1 result, got %d", len(results))
	}
	item, _ := results[0].(map[string]any)
	if item["status"] != "error" {
		t.Fatalf("blocked batch item status = %v, want error (%+v)", item["status"], item)
	}
}

func TestCallerKeyReportsSharedCreditBalance(t *testing.T) {
	up := startHookUpstream(t, 0)
	srv, ks, _ := newCallerAPITestServer(t, up.URL)
	managedKey, rawManaged := ks.Create("shared-balance-key", "alice", nil, nil, nil)
	managedKey.KeyType = "managed"
	managedKey.SetBalanceMicros(auth.USDToMicros(1.0))

	store := newFakeSharedKeyCreditStore()
	store.balances[managedKey.ID] = auth.USDToMicros(0.40)
	srv.SetKeyCreditStore(store)

	getKey := func() *httptest.ResponseRecorder {
		return callerAPIReq(t, srv, http.MethodGet, "/v1/key", rawManaged, nil)
	}
	localBefore := managedKey.BalanceMicros()
	sharedBefore := store.balances[managedKey.ID]

	w := getKey()
	if w.Code != http.StatusOK {
		t.Fatalf("shared balance status = %d, body = %s", w.Code, w.Body.String())
	}
	var resp struct {
		Data callerKeyInfo `json:"data"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("decode shared balance response: %v", err)
	}
	if resp.Data.Credits == nil || resp.Data.Credits.BalanceUSD != 0.40 || resp.Data.Credits.BalanceMicros != auth.USDToMicros(0.40) {
		t.Fatalf("unexpected credits: %+v", resp.Data.Credits)
	}
	if got := managedKey.BalanceMicros(); got != localBefore {
		t.Fatalf("local balance changed: got %d, want %d", got, localBefore)
	}
	if got := store.balances[managedKey.ID]; got != sharedBefore {
		t.Fatalf("shared balance changed: got %d, want %d", got, sharedBefore)
	}

	for _, tc := range []struct {
		name        string
		unavailable bool
		remove      bool
	}{
		{name: "store unavailable", unavailable: true},
		{name: "balance absent", remove: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			store.unavailable = tc.unavailable
			if tc.remove {
				delete(store.balances, managedKey.ID)
			}
			w := getKey()
			if w.Code != http.StatusOK {
				t.Fatalf("status = %d, body = %s", w.Code, w.Body.String())
			}
			var body struct {
				Data map[string]any `json:"data"`
			}
			if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
				t.Fatalf("decode response: %v", err)
			}
			if _, ok := body.Data["credits"]; ok {
				t.Fatalf("response contains credits: %s", w.Body.String())
			}
			if got := managedKey.BalanceMicros(); got != localBefore {
				t.Fatalf("local balance changed: got %d, want %d", got, localBefore)
			}
		})
		store.unavailable = false
		if tc.remove {
			store.balances[managedKey.ID] = sharedBefore
		}
	}
}
