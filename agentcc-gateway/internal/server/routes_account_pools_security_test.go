package server

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

func TestSecurity_AccountPoolSpoofedUserAndRoleHeadersIgnoredForCustomerKey(t *testing.T) {
	srv := newKeyAuthRouteServer(t)

	// Create three distinct keys in the same workspace:
	// 1. Alice (ordinary member)
	// 2. Bob (ordinary member — will attempt to spoof Alice and admin role via headers)
	// 3. Carol (workspace admin via key metadata)
	_, aliceKey := srv.keyStore.Create("alice-key", "alice", nil, nil, map[string]string{
		"org_id":  "org-sec",
		"user_id": "alice",
	})
	_, bobKey := srv.keyStore.Create("bob-key", "bob", nil, nil, map[string]string{
		"org_id":  "org-sec",
		"user_id": "bob",
	})
	_, carolAdminKey := srv.keyStore.Create("carol-admin-key", "carol", nil, nil, map[string]string{
		"org_id":  "org-sec",
		"user_id": "carol",
		"role":    "admin",
	})
	if aliceKey == "" || bobKey == "" || carolAdminKey == "" {
		t.Fatalf("failed to create test keys")
	}

	send := func(apiKey, method, path, body string, extraHeaders map[string]string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(method, path, bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer "+apiKey)
		req.Header.Set("Content-Type", "application/json")
		for k, v := range extraHeaders {
			req.Header.Set(k, v)
		}
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	// Alice creates one personal account; non-admin Alice MUST be refused creating workspace_pool (P0-3).
	w := send(aliceKey, http.MethodPost, "/v1/account-pools", `{
		"provider":"xai","label":"Alice Secret Personal","auth_type":"oauth2",
		"scope":"personal","oauth_access_token":"test-fixture-alice-personal-1111","models":["gpt-4o-alice"]
	}`, nil)
	if w.Code != http.StatusOK {
		t.Fatalf("alice create personal = %d; body=%s", w.Code, w.Body.String())
	}
	var alicePersonal struct {
		ID string `json:"id"`
	}
	_ = json.Unmarshal(w.Body.Bytes(), &alicePersonal)

	w = send(aliceKey, http.MethodPost, "/v1/account-pools", `{
		"provider":"xai","label":"Unauthorized Shared Pool","auth_type":"oauth2",
		"scope":"workspace_pool","oauth_access_token":"test-fixture-shared-pool-unauth","models":["gpt-4o-shared"]
	}`, nil)
	if w.Code != http.StatusForbidden {
		t.Fatalf("non-admin alice create workspace_pool = %d, want 403; body=%s", w.Code, w.Body.String())
	}

	// Admin Carol creates the org's workspace_pool account.
	w = send(carolAdminKey, http.MethodPost, "/v1/account-pools", `{
		"provider":"xai","label":"Org Shared Pool","auth_type":"oauth2",
		"scope":"workspace_pool","oauth_access_token":"test-fixture-shared-pool-2222","models":["gpt-4o-shared"]
	}`, nil)
	if w.Code != http.StatusOK {
		t.Fatalf("carol admin create workspace_pool = %d; body=%s", w.Code, w.Body.String())
	}
	var sharedPool struct {
		ID string `json:"id"`
	}
	_ = json.Unmarshal(w.Body.Bytes(), &sharedPool)

	// Bob attempts spoofing Alice's identity AND admin role via headers on his customer API key.
	spoofHeaders := map[string]string{
		"X-Account-Pool-User-Id": "alice",
		"X-Workspace-User-Id":    "alice",
		"X-Account-Pool-Role":    "admin",
		"X-Gateway-Admin-Token":  "wrong-admin-token",
	}

	// 1. Bob MUST NOT see Alice's personal account when listing.
	w = send(bobKey, http.MethodGet, "/v1/account-pools", "", spoofHeaders)
	if w.Code != http.StatusOK {
		t.Fatalf("bob list = %d; body=%s", w.Code, w.Body.String())
	}
	if strings.Contains(w.Body.String(), alicePersonal.ID) || strings.Contains(w.Body.String(), "Alice Secret Personal") {
		t.Fatalf("P0-1 SPOOFING LEAK: bob saw alice's personal account via spoofed headers: %s", w.Body.String())
	}
	if !strings.Contains(w.Body.String(), sharedPool.ID) {
		t.Fatalf("bob should still see workspace_pool account: %s", w.Body.String())
	}

	// 2. Bob MUST get 403 mutating/deleting Alice's personal account even with spoofed headers.
	w = send(bobKey, http.MethodPatch, "/v1/account-pools/"+alicePersonal.ID, `{"paused":true}`, spoofHeaders)
	if w.Code != http.StatusForbidden {
		t.Fatalf("bob spoofed PATCH alice personal = %d, want 403; body=%s", w.Code, w.Body.String())
	}
	w = send(bobKey, http.MethodDelete, "/v1/account-pools/"+alicePersonal.ID, "", spoofHeaders)
	if w.Code != http.StatusForbidden {
		t.Fatalf("bob spoofed DELETE alice personal = %d, want 403; body=%s", w.Code, w.Body.String())
	}

	// 3. Bob MUST get 403 mutating/deleting workspace_pool account owned by Alice even with spoofed X-Account-Pool-Role: admin.
	w = send(bobKey, http.MethodPatch, "/v1/account-pools/"+sharedPool.ID, `{"paused":true}`, spoofHeaders)
	if w.Code != http.StatusForbidden {
		t.Fatalf("bob spoofed PATCH workspace_pool = %d, want 403; body=%s", w.Code, w.Body.String())
	}
	w = send(bobKey, http.MethodDelete, "/v1/account-pools/"+sharedPool.ID, "", spoofHeaders)
	if w.Code != http.StatusForbidden {
		t.Fatalf("bob spoofed DELETE workspace_pool = %d, want 403; body=%s", w.Code, w.Body.String())
	}

	// 4. Bob MUST get 403 calling UpdatePolicy even with spoofed X-Account-Pool-Role: admin.
	w = send(bobKey, http.MethodPost, "/v1/account-pools/policy", `{"strategy":"round_robin"}`, spoofHeaders)
	if w.Code != http.StatusForbidden {
		t.Fatalf("bob spoofed POST /policy = %d, want 403; body=%s", w.Code, w.Body.String())
	}

	// 5. Bob MUST NOT be able to test-run Alice's personal account via spoofed headers.
	w = send(bobKey, http.MethodPost, "/v1/account-pools/test",
		`{"model":"openai/gpt-4o-alice","account_id":"`+alicePersonal.ID+`","prompt":"ping"}`, spoofHeaders)
	if w.Code != http.StatusConflict {
		t.Fatalf("bob spoofed /test alice personal = %d, want 409; body=%s", w.Code, w.Body.String())
	}

	// 6. Real workspace admin (Carol, key metadata role=admin) CAN update policy and mutate workspace_pool,
	//    but still CANNOT mutate Alice's personal account.
	w = send(carolAdminKey, http.MethodPost, "/v1/account-pools/policy", `{"strategy":"round_robin"}`, nil)
	if w.Code != http.StatusOK {
		t.Fatalf("carol admin POST /policy = %d, want 200; body=%s", w.Code, w.Body.String())
	}
	w = send(carolAdminKey, http.MethodPatch, "/v1/account-pools/"+sharedPool.ID, `{"label":"Org Shared Updated"}`, nil)
	if w.Code != http.StatusOK {
		t.Fatalf("carol admin PATCH workspace_pool = %d, want 200; body=%s", w.Code, w.Body.String())
	}
	w = send(carolAdminKey, http.MethodPatch, "/v1/account-pools/"+alicePersonal.ID, `{"paused":true}`, nil)
	if w.Code != http.StatusForbidden {
		t.Fatalf("carol admin PATCH alice personal = %d, want 403; body=%s", w.Code, w.Body.String())
	}

	// 7. Trusted server-to-server proxy presenting the configured admin.token on X-Gateway-Admin-Token
	//    IS allowed to assert end-user identity and role.
	trustedHeaders := map[string]string{
		"X-Gateway-Admin-Token":  routeTestAdminToken,
		"X-Account-Pool-User-Id": "alice",
		"X-Account-Pool-Role":    "member",
	}
	w = send(bobKey, http.MethodGet, "/v1/account-pools", "", trustedHeaders)
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), alicePersonal.ID) {
		t.Fatalf("trusted admin-token proxy acting for alice = %d; body=%s", w.Code, w.Body.String())
	}
	// Because trusted proxy explicitly asserted role=member, UpdatePolicy MUST still be 403!
	w = send(bobKey, http.MethodPost, "/v1/account-pools/policy", `{"strategy":"least_utilized"}`, trustedHeaders)
	if w.Code != http.StatusForbidden {
		t.Fatalf("trusted proxy with role=member POST /policy = %d, want 403; body=%s", w.Code, w.Body.String())
	}

	// 8. Full HTTP router validation: built-in OAuth URL override returns 400; SSRF BaseURL returns 400.
	w = send(aliceKey, http.MethodPost, "/v1/account-pools/oauth/start",
		`{"provider":"google-oauth","scope":"personal","client_id":"cid","token_url":"https://evil.example.com/tok"}`, nil)
	if w.Code != http.StatusBadRequest {
		t.Fatalf("HTTP oauth/start built-in override = %d, want 400; body=%s", w.Code, w.Body.String())
	}
	for _, badBase := range []string{"http://127.0.0.1:8080", "http://169.254.169.254/latest", "https://10.0.0.1/v1"} {
		w = send(aliceKey, http.MethodPost, "/v1/account-pools",
			`{"provider":"openai","label":"bad","auth_type":"api_key","scope":"personal","api_key":"test-fixture-key-9999","base_url":"`+badBase+`"}`, nil)
		if w.Code != http.StatusBadRequest {
			t.Fatalf("HTTP create account bad base_url=%s got %d, want 400; body=%s", badBase, w.Code, w.Body.String())
		}
	}
}

