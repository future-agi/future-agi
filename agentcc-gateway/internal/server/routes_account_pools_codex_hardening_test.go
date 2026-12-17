package server

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestAccountPoolSecondUserKeyNeverSelectsOwnersCodexAccount(t *testing.T) {
	srv := newKeyAuthRouteServer(t)

	_, aliceKey := srv.keyStore.Create("alice-codex", "alice", nil, nil, map[string]string{
		"org_id":  "org-codex-iso",
		"user_id": "alice",
	})
	_, bobKey := srv.keyStore.Create("bob-codex", "bob", nil, nil, map[string]string{
		"org_id":  "org-codex-iso",
		"user_id": "bob",
	})
	if aliceKey == "" || bobKey == "" {
		t.Fatalf("failed to mint alice/bob API keys")
	}

	captureKeyAuthCtx := func(apiKey string) context.Context {
		var captured context.Context
		gate := middleware.KeyAuth(srv.keyStore, true, nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			captured = r.Context()
			w.WriteHeader(http.StatusOK)
		}))
		r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
		r.Header.Set("Authorization", "Bearer "+apiKey)
		rec := httptest.NewRecorder()
		gate.ServeHTTP(rec, r)
		if rec.Code != http.StatusOK || captured == nil {
			t.Fatalf("KeyAuth capture failed: status=%d", rec.Code)
		}
		return captured
	}

	// Workspace-scoped Codex creation is rejected with HTTP 400 on POST /v1/account-pools.
	wsReq := httptest.NewRequest(http.MethodPost, "/v1/account-pools", bytes.NewBufferString(`{
		"provider":"openai-codex","label":"Blocked Team Codex","auth_type":"oauth",
		"scope":"workspace_pool","oauth_access_token":"oa-blocked-codex-1234","models":["gpt-5.3-codex"]
	}`))
	wsReq.Header.Set("Authorization", "Bearer "+aliceKey)
	wsRec := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(wsRec, wsReq)
	if wsRec.Code != http.StatusBadRequest {
		t.Fatalf("workspace_pool codex POST = %d %s, want 400", wsRec.Code, wsRec.Body.String())
	}

	// Alice connects her own personal Codex account.
	createReq := httptest.NewRequest(http.MethodPost, "/v1/account-pools", bytes.NewBufferString(`{
		"provider":"openai","oauth_provider":"openai-codex","label":"Alice Personal Codex",
		"auth_type":"oauth2","scope":"personal","oauth_access_token":"oa-alice-codex-secret-1234",
		"models":["gpt-5.3-codex"]
	}`))
	createReq.Header.Set("Authorization", "Bearer "+aliceKey)
	createRec := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(createRec, createReq)
	if createRec.Code != http.StatusOK {
		t.Fatalf("alice personal codex POST = %d %s", createRec.Code, createRec.Body.String())
	}

	aliceCtx := captureKeyAuthCtx(aliceKey)
	bobCtx := captureKeyAuthCtx(bobKey)

	// Bob's HTTP GET /v1/account-pools must not see Alice's Codex account.
	bobListReq := httptest.NewRequest(http.MethodGet, "/v1/account-pools", nil)
	bobListReq.Header.Set("Authorization", "Bearer "+bobKey)
	bobListRec := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(bobListRec, bobListReq)
	if bobListRec.Code != http.StatusOK {
		t.Fatalf("bob GET /v1/account-pools = %d %s", bobListRec.Code, bobListRec.Body.String())
	}
	var bobList struct {
		Accounts []accountpool.AccountView `json:"accounts"`
	}
	if err := json.Unmarshal(bobListRec.Body.Bytes(), &bobList); err != nil {
		t.Fatalf("decode list: %v", err)
	}
	if len(bobList.Accounts) != 0 {
		t.Fatalf("bob saw Alice's Codex account in list: %+v", bobList.Accounts)
	}

	// Default off: even Alice's key cannot select Codex when AGENTCC_CODEX_SUBSCRIPTION_ENABLED is unset.
	if p, _, ok := srv.handlers.resolveAccountPoolProvider(aliceCtx, &models.RequestContext{}, "org-codex-iso", "gpt-5.3-codex"); ok || p != nil {
		t.Fatalf("Alice selected Codex provider while switch is disabled")
	}

	// Enabled: Alice's key selects her Codex upstream provider; Bob's key NEVER selects Alice's Codex account.
	t.Setenv("AGENTCC_CODEX_SUBSCRIPTION_ENABLED", "true")
	if p, _, ok := srv.handlers.resolveAccountPoolProvider(bobCtx, &models.RequestContext{}, "org-codex-iso", "gpt-5.3-codex"); ok || p != nil {
		t.Fatalf("Bob's API key selected Alice's Codex account!")
	}
	// Bob with spoofed metadata user_id=alice still must NEVER select Alice's Codex account.
	spoofRC := &models.RequestContext{Metadata: map[string]string{"user_id": "alice"}}
	if p, _, ok := srv.handlers.resolveAccountPoolProvider(bobCtx, spoofRC, "org-codex-iso", "gpt-5.3-codex"); ok || p != nil {
		t.Fatalf("Bob with spoofed user_id resolved Alice's Codex account!")
	}

	// Also verify Bob's key on POST /v1/account-pools/test returns 409 no_eligible_account.
	bobTestReq := httptest.NewRequest(http.MethodPost, "/v1/account-pools/test", strings.NewReader(`{"model":"gpt-5.3-codex","prompt":"ping"}`))
	bobTestReq.Header.Set("Authorization", "Bearer "+bobKey)
	bobTestReq.Header.Set("Content-Type", "application/json")
	bobTestRec := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(bobTestRec, bobTestReq)
	if bobTestRec.Code != http.StatusConflict || !strings.Contains(bobTestRec.Body.String(), "no_eligible_account") {
		t.Fatalf("bob /test = %d %s, want 409 no_eligible_account", bobTestRec.Code, bobTestRec.Body.String())
	}

	// Alice's own API key resolves her CodexUpstreamProvider when enabled.
	aliceProv, _, aliceOK := srv.handlers.resolveAccountPoolProvider(aliceCtx, &models.RequestContext{}, "org-codex-iso", "gpt-5.3-codex")
	if !aliceOK || aliceProv == nil {
		t.Fatalf("Alice failed to resolve her own Codex provider when enabled")
	}
	if _, isCodex := aliceProv.(*accountpool.CodexUpstreamProvider); !isCodex {
		t.Fatalf("expected *accountpool.CodexUpstreamProvider, got %T", aliceProv)
	}
}
