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
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestAccountPoolRoutesAuthAndLifecycle(t *testing.T) {
	srv := newKeyAuthRouteServer(t)

	// 1. Strict GAP-05: unauthenticated requests MUST return 401, /healthz MUST return 200
	if w := serveRouteTest(srv, http.MethodGet, "/healthz", ""); w.Code != http.StatusOK {
		t.Fatalf("/healthz = %d, want 200", w.Code)
	}
	if w := serveRouteTest(srv, http.MethodGet, "/v1/models", ""); w.Code != http.StatusUnauthorized {
		t.Fatalf("unauth /v1/models = %d, want 401", w.Code)
	}
	for _, ep := range [][2]string{
		{http.MethodGet, "/v1/account-pools"},
		{http.MethodPost, "/v1/account-pools"},
		{http.MethodPost, "/v1/account-pools/oauth/start"},
		{http.MethodGet, "/v1/account-pools/oauth/callback?state=s&code=c"},
		{http.MethodGet, "/v1/account-pools/models"},
		{http.MethodPost, "/v1/account-pools/models/refresh"},
		{http.MethodGet, "/v1/account-pools/health"},
		{http.MethodGet, "/v1/account-pools/policy"},
		{http.MethodPost, "/v1/account-pools/policy"},
		{http.MethodPatch, "/v1/account-pools/pool_123"},
		{http.MethodDelete, "/v1/account-pools/pool_123"},
	} {
		if w := serveRouteTest(srv, ep[0], ep[1], ""); w.Code != http.StatusUnauthorized {
			t.Fatalf("unauth %s %s = %d, want 401", ep[0], ep[1], w.Code)
		}
	}

	doAuth := func(method, path, body string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(method, path, bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer "+routeTestKey)
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("X-Account-Pool-User-Id", "alice")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	// 2. POST /v1/account-pools (OAuth-only; api_key must be rejected with 400)
	if badW := doAuth(http.MethodPost, "/v1/account-pools", `{"provider":"openai","auth_type":"api_key","scope":"personal","api_key":"sk-bad-1234"}`); badW.Code != http.StatusBadRequest || !strings.Contains(badW.Body.String(), "oauth_only_required") {
		t.Fatalf("POST api_key = %d, want 400 oauth_only_required; body=%s", badW.Code, badW.Body.String())
	}
	rawToken := "oa-" + "test-fixture-pool-9f2a"
	w := doAuth(http.MethodPost, "/v1/account-pools", `{
		"provider":"xai",
		"label":"Test Pooled xAI",
		"auth_type":"oauth2",
		"scope":"personal",
		"oauth_access_token":"`+rawToken+`",
		"models":["grok-4.5"],
		"priority":1,
		"weight":2,
		"daily_token_cap":500000,
		"monthly_usd_cap":250,
		"strategy":"least_utilized"
	}`)
	if w.Code != http.StatusOK {
		t.Fatalf("POST /v1/account-pools = %d; body=%s", w.Code, w.Body.String())
	}
	if strings.Contains(w.Body.String(), rawToken) {
		t.Fatalf("POST response leaked plaintext oauth_access_token")
	}
	var created struct {
		ID             string `json:"id"`
		Scope          string `json:"scope"`
		KeyFingerprint string `json:"key_fingerprint"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &created); err != nil || created.ID == "" {
		t.Fatalf("invalid create response: %s", w.Body.String())
	}
	if created.KeyFingerprint != "oa-...9f2a" {
		t.Fatalf("fingerprint = %q, want oa-...9f2a", created.KeyFingerprint)
	}

	// 3. GET /v1/account-pools
	w = doAuth(http.MethodGet, "/v1/account-pools", "")
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), created.ID) {
		t.Fatalf("GET /v1/account-pools = %d; body=%s", w.Code, w.Body.String())
	}

	// 4. PATCH /v1/account-pools/{id}: non-admin CANNOT promote personal -> workspace_pool (403 P0-3),
	//    but CAN update their own personal account's mutable fields (label/strategy),
	//    and an admin key CAN promote or manage workspace_pool accounts.
	w = doAuth(http.MethodPatch, "/v1/account-pools/"+created.ID, `{"scope":"workspace_pool","strategy":"round_robin"}`)
	if w.Code != http.StatusForbidden {
		t.Fatalf("non-admin promote PATCH /v1/account-pools/{id} = %d, want 403; body=%s", w.Code, w.Body.String())
	}
	w = doAuth(http.MethodPatch, "/v1/account-pools/"+created.ID, `{"label":"Test Pooled xAI Updated","strategy":"round_robin"}`)
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"Test Pooled xAI Updated"`) {
		t.Fatalf("PATCH /v1/account-pools/{id} = %d; body=%s", w.Code, w.Body.String())
	}

	// 5. GET /v1/account-pools/models and GET /v1/models both expose pooled model
	w = doAuth(http.MethodGet, "/v1/account-pools/models", "")
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "grok-4.5") {
		t.Fatalf("GET /v1/account-pools/models = %d; body=%s", w.Code, w.Body.String())
	}
	w = doAuth(http.MethodGet, "/v1/models", "")
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "grok-4.5") {
		t.Fatalf("GET /v1/models did not include pooled model: %d; body=%s", w.Code, w.Body.String())
	}
	var listed struct {
		Data []struct {
			ID          string `json:"id"`
			BillingMode string `json:"billing_mode"`
			AccountPool bool   `json:"account_pool"`
		} `json:"data"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &listed); err != nil {
		t.Fatalf("decode GET /v1/models: %v", err)
	}
	foundPooled := false
	for _, row := range listed.Data {
		if row.ID == "grok-4.5" {
			foundPooled = true
			if row.BillingMode != "byos" || !row.AccountPool {
				t.Fatalf("pooled model metadata = billing_mode %q account_pool %v, want byos/true", row.BillingMode, row.AccountPool)
			}
		}
	}
	if !foundPooled {
		t.Fatalf("pooled grok-4.5 row missing from decoded model list")
	}

	// 6. GET /v1/account-pools/health
	w = doAuth(http.MethodGet, "/v1/account-pools/health", "")
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"active_accounts":1`) {
		t.Fatalf("GET /v1/account-pools/health = %d; body=%s", w.Code, w.Body.String())
	}

	// 7. DELETE /v1/account-pools/{id}
	w = doAuth(http.MethodDelete, "/v1/account-pools/"+created.ID, "")
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"deleted":true`) {
		t.Fatalf("DELETE /v1/account-pools/{id} = %d; body=%s", w.Code, w.Body.String())
	}
}

func TestAccountPoolOAuthClientConfigRouteAcceptsPUTAndPOST(t *testing.T) {
	srv := newKeyAuthRouteServer(t)
	// Unauthenticated PUT must fail closed with 401 (GAP-05)
	if w := serveRouteTest(srv, http.MethodPut, "/v1/account-pools/oauth/client-config", `{"provider":"google-oauth","client_id":"cid"}`); w.Code != http.StatusUnauthorized {
		t.Fatalf("unauth PUT /v1/account-pools/oauth/client-config = %d, want 401", w.Code)
	}
	// Authenticated admin-key PUT and POST must both be routed (never 405 Method Not Allowed)
	for _, method := range []string{http.MethodPut, http.MethodPost} {
		req := httptest.NewRequest(method, "/v1/account-pools/oauth/client-config", bytes.NewBufferString(`{"provider":"google-oauth","client_id":"cid-1"}`))
		req.Header.Set("Authorization", "Bearer "+routeTestKey)
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("X-Account-Pool-User-Id", "alice")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		if w.Code == http.StatusMethodNotAllowed || w.Code == http.StatusNotFound {
			t.Fatalf("%s /v1/account-pools/oauth/client-config returned %d (route missing); body=%s", method, w.Code, w.Body.String())
		}
	}
}

func TestRecordAccountPoolStatusOutcomeMergesObservedHeadersOnAPIError(t *testing.T) {
	srv := newKeyAuthRouteServer(t)
	caller := accountpool.Caller{WorkspaceID: "ws-hdrs", UserID: "alice", IsAdmin: true}
	view, err := srv.accountPoolMgr.CreateAccount(caller, accountpool.CreateAccountRequest{
		Provider:         "anthropic",
		AuthType:         accountpool.AuthTypeOAuth2,
		Scope:            accountpool.ScopePersonal,
		OAuthAccessToken: "sk-ant-oat01-hdr-merge-test",
	})
	if err != nil {
		t.Fatalf("CreateAccount: %v", err)
	}
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Metadata["account_pool_id"] = view.ID
	rc.Metadata[metaAccountPoolModel] = "claude-sonnet-4-5"
	rc.RecordUpstreamHeaders(http.Header{
		"Anthropic-Ratelimit-Unified-5h-Utilization":       {"0.92"},
		"Anthropic-Ratelimit-Unified-5h-Status":            {"rejected"},
		"Anthropic-Ratelimit-Unified-Representative-Claim": {"five_hour"},
		"Anthropic-Ratelimit-Unified-Overage-Status":       {"rejected"},
	})
	apiErr := &models.APIError{
		Status:         http.StatusTooManyRequests,
		UpstreamStatus: http.StatusTooManyRequests,
		Code:           "rate_limit_error",
		RetryAfter:     "12",
		// Intentionally nil UpstreamHeaders: observed headers on rc must still be merged.
	}
	srv.handlers.recordAccountPoolStatusOutcome(context.Background(), rc, http.StatusTooManyRequests, apiErr)
	if apiErr.UpstreamHeaders != nil {
		t.Fatalf("recordAccountPoolStatusOutcome mutated apiErr.UpstreamHeaders: %v", apiErr.UpstreamHeaders)
	}
	snap := srv.accountPoolMgr.Quota().Snapshot(&accountpool.Account{ID: view.ID})
	if snap.RepresentativeWindow != "five_hour" || snap.OverageStatus != "rejected" {
		t.Fatalf("snapshot metadata = rep:%q overage:%q, want five_hour/rejected", snap.RepresentativeWindow, snap.OverageStatus)
	}
	var found5h bool
	for _, w := range snap.Windows {
		if w.Name == "5h" && w.UsedPct == 92 && w.Status == "rejected" {
			found5h = true
		}
	}
	if !found5h {
		t.Fatalf("expected 5h window from rc.SnapshotUpstreamHeaders() on 429 APIError, got %+v", snap.Windows)
	}
}