func TestSecurity_TrustedConfigInternalServiceKeyCanForwardHeaders(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name:  "internal-proxy",
			Key:   "internal-proxy-key-value",
			Owner: "proxy-svc",
			Metadata: map[string]string{
				"org_id":           "org-proxy",
				"internal_service": "true",
			},
		},
	}
	cfg.Admin.Token = routeTestAdminToken
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)

	// Proxy creates personal account for alice, then queries for bob -> bob must NOT see alice's personal account.
	reqCreate := httptest.NewRequest(http.MethodPost, "/v1/account-pools", bytes.NewBufferString(`{
		"provider":"xai","label":"Alice Proxy Acct","auth_type":"oauth2",
		"scope":"personal","oauth_access_token":"test-fixture-proxy-1111","models":["gpt-4o"]
	}`))
	reqCreate.Header.Set("Authorization", "Bearer internal-proxy-key-value")
	reqCreate.Header.Set("X-Account-Pool-User-Id", "alice")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, reqCreate)
	if w.Code != http.StatusOK {
		t.Fatalf("proxy create for alice = %d; body=%s", w.Code, w.Body.String())
	}

	reqListBob := httptest.NewRequest(http.MethodGet, "/v1/account-pools", nil)
	reqListBob.Header.Set("Authorization", "Bearer internal-proxy-key-value")
	reqListBob.Header.Set("X-Account-Pool-User-Id", "bob")
	w = httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, reqListBob)
	if w.Code != http.StatusOK {
		t.Fatalf("proxy list for bob = %d; body=%s", w.Code, w.Body.String())
	}
	if strings.Contains(w.Body.String(), "Alice Proxy Acct") {
		t.Fatalf("bob saw alice's personal account via internal proxy: %s", w.Body.String())
	}
}

func TestSecurity_ResolveAccountPoolProviderIgnoresSpoofedMetadataUserID(t *testing.T) {
	srv := newKeyAuthRouteServer(t)

	_, aliceKey := srv.keyStore.Create("alice-prov", "alice", nil, nil, map[string]string{
		"org_id":  "org-prov",
		"user_id": "alice",
	})
	_, bobKey := srv.keyStore.Create("bob-prov", "bob", nil, nil, map[string]string{
		"org_id":  "org-prov",
		"user_id": "bob",
	})
	if aliceKey == "" || bobKey == "" {
		t.Fatalf("failed to create test keys")
	}

	// Alice creates a personal account via HTTP.
	req := httptest.NewRequest(http.MethodPost, "/v1/account-pools", bytes.NewBufferString(`{
		"provider":"xai","label":"Alice Only","auth_type":"oauth2",
		"scope":"personal","oauth_access_token":"test-fixture-alice-only-1234","models":["gpt-alice-only"]
	}`))
	req.Header.Set("Authorization", "Bearer "+aliceKey)
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("alice create = %d; body=%s", w.Code, w.Body.String())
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

	orgCache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"xai": {BaseURL: "https://api.x.ai/v1", APIFormat: "openai"},
	}, false)
	t.Cleanup(orgCache.EvictAll)
	srv.handlers.orgProviderCache = orgCache

	// Bob's authenticated context with spoofed caller-settable rc.Metadata["user_id"] = "alice".
	bobCtx := captureKeyAuthCtx(bobKey)
	spoofRC := &models.RequestContext{
		Metadata: map[string]string{
			"user_id": "alice",
		},
	}
	if p, _, ok := srv.handlers.resolveAccountPoolProvider(bobCtx, spoofRC, "org-prov", "gpt-alice-only"); ok || p != nil {
		t.Fatalf("Bob resolved Alice's personal provider using spoofed rc.Metadata[user_id]!")
	}

	// Sanity check: Alice's own context resolves her personal account.
	aliceCtx := captureKeyAuthCtx(aliceKey)
	if p, _, ok := srv.handlers.resolveAccountPoolProvider(aliceCtx, &models.RequestContext{}, "org-prov", "gpt-alice-only"); !ok || p == nil {
		t.Fatalf("Alice failed to resolve her own personal provider")
	}

	// P1-3: Managed-only or internal-key calls MUST NOT be hijacked by account pool resolution.
	managedRC := &models.RequestContext{}
	managedRC.Billing.ModeRestriction = models.BillingModeManaged
	if p, _, ok := srv.handlers.resolveAccountPoolProvider(aliceCtx, managedRC, "org-prov", "gpt-alice-only"); ok || p != nil {
		t.Fatalf("P1-3: resolveAccountPoolProvider hijacked a BillingModeManaged call!")
	}
	internalRC := &models.RequestContext{
		Metadata: map[string]string{"key_type": "internal"},
	}
	if p, _, ok := srv.handlers.resolveAccountPoolProvider(aliceCtx, internalRC, "org-prov", "gpt-alice-only"); ok || p != nil {
		t.Fatalf("P1-3: resolveAccountPoolProvider hijacked a key_type=internal call!")
	}

	// P0-4: Ordinary customer key (Bob) with X-Account-Pool-User-Id header MUST NOT resolve Alice's personal account.
	bobHeaderRC := &models.RequestContext{
		RequestHeaders: http.Header{"X-Account-Pool-User-Id": {"alice"}},
	}
	if p, _, ok := srv.handlers.resolveAccountPoolProvider(bobCtx, bobHeaderRC, "org-prov", "gpt-alice-only"); ok || p != nil {
		t.Fatalf("P0-4: customer key spoofed X-Account-Pool-User-Id on resolveAccountPoolProvider!")
	}

	// P0-4: Trusted admin-token proxy context CAN resolve Alice's personal account via X-Account-Pool-User-Id.
	trustedBobCtx := context.WithValue(bobCtx, trustedAccountPoolAdminContextKey{}, true)
	if p, _, ok := srv.handlers.resolveAccountPoolProvider(trustedBobCtx, bobHeaderRC, "org-prov", "gpt-alice-only"); !ok || p == nil {
		t.Fatalf("P0-4: trusted admin-token proxy failed to resolve Alice's personal provider via X-Account-Pool-User-Id")
	}
}

func TestSecurityP01_CustomerIsAdminMetadataNeverGrantsPoolAdmin(t *testing.T) {
	srv := newKeyAuthRouteServer(t)
	_, forgedKey := srv.keyStore.Create("forged-key", "mallory", nil, nil, map[string]string{
		"org_id":   "org-forged",
		"user_id":  "mallory",
		"is_admin": "true",
	})
	if forgedKey == "" {
		t.Fatalf("failed to create test key")
	}
	req := httptest.NewRequest(http.MethodPost, "/v1/account-pools/policy", bytes.NewBufferString(`{"strategy":"round_robin"}`))
	req.Header.Set("Authorization", "Bearer "+forgedKey)
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusForbidden {
		t.Fatalf("P0-1: key with is_admin=true got %d on POST /policy, want 403; body=%s", w.Code, w.Body.String())
	}
}

func TestSecurityP04_AdminProxyRouteAndWorkspaceIsolation(t *testing.T) {
	srv := newKeyAuthRouteServer(t)

	// Unauthenticated /-/account-pools MUST fail closed with 401.
	w := serveRouteTest(srv, http.MethodGet, "/-/account-pools", "")
	if w.Code != http.StatusUnauthorized {
		t.Fatalf("unauth GET /-/account-pools = %d, want 401", w.Code)
	}

	// Missing X-Org-Id / X-Account-Pool-User-Id even with valid admin token MUST fail closed with 401.
	reqMissing := httptest.NewRequest(http.MethodGet, "/-/account-pools", nil)
	reqMissing.Header.Set("X-Gateway-Admin-Token", routeTestAdminToken)
	w = httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, reqMissing)
	if w.Code != http.StatusUnauthorized {
		t.Fatalf("missing identity headers on /-/account-pools = %d, want 401", w.Code)
	}

	// Django / Omega EE proxy with valid X-Gateway-Admin-Token + org/user/role isolates workspaces and roles.
	sendProxy := func(method, path, body, org, user, role string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(method, path, bytes.NewBufferString(body))
		req.Header.Set("X-Gateway-Admin-Token", routeTestAdminToken)
		req.Header.Set("X-Org-Id", org)
		req.Header.Set("X-Account-Pool-User-Id", user)
		if role != "" {
			req.Header.Set("X-Account-Pool-Role", role)
		}
		req.Header.Set("Content-Type", "application/json")
		rec := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rec, req)
		return rec
	}

	// Member (role=member) cannot create workspace_pool.
	w = sendProxy(http.MethodPost, "/-/account-pools",
		`{"provider":"xai","label":"Shared A","auth_type":"oauth2","scope":"workspace_pool","oauth_access_token":"test-fixture-shared-aaaa","models":["gpt-4o"]}`,
		"org-A", "u-member", "member")
	if w.Code != http.StatusForbidden {
		t.Fatalf("member proxy create workspace_pool = %d, want 403; body=%s", w.Code, w.Body.String())
	}

	// Admin creates workspace_pool in org-A.
	w = sendProxy(http.MethodPost, "/-/account-pools",
		`{"provider":"xai","label":"Shared A","auth_type":"oauth2","scope":"workspace_pool","oauth_access_token":"test-fixture-shared-aaaa","models":["gpt-4o"]}`,
		"org-A", "u-admin", "admin")
	if w.Code != http.StatusOK {
		t.Fatalf("admin proxy create workspace_pool = %d; body=%s", w.Code, w.Body.String())
	}

	// org-B MUST NOT see org-A's workspace_pool account.
	w = sendProxy(http.MethodGet, "/-/account-pools", "", "org-B", "u-other", "admin")
	if w.Code != http.StatusOK || strings.Contains(w.Body.String(), "Shared A") {
		t.Fatalf("cross-workspace leak on /-/account-pools: status=%d body=%s", w.Code, w.Body.String())
	}

	// Trusted proxy via /v1/account-pools with shared internal_service key + X-Workspace-Id isolates workspaces.
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Admin.Token = routeTestAdminToken
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name: "bridge", Key: "bridge-shared-key", Owner: "omega-ee",
		Metadata: map[string]string{"internal_service": "true"},
	}}
	reg, _ := providers.NewRegistry(cfg)
	bridgeSrv := New(cfg, "", reg, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	bridgeSrv.ready.Store(true)

	reqA := httptest.NewRequest(http.MethodPost, "/v1/account-pools", bytes.NewBufferString(
		`{"provider":"xai","label":"WS-A Pool","auth_type":"oauth2","scope":"workspace_pool","oauth_access_token":"test-fixture-wsa-1111","models":["gpt-4o"]}`))
	reqA.Header.Set("Authorization", "Bearer bridge-shared-key")
	reqA.Header.Set("X-Gateway-Admin-Token", routeTestAdminToken)
	reqA.Header.Set("X-Workspace-Id", "ws-A")
	reqA.Header.Set("X-Account-Pool-User-Id", "u1")
	reqA.Header.Set("X-Account-Pool-Role", "admin")
	recA := httptest.NewRecorder()
	bridgeSrv.httpServer.Handler.ServeHTTP(recA, reqA)
	if recA.Code != http.StatusOK {
		t.Fatalf("bridge create ws-A = %d; body=%s", recA.Code, recA.Body.String())
	}

	reqB := httptest.NewRequest(http.MethodGet, "/v1/account-pools/models", nil)
	reqB.Header.Set("Authorization", "Bearer bridge-shared-key")
	reqB.Header.Set("X-Gateway-Admin-Token", routeTestAdminToken)
	reqB.Header.Set("X-Workspace-Id", "ws-B")
	reqB.Header.Set("X-Account-Pool-User-Id", "u2")
	reqB.Header.Set("X-Account-Pool-Role", "member")
	recB := httptest.NewRecorder()
	bridgeSrv.httpServer.Handler.ServeHTTP(recB, reqB)
	if recB.Code != http.StatusOK || strings.Contains(recB.Body.String(), "gpt-4o") {
		t.Fatalf("P0-4 tenant collapse: ws-B saw ws-A models: status=%d body=%s", recB.Code, recB.Body.String())
	}
}

func TestSecurityP12_OrgProviderCacheEvictedOnAccountKeyRotationAndDelete(t *testing.T) {
	srv := newKeyAuthRouteServer(t)
	orgCache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"xai": {BaseURL: "https://api.x.ai/v1", APIFormat: "openai"},
	}, false)
	t.Cleanup(orgCache.EvictAll)
	srv.OrgProviderCache = orgCache
	srv.handlers.orgProviderCache = orgCache

	_, aliceKey := srv.keyStore.Create("alice-evict", "alice", nil, nil, map[string]string{
		"org_id":  "org-evict",
		"user_id": "alice",
	})
	reqCreate := httptest.NewRequest(http.MethodPost, "/v1/account-pools", bytes.NewBufferString(
		`{"provider":"xai","label":"Alice Evict","auth_type":"oauth2","scope":"personal","oauth_access_token":"test-fixture-old-tok-1111","models":["gpt-evict"]}`))
	reqCreate.Header.Set("Authorization", "Bearer "+aliceKey)
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, reqCreate)
	if w.Code != http.StatusOK {
		t.Fatalf("create = %d; body=%s", w.Code, w.Body.String())
	}
	var created struct {
		ID string `json:"id"`
	}
	_ = json.Unmarshal(w.Body.Bytes(), &created)

	// Populate orgProviderCache via resolveAccountPoolProvider.
	var aliceCtx context.Context
	gate := middleware.KeyAuth(srv.keyStore, true, nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		aliceCtx = r.Context()
	}))
	rAuth := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
	rAuth.Header.Set("Authorization", "Bearer "+aliceKey)
	gate.ServeHTTP(httptest.NewRecorder(), rAuth)

	p1, _, ok := srv.handlers.resolveAccountPoolProvider(aliceCtx, &models.RequestContext{}, "org-evict", "gpt-evict")
	if !ok || p1 == nil {
		t.Fatalf("initial resolveAccountPoolProvider failed")
	}
	cacheOrg := poolProviderCacheOrg("org-evict", created.ID, "test-fixture-old-tok-1111")
	if orgCache.Get(cacheOrg, "xai") == nil {
		t.Fatalf("expected cached provider under %q", cacheOrg)
	}

	// Update account via PATCH -> cached provider MUST be evicted immediately!
	reqPatch := httptest.NewRequest(http.MethodPatch, "/v1/account-pools/"+created.ID,
		bytes.NewBufferString(`{"label":"Alice Evict Updated"}`))
	reqPatch.Header.Set("Authorization", "Bearer "+aliceKey)
	w = httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, reqPatch)
	if w.Code != http.StatusOK {
		t.Fatalf("PATCH update = %d; body=%s", w.Code, w.Body.String())
	}
	if orgCache.Get(cacheOrg, "xai") != nil || orgCache.Count() != 0 {
		t.Fatalf("P1-2: orgProviderCache was NOT evicted on account update! count=%d", orgCache.Count())
	}

	// Re-populate cache, then DELETE account -> cached provider MUST be evicted immediately!
	if p2, _, ok := srv.handlers.resolveAccountPoolProvider(aliceCtx, &models.RequestContext{}, "org-evict", "gpt-evict"); !ok || p2 == nil {
		t.Fatalf("re-resolve after update failed")
	}
	if orgCache.Get(cacheOrg, "xai") == nil {
		t.Fatalf("expected re-cached provider under %q", cacheOrg)
	}
	reqDel := httptest.NewRequest(http.MethodDelete, "/v1/account-pools/"+created.ID, nil)
	reqDel.Header.Set("Authorization", "Bearer "+aliceKey)
	w = httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, reqDel)
	if w.Code != http.StatusOK {
		t.Fatalf("DELETE = %d; body=%s", w.Code, w.Body.String())
	}
	if orgCache.Get(cacheOrg, "xai") != nil || orgCache.Count() != 0 {
		t.Fatalf("P1-2: orgProviderCache was NOT evicted on account deletion! count=%d", orgCache.Count())
	}
}

func TestW22_CloudProductionRequiresDurableAccountPoolStore(t *testing.T) {
	t.Setenv("CLOUD_DEPLOYMENT", "US")
	t.Setenv("GATEWAY_POOL_MASTER_KEY", "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
	t.Setenv("GATEWAY_POOL_STORE_PATH", "")

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Admin.Token = routeTestAdminToken
	reg, _ := providers.NewRegistry(cfg)
	srv := New(cfg, "", reg, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)

	// Without Redis or GATEWAY_POOL_STORE_PATH in cloud prod, server MUST fail closed (never memory-only!).
	if err := srv.Start(); err == nil || !strings.Contains(err.Error(), "durable account pool store") {
		t.Fatalf("Start() in cloud prod without Redis/FileStore got err=%v, want durable account pool store failure", err)
	}
}

func TestW22_ProviderAuthFailurePointsPooledOAuthToConnectedAccounts(t *testing.T) {
	rc := &models.RequestContext{
		Provider:         "anthropic",
		CredentialSource: "org",
		Metadata: map[string]string{
			"billing_mode":    billingBYOK,
			"account_pool_id": "pool_oauth_123",
		},
	}
	err401 := providerFailure(rc, &models.APIError{
		Status:         http.StatusUnauthorized,
		ProviderStatus: http.StatusUnauthorized,
		Type:           models.ErrTypeUpstream,
		Message:        "invalid_token",
	})
	if err401 == nil || !strings.Contains(err401.Error(), "Connected Accounts") || strings.Contains(err401.Error(), "Gateway Providers") {
		t.Fatalf("401 pooled error message misdirected user: %v", err401)
	}
	err403 := providerFailure(rc, &models.APIError{
		Status:         http.StatusForbidden,
		ProviderStatus: http.StatusForbidden,
		Type:           models.ErrTypeUpstream,
		Message:        "forbidden",
	})
	if err403 == nil || !strings.Contains(err403.Error(), "Connected Accounts") || strings.Contains(err403.Error(), "Gateway Providers") {
		t.Fatalf("403 pooled error message misdirected user: %v", err403)
	}
}

func TestSecurityP15_CloudProductionMissingVaultKeyFailsStartupAndReadiness(t *testing.T) {
	t.Setenv("CLOUD_DEPLOYMENT", "US")
	t.Setenv("GATEWAY_POOL_MASTER_KEY", "")
	t.Setenv("AGENTCC_ENV", "")
	t.Setenv("ENV", "")
	t.Setenv("GATEWAY_POOL_REQUIRE_MASTER_KEY", "")

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Admin.Token = routeTestAdminToken
	reg, _ := providers.NewRegistry(cfg)
	srv := New(cfg, "", reg, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)

	// 1. Start() MUST fail closed (never silently boot without vault key in cloud prod).
	if err := srv.Start(); err == nil || !strings.Contains(err.Error(), "account pool initialization failed") {
		t.Fatalf("P1-5: Start() in cloud prod without GATEWAY_POOL_MASTER_KEY got err=%v, want failure", err)
	}

	// 2. /readyz MUST report 503 not_ready (never 200 ready).
	w := serveRouteTest(srv, http.MethodGet, "/readyz", "")
	if w.Code != http.StatusServiceUnavailable {
		t.Fatalf("P1-5: /readyz = %d, want 503; body=%s", w.Code, w.Body.String())
	}

	// 3. Account-pool endpoint returns 503 pool_unavailable (not silent 404).
	req := httptest.NewRequest(http.MethodGet, "/-/account-pools", nil)
	req.Header.Set("X-Gateway-Admin-Token", routeTestAdminToken)
	rec := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(rec, req)
	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("P1-5: GET /-/account-pools when vault unavailable = %d, want 503; body=%s", rec.Code, rec.Body.String())
	}
}
