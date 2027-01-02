package server

import (
	"context"
	"crypto/rand"
	"crypto/rsa"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"

	"fmt"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"syscall"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp/tenancy"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func newTUIMCPBridgeTestServer(t *testing.T) (*Server, *miniredis.Miniredis, string, string, *sync.Map) {
	t.Helper()
	mr := miniredis.RunT(t)
	rc, err := redisstate.NewClient(redisstate.Config{Address: mr.Addr(), Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = rc.Close() })

	const (
		tuiSecret  = "bridge-test-tui-jwt-secret-32-bytes!!"
		adminToken = "mcp-admin"
	)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Admin.Token = adminToken
	cfg.MCP.Enabled = true
	cfg.MCP.VirtualServersEnabled = true
	cfg.MCP.PublicURL = "https://gw.example.test"
	cfg.MCP.Django.BaseURL = "https://app.example.test"
	cfg.MCP.DevInsecureState = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name: "org-a-api-key", Key: "sk-bridge-org-a", KeyType: "byok",
			Metadata: map[string]string{"org_id": "org-a"},
		},
		{
			Name: "org-a-bundle-only", Key: "sk-bridge-bundle-only", KeyType: "byok",
			Metadata: map[string]string{
				"org_id": "org-a", "user_id": "usr-bo", "bundle_seat_user_id": "usr-bo",
				"bundle_tier": "tier_b", "billing_mode": "bundle_only",
			},
		},
	}
	cfg.Routing.OSSBundle = config.OSSBundleConfig{
		Enabled:      true,
		Mode:         "serverless",
		TUIJWTSecret: tuiSecret,
		Tiers:        testBundleTierConfigs(),
	}

	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = reg.Close() })

	ks := auth.NewKeyStore(cfg.Auth)
	tenants := tenant.NewStore()
	engine := pipeline.NewEngine(authplugin.New(ks, true))

	srv := New(cfg, "", reg, engine, ks, nil, nil, nil, nil, tenants, nil, rc)
	releaseTestServer(t, srv)
	srv.ready.Store(true)

	// Wire MCP tenancy + fake upstream + credential recorder.
	upA := &adminUpstream{tools: []string{"list_issues"}}
	upB := &adminUpstream{tools: []string{"secret_b"}}
	upMap := map[string]*adminUpstream{
		"http://github.example": upA,
		"http://orgb.example":   upB,
	}
	m := srv.MCP()
	m.SetIdentity(mcp.Identity{Keys: ks})
	factory := func(cc mcp.ClientConfig) (mcp.UpstreamClient, error) {
		if up := upMap[cc.URL]; up != nil {
			return adminClient{up: up}, nil
		}
		return nil, fmt.Errorf("connect %s: %w", cc.URL, syscall.ECONNREFUSED)
	}
	m.SetDeps(mcp.Deps{ClientFactory: factory})
	mgr := tenancy.New(tenancy.Options{
		Store:        tenants,
		MCP:          cfg.MCP,
		Deps:         m.Deps,
		Adopt:        m.StaticClients,
		Publish:      m.SetStaticClient,
		RetryInitial: 10 * time.Millisecond,
	})
	m.SetTenancy(mgr)
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = mgr.Close(ctx)
		m.Close()
	})
	m.Registry().SetOrgSource(func(orgID string) mcp.MemberSource {
		_, pool, err := m.Tenancy().Resolve(orgID)
		if err != nil {
			return nil
		}
		return mcp.PoolMembers(pool, m.Registry().Separator())
	})

	seenCredUsers := &sync.Map{}
	deps := *m.Deps()
	deps.CredentialResolver = stubCredResolver{
		resolve: func(cc *mcp.CallContext) (*mcp.AuthOverride, *mcp.Denial) {
			seenCredUsers.Store(cc.Principal.OrgID+":"+cc.Principal.UserID, cc.Upstream.ServerID)
			if cc.Principal.UserID == "usr-unlinked" {
				return nil, mcp.AuthRequired(cc.Upstream.ServerID, mcp.AuthReasonNoToken, "https://app.example.test/agentcc/mcp/connect/github/start/?binding=abc")
			}
			return nil, nil
		},
	}
	m.SetDeps(deps)

	// Configure org-a (two virtual servers: default open + eng group-restricted) and org-b.
	putOrg(t, srv, "org-a", `{
		"mcp":{
			"enabled":true,
			"access":{"default":"allow"},
			"servers":{
				"github":{"url":"http://github.example","catalog_ref":"github/vendor-mcp@1.0.0"}
			},
			"virtual_servers":{
				"default":{"id":"vs_01DEFAULTORGA","title":"Default","members":["github"],"access":{"default_for_org":true}},
				"eng":{"id":"vs_01ENGONLY","title":"Eng Only","members":["github"],"access":{"users":["group:ws-eng"]}}
			}
		}
	}`)
	putOrg(t, srv, "org-b", `{
		"mcp":{
			"enabled":true,
			"access":{"default":"allow"},
			"servers":{"secret":{"url":"http://orgb.example"}},
			"virtual_servers":{"default":{"id":"vs_01DEFAULTORGB","members":["secret"],"access":{"default_for_org":true}}}
		}
	}`)

	deadline := time.Now().Add(3 * time.Second)
	for {
		w := serve(srv, http.MethodGet, "/-/mcp/tools?org_id=org-a", "", "Bearer "+adminToken)
		if strings.Contains(w.Body.String(), "list_issues") {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("org-a pool not ready: %s", w.Body.String())
		}
		time.Sleep(10 * time.Millisecond)
	}

	return srv, mr, tuiSecret, adminToken, seenCredUsers
}

func TestTUIJWTAdmittedAcrossMCPToolsKeyAndEnforcesIsolationAndRevocation(t *testing.T) {
	srv, _, tuiSecret, adminToken, seenCredUsers := newTUIMCPBridgeTestServer(t)

	now := time.Now().UTC()
	aliceJWT := signTestTUIJWT(t, tuiSecret, map[string]any{
		"sub":         "usr-alice",
		"org_id":      "org-a",
		"user_id":     "usr-alice",
		"bundle_tier": "tier_b",
		"fam":         "fam-alice-1",
		"groups":      []string{"ws-eng"},
		"iat":         now.Unix(),
		"exp":         now.Add(time.Hour).Unix(),
	})
	bobJWT := signTestTUIJWT(t, tuiSecret, map[string]any{
		"sub":         "usr-bob",
		"org_id":      "org-a",
		"user_id":     "usr-bob",
		"bundle_tier": "tier_b",
		"fam":         "fam-bob-1",
		"groups":      []string{"ws-sales"},
		"iat":         now.Unix(),
		"exp":         now.Add(time.Hour).Unix(),
	})
	unlinkedJWT := signTestTUIJWT(t, tuiSecret, map[string]any{
		"sub":         "usr-unlinked",
		"org_id":      "org-a",
		"user_id":     "usr-unlinked",
		"bundle_tier": "tier_b",
		"fam":         "fam-unlinked-1",
		"iat":         now.Unix(),
		"exp":         now.Add(time.Hour).Unix(),
	})
	inactiveJWT := signTestTUIJWT(t, tuiSecret, map[string]any{
		"sub":         "usr-inactive",
		"org_id":      "org-a",
		"user_id":     "usr-inactive",
		"bundle_tier": "inactive",
		"fam":         "fam-inactive-1",
		"iat":         now.Unix(),
		"exp":         now.Add(time.Hour).Unix(),
	})
	tamperedJWT := signTestTUIJWT(t, "completely-wrong-secret-32-bytes!", map[string]any{
		"sub": "usr-evil", "org_id": "org-a", "user_id": "usr-evil",
		"bundle_tier": "tier_c", "fam": "fam-evil-1", "exp": now.Add(time.Hour).Unix(),
	})

	call := func(method, path, body, token string, extraHdrs ...[2]string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(method, path, strings.NewReader(body))
		if body != "" {
			req.Header.Set("Content-Type", "application/json")
		}
		if token != "" {
			req.Header.Set("Authorization", "Bearer "+token)
		}
		for _, h := range extraHdrs {
			req.Header.Set(h[0], h[1])
		}
		rec := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rec, req)
		return rec
	}

	// 1. GET /v1/key enriches response with additive mcp discovery object filtered by ACL!
	keyAlice := call(http.MethodGet, "/v1/key", "", aliceJWT)
	if keyAlice.Code != http.StatusOK {
		t.Fatalf("GET /v1/key alice=%d %s", keyAlice.Code, keyAlice.Body.String())
	}
	var keyPayload struct {
		Data callerKeyInfo `json:"data"`
	}
	if err := json.Unmarshal(keyAlice.Body.Bytes(), &keyPayload); err != nil {
		t.Fatal(err)
	}
	if keyPayload.Data.MCP == nil || !keyPayload.Data.MCP.Enabled ||
		keyPayload.Data.MCP.Endpoint != "https://gw.example.test/mcp" ||
		len(keyPayload.Data.MCP.VirtualServers) != 2 ||
		len(keyPayload.Data.MCP.ConnectedApps) != 1 ||
		keyPayload.Data.MCP.ConnectedApps[0].AppID != "github" {
		t.Fatalf("alice /v1/key mcp discovery mismatch: %+v", keyPayload.Data.MCP)
	}

	// Bob is NOT in ws-eng, so /v1/key MUST hide the eng virtual server!
	keyBob := call(http.MethodGet, "/v1/key", "", bobJWT)
	if keyBob.Code != http.StatusOK {
		t.Fatalf("GET /v1/key bob=%d %s", keyBob.Code, keyBob.Body.String())
	}
	var bobKeyPayload struct {
		Data callerKeyInfo `json:"data"`
	}
	if err := json.Unmarshal(keyBob.Body.Bytes(), &bobKeyPayload); err != nil {
		t.Fatal(err)
	}
	if bobKeyPayload.Data.MCP == nil || len(bobKeyPayload.Data.MCP.VirtualServers) != 1 || bobKeyPayload.Data.MCP.VirtualServers[0].Slug != "default" {
		t.Fatalf("bob /v1/key MUST only see default VS, got %+v", bobKeyPayload.Data.MCP)
	}

	// API key also receives additive mcp object.
	keyAPI := call(http.MethodGet, "/v1/key", "", "sk-bridge-org-a")
	if keyAPI.Code != http.StatusOK || !strings.Contains(keyAPI.Body.String(), `"endpoint":"https://gw.example.test/mcp"`) {
		t.Fatalf("API key /v1/key mcp discovery missing: %d %s", keyAPI.Code, keyAPI.Body.String())
	}

	// 2. MCP /mcp and /mcp/v/eng with verified TUI JWT!
	mcpHeaders := [][2]string{
		{"Accept", "application/json, text/event-stream"},
		{"MCP-Protocol-Version", "2025-06-18"},
	}
	initRec := call(http.MethodPost, "/mcp", crossOrgInit, aliceJWT, mcpHeaders...)
	if initRec.Code != http.StatusOK {
		t.Fatalf("TUI JWT /mcp initialize=%d %s", initRec.Code, initRec.Body.String())
	}
	sessID := initRec.Header().Get("Mcp-Session-Id")
	if sessID == "" {
		t.Fatalf("missing Mcp-Session-Id on TUI JWT initialize")
	}
	callRec := call(http.MethodPost, "/mcp", `{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"github__list_issues","arguments":{}}}`, aliceJWT, append(mcpHeaders, [2]string{"Mcp-Session-Id", sessID})...)
	if callRec.Code != http.StatusOK || !strings.Contains(callRec.Body.String(), `"text":"ok"`) {
		t.Fatalf("TUI JWT /mcp tools/call=%d %s", callRec.Code, callRec.Body.String())
	}
	if _, ok := seenCredUsers.Load("org-a:usr-alice"); !ok {
		t.Fatalf("TUI JWT /mcp tools/call did not bind org-a:usr-alice to CredentialResolver")
	}

	// Alice (ws-eng) CAN access /mcp/v/vs_01ENGONLY, Bob (ws-sales) gets 404!
	engAlice := call(http.MethodPost, "/mcp/v/vs_01ENGONLY", crossOrgInit, aliceJWT, mcpHeaders...)
	if engAlice.Code != http.StatusOK {
		t.Fatalf("alice /mcp/v/vs_01ENGONLY=%d %s", engAlice.Code, engAlice.Body.String())
	}
	engBob := call(http.MethodPost, "/mcp/v/vs_01ENGONLY", crossOrgInit, bobJWT, mcpHeaders...)
	if engBob.Code != http.StatusNotFound {
		t.Fatalf("bob MUST be refused 404 on /mcp/v/vs_01ENGONLY, got %d %s", engBob.Code, engBob.Body.String())
	}

	// Cross-org: Alice MUST NOT reach org-b's virtual server!
	crossVS := call(http.MethodPost, "/mcp/v/vs_01DEFAULTORGB", crossOrgInit, aliceJWT, mcpHeaders...)
	if crossVS.Code != http.StatusNotFound {
		t.Fatalf("alice MUST get 404 on org-b VS, got %d %s", crossVS.Code, crossVS.Body.String())
	}

	// 3. /v1/tools/search and /v1/tools/execute with TUI JWT!
	searchRec := call(http.MethodPost, "/v1/tools/search", `{"query":"github__list_issues"}`, aliceJWT)
	if searchRec.Code != http.StatusOK || !strings.Contains(searchRec.Body.String(), `"github__list_issues"`) {
		t.Fatalf("TUI JWT /v1/tools/search=%d %s", searchRec.Code, searchRec.Body.String())
	}
	execRec := call(http.MethodPost, "/v1/tools/execute", `{"tool":"github__list_issues","arguments":{},"dry_run":false}`, aliceJWT)
	if execRec.Code != http.StatusOK || !strings.Contains(execRec.Body.String(), `"text":"ok"`) {
		t.Fatalf("TUI JWT /v1/tools/execute=%d %s", execRec.Code, execRec.Body.String())
	}
	// Unlinked TUI user receives structured 401 auth_required with connect_url & next_command!
	unlinkedRec := call(http.MethodPost, "/v1/tools/execute", `{"tool":"github__list_issues","arguments":{},"dry_run":false}`, unlinkedJWT)
	if unlinkedRec.Code != http.StatusUnauthorized ||
		!strings.Contains(unlinkedRec.Body.String(), `"code":"auth_required"`) ||
		!strings.Contains(unlinkedRec.Body.String(), `"app_id":"github"`) ||
		!strings.Contains(unlinkedRec.Body.String(), `"next_command":"fagi link github"`) {
		t.Fatalf("unlinked TUI JWT /v1/tools/execute=%d %s", unlinkedRec.Code, unlinkedRec.Body.String())
	}

	// 4. /v1/connectors/{serverId}/proxy admits verified TUI JWT past KeyAuth + bundleEndpointGuard!
	// (Server github is shared/non-proxy here, so ConnectorProxyCredential returns 404/409, NOT 401/403 bundle_endpoint_excluded.)
	proxyRec := call(http.MethodPost, "/v1/connectors/github/proxy", `{"method":"GET","path":"/user"}`, aliceJWT)
	if proxyRec.Code == http.StatusUnauthorized || proxyRec.Code == http.StatusForbidden {
		t.Fatalf("TUI JWT MUST pass auth & bundle guard on /v1/connectors/{id}/proxy, got %d %s", proxyRec.Code, proxyRec.Body.String())
	}

	// 5. Security invariants: tampered JWT, inactive seat, X-Org-Id spoof, bundle_only static key, family revocation!
	if rec := call(http.MethodPost, "/mcp", crossOrgInit, tamperedJWT, mcpHeaders...); rec.Code != http.StatusUnauthorized {
		t.Fatalf("tampered JWT on /mcp MUST fail 401, got %d %s", rec.Code, rec.Body.String())
	}
	if rec := call(http.MethodPost, "/v1/tools/execute", `{"tool":"github__list_issues"}`, tamperedJWT); rec.Code != http.StatusUnauthorized {
		t.Fatalf("tampered JWT on /v1/tools/execute MUST fail 401, got %d %s", rec.Code, rec.Body.String())
	}
	if rec := call(http.MethodPost, "/mcp", crossOrgInit, inactiveJWT, mcpHeaders...); rec.Code != http.StatusForbidden || !strings.Contains(rec.Body.String(), "bundle_seat_inactive") {
		t.Fatalf("inactive TUI seat on /mcp MUST fail 403 bundle_seat_inactive, got %d %s", rec.Code, rec.Body.String())
	}
	if rec := call(http.MethodPost, "/v1/tools/execute", `{"tool":"github__list_issues"}`, aliceJWT, [2]string{"X-Org-Id", "org-b"}); rec.Code != http.StatusForbidden {
		t.Fatalf("X-Org-Id spoof MUST fail 403, got %d %s", rec.Code, rec.Body.String())
	}
	// Static bundle_only key MUST STILL be blocked on /mcp!
	if rec := call(http.MethodPost, "/mcp", crossOrgInit, "sk-bridge-bundle-only", mcpHeaders...); rec.Code != http.StatusForbidden || !strings.Contains(rec.Body.String(), "bundle_endpoint_excluded") {
		t.Fatalf("static bundle_only key on /mcp MUST remain 403 bundle_endpoint_excluded, got %d %s", rec.Code, rec.Body.String())
	}
	// TUI JWT MUST STILL be refused on non-admitted endpoints like /v1/embeddings (401 from KeyAuth)!
	if rec := call(http.MethodPost, "/v1/embeddings", `{"model":"text-embedding-3-small","input":"hi"}`, aliceJWT); rec.Code != http.StatusUnauthorized {
		t.Fatalf("TUI JWT on /v1/embeddings MUST fail 401, got %d %s", rec.Code, rec.Body.String())
	}

	// Revoke Alice's token family -> immediate 401 tui_session_revoked across /mcp and /v1/tools/execute!
	revRec := call(http.MethodPost, "/-/bundle/revoke", `{"family_id":"fam-alice-1","revoked":true,"reason":"logout"}`, adminToken)
	if revRec.Code != http.StatusOK {
		t.Fatalf("revoke family=%d %s", revRec.Code, revRec.Body.String())
	}
	if rec := call(http.MethodPost, "/mcp", crossOrgInit, aliceJWT, mcpHeaders...); rec.Code != http.StatusUnauthorized || !strings.Contains(rec.Body.String(), "tui_session_revoked") {
		t.Fatalf("revoked TUI JWT on /mcp MUST fail 401 tui_session_revoked, got %d %s", rec.Code, rec.Body.String())
	}
	if rec := call(http.MethodPost, "/v1/tools/execute", `{"tool":"github__list_issues"}`, aliceJWT); rec.Code != http.StatusUnauthorized || !strings.Contains(rec.Body.String(), "tui_session_revoked") {
		t.Fatalf("revoked TUI JWT on /v1/tools/execute MUST fail 401 tui_session_revoked, got %d %s", rec.Code, rec.Body.String())
	}
}

// P1-1 regression: seat (org:user) and org (org) revocations via POST /-/bundle/revoke
// immediately block /mcp, /mcp/v/*, /v1/tools/execute, and /v1/connectors/{id}/proxy,
// Redis outages fail closed 503, and missing/excessive exp claims are rejected 401.
func TestTUIJWTSeatAndOrgRevocationAndRedisFailClosed(t *testing.T) {
	srv, mr, tuiSecret, adminToken, _ := newTUIMCPBridgeTestServer(t)

	now := time.Now().UTC()
	aliceJWT := signTestTUIJWT(t, tuiSecret, map[string]any{
		"sub": "usr-alice", "org_id": "org-a", "user_id": "usr-alice",
		"bundle_tier": "tier_b", "fam": "fam-rev-alice", "groups": []string{"ws-eng"},
		"iat": now.Unix(), "exp": now.Add(time.Hour).Unix(),
	})
	bobJWT := signTestTUIJWT(t, tuiSecret, map[string]any{
		"sub": "usr-bob", "org_id": "org-a", "user_id": "usr-bob",
		"bundle_tier": "tier_b", "fam": "fam-rev-bob", "groups": []string{"ws-eng"},
		"iat": now.Unix(), "exp": now.Add(time.Hour).Unix(),
	})
	noExpJWT := signTestTUIJWT(t, tuiSecret, map[string]any{
		"sub": "usr-noexp", "org_id": "org-a", "user_id": "usr-noexp",
		"bundle_tier": "tier_b", "fam": "fam-noexp", "iat": now.Unix(),
	})
	tooLongJWT := signTestTUIJWT(t, tuiSecret, map[string]any{
		"sub": "usr-long", "org_id": "org-a", "user_id": "usr-long",
		"bundle_tier": "tier_b", "fam": "fam-long",
		"iat": now.Unix(), "exp": now.Add(365 * 24 * time.Hour).Unix(),
	})

	mcpHeaders := [][2]string{
		{"Accept", "application/json, text/event-stream"},
		{"MCP-Protocol-Version", "2025-06-18"},
	}
	call := func(method, path, body, token string, extra ...[2]string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(method, path, strings.NewReader(body))
		if body != "" {
			req.Header.Set("Content-Type", "application/json")
		}
		if token != "" {
			req.Header.Set("Authorization", "Bearer "+token)
		}
		for _, h := range extra {
			req.Header.Set(h[0], h[1])
		}
		rec := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rec, req)
		return rec
	}

	// Missing exp and excessive (>24h) exp are rejected 401.
	for name, tok := range map[string]string{"missing_exp": noExpJWT, "excessive_exp": tooLongJWT} {
		if rec := call(http.MethodPost, "/mcp", crossOrgInit, tok, mcpHeaders...); rec.Code != http.StatusUnauthorized {
			t.Fatalf("%s on /mcp must fail 401, got %d %s", name, rec.Code, rec.Body.String())
		}
		if rec := call(http.MethodPost, "/v1/tools/execute", `{"tool":"github__list_issues","dry_run":false}`, tok); rec.Code != http.StatusUnauthorized {
			t.Fatalf("%s on /v1/tools/execute must fail 401, got %d %s", name, rec.Code, rec.Body.String())
		}
	}

	// Baseline: Bob works on /mcp, /v1/tools/execute, and passes auth on /v1/connectors/github/proxy.
	if rec := call(http.MethodPost, "/mcp", crossOrgInit, bobJWT, mcpHeaders...); rec.Code != http.StatusOK {
		t.Fatalf("baseline bob /mcp=%d %s", rec.Code, rec.Body.String())
	}
	if rec := call(http.MethodPost, "/v1/tools/execute", `{"tool":"github__list_issues","arguments":{},"dry_run":false}`, bobJWT); rec.Code != http.StatusOK {
		t.Fatalf("baseline bob /v1/tools/execute=%d %s", rec.Code, rec.Body.String())
	}

	// 1. Revoke Bob's seat (org-a:usr-bob) via POST /-/bundle/revoke -> immediately blocks all newly admitted routes!
	if rec := call(http.MethodPost, "/-/bundle/revoke", `{"org_id":"org-a","user_id":"usr-bob","revoked":true,"reason":"seat_removed"}`, adminToken); rec.Code != http.StatusOK {
		t.Fatalf("revoke seat failed: %d %s", rec.Code, rec.Body.String())
	}
	for _, tc := range []struct {
		name, method, path, body string
		hdrs                     [][2]string
	}{
		{"mcp", http.MethodPost, "/mcp", crossOrgInit, mcpHeaders},
		{"mcp_vs", http.MethodPost, "/mcp/v/vs_01DEFAULTORGA", crossOrgInit, mcpHeaders},
		{"tools_execute", http.MethodPost, "/v1/tools/execute", `{"tool":"github__list_issues","arguments":{},"dry_run":false}`, nil},
		{"connector_proxy", http.MethodPost, "/v1/connectors/github/proxy", `{"method":"GET","path":"/user"}`, nil},
	} {
		rec := call(tc.method, tc.path, tc.body, bobJWT, tc.hdrs...)
		if rec.Code != http.StatusForbidden || !strings.Contains(rec.Body.String(), "bundle_revoked") {
			t.Fatalf("revoked seat Bob on %s must fail 403 bundle_revoked, got %d %s", tc.name, rec.Code, rec.Body.String())
		}
	}
	// Alice (same org, different seat) is still permitted!
	if rec := call(http.MethodPost, "/v1/tools/execute", `{"tool":"github__list_issues","arguments":{},"dry_run":false}`, aliceJWT); rec.Code != http.StatusOK {
		t.Fatalf("unrevoked Alice must still succeed 200, got %d %s", rec.Code, rec.Body.String())
	}

	// 2. Restore Bob's seat -> Bob succeeds again.
	if rec := call(http.MethodPost, "/-/bundle/revoke", `{"org_id":"org-a","user_id":"usr-bob","revoked":false,"reason":"restored"}`, adminToken); rec.Code != http.StatusOK {
		t.Fatalf("restore seat failed: %d %s", rec.Code, rec.Body.String())
	}
	if rec := call(http.MethodPost, "/v1/tools/execute", `{"tool":"github__list_issues","arguments":{},"dry_run":false}`, bobJWT); rec.Code != http.StatusOK {
		t.Fatalf("restored Bob must succeed 200, got %d %s", rec.Code, rec.Body.String())
	}

	// 3. Revoke entire org (org-a) -> blocks BOTH Alice and Bob across /mcp, /v1/tools/execute, and /v1/connectors/{id}/proxy!
	if rec := call(http.MethodPost, "/-/bundle/revoke", `{"org_id":"org-a","revoked":true,"reason":"org_chargeback"}`, adminToken); rec.Code != http.StatusOK {
		t.Fatalf("revoke org failed: %d %s", rec.Code, rec.Body.String())
	}
	for _, tok := range []string{aliceJWT, bobJWT} {
		if rec := call(http.MethodPost, "/mcp", crossOrgInit, tok, mcpHeaders...); rec.Code != http.StatusForbidden || !strings.Contains(rec.Body.String(), "bundle_revoked") {
			t.Fatalf("org-revoked /mcp must fail 403 bundle_revoked, got %d %s", rec.Code, rec.Body.String())
		}
		if rec := call(http.MethodPost, "/v1/tools/execute", `{"tool":"github__list_issues","arguments":{},"dry_run":false}`, tok); rec.Code != http.StatusForbidden || !strings.Contains(rec.Body.String(), "bundle_revoked") {
			t.Fatalf("org-revoked /v1/tools/execute must fail 403 bundle_revoked, got %d %s", rec.Code, rec.Body.String())
		}
		if rec := call(http.MethodPost, "/v1/connectors/github/proxy", `{"method":"GET","path":"/user"}`, tok); rec.Code != http.StatusForbidden || !strings.Contains(rec.Body.String(), "bundle_revoked") {
			t.Fatalf("org-revoked /v1/connectors/{id}/proxy must fail 403 bundle_revoked, got %d %s", rec.Code, rec.Body.String())
		}
	}

	// 4. Redis outage MUST fail closed 503 on /mcp, /v1/tools/execute, and /v1/connectors/{id}/proxy!
	mr.Close()
	for _, tc := range []struct {
		name, method, path, body string
		hdrs                     [][2]string
	}{
		{"mcp", http.MethodPost, "/mcp", crossOrgInit, mcpHeaders},
		{"tools_execute", http.MethodPost, "/v1/tools/execute", `{"tool":"github__list_issues","arguments":{},"dry_run":false}`, nil},
		{"connector_proxy", http.MethodPost, "/v1/connectors/github/proxy", `{"method":"GET","path":"/user"}`, nil},
	} {
		rec := call(tc.method, tc.path, tc.body, aliceJWT, tc.hdrs...)
		if rec.Code != http.StatusServiceUnavailable {
			t.Fatalf("Redis outage on %s must fail closed 503, got %d %s", tc.name, rec.Code, rec.Body.String())
		}
	}
}

type trackingCreditHolder struct {
	holds atomic.Int32
}

type trackingBudgetHold struct{}

func (trackingBudgetHold) Settle(int64) {}
func (trackingBudgetHold) Void()        {}

func (h *trackingCreditHolder) Hold(_ *mcp.CallContext, _ int64) (mcp.BudgetHold, *mcp.Denial) {
	h.holds.Add(1)
	return trackingBudgetHold{}, nil
}

// P1-2 regression: bundle-only / free-tier TUI JWTs MUST be refused on platform-managed
// paid MCP tools (zero wallet credit holds!) while still permitted on own-credential
// and zero-credit tools, and wallet-fallback TUI JWTs (bundle_then_wallet) ARE permitted.
func TestTUIJWTBundleOnlyRefusedOnBilledManagedToolAllowedOnOwnCred(t *testing.T) {
	srv, _, tuiSecret, adminToken, _ := newTUIMCPBridgeTestServer(t)

	m := srv.MCP()
	managedUp := &adminUpstream{tools: []string{"paid_search", "free_ping"}}
	ownUp := &adminUpstream{tools: []string{"list_issues"}}

	creditHolder := &trackingCreditHolder{}
	deps := *m.Deps()
	deps.ClientFactory = func(cc mcp.ClientConfig) (mcp.UpstreamClient, error) {
		switch cc.URL {
		case "http://managed.example":
			return adminClient{up: managedUp}, nil
		case "http://github.example":
			return adminClient{up: ownUp}, nil
		default:
			return nil, fmt.Errorf("connect %s: %w", cc.URL, syscall.ECONNREFUSED)
		}
	}
	deps.ToolPrices = mcp.NewManagedToolPriceTable(
		mcp.ManagedToolPriceCard{AppID: "paidapp", ToolName: "paid_search", Unit: "call", UpstreamMicrosPerUnit: 4000, BilledMicrosPerUnit: 5000},
		mcp.ManagedToolPriceCard{AppID: "paidapp", ToolName: "free_ping", Unit: "call", UpstreamMicrosPerUnit: 0, BilledMicrosPerUnit: 0},
	)
	deps.Credits = creditHolder
	m.SetDeps(deps)

	putOrg(t, srv, "org-a", `{
		"mcp":{
			"enabled":true,
			"access":{"default":"allow"},
			"servers":{
				"github":{"url":"http://github.example","catalog_ref":"github/vendor-mcp@1.0.0"},
				"paidapp":{"url":"http://managed.example","managed_by_platform":true}
			},
			"virtual_servers":{
				"default":{"id":"vs_01DEFAULTP12","members":["github","paidapp"],"access":{"default_for_org":true}}
			}
		}
	}`)

	deadline := time.Now().Add(3 * time.Second)
	for {
		w := serve(srv, http.MethodGet, "/-/mcp/tools?org_id=org-a", "", "Bearer "+adminToken)
		if strings.Contains(w.Body.String(), "paid_search") && strings.Contains(w.Body.String(), "list_issues") {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("org-a managed pool not ready: %s", w.Body.String())
		}
		time.Sleep(10 * time.Millisecond)
	}

	now := time.Now().UTC()
	freeTierJWT := signTestTUIJWT(t, tuiSecret, map[string]any{
		"sub": "usr-free", "org_id": "org-a", "user_id": "usr-free",
		"bundle_tier": "free", "fam": "fam-free-1",
		"iat": now.Unix(), "exp": now.Add(time.Hour).Unix(),
	})
	bundleOnlyJWT := signTestTUIJWT(t, tuiSecret, map[string]any{
		"sub": "usr-bo", "org_id": "org-a", "user_id": "usr-bo",
		"bundle_tier": "tier_b", "billing_mode": "bundle_only", "fam": "fam-bo-1",
		"iat": now.Unix(), "exp": now.Add(time.Hour).Unix(),
	})
	walletFallbackJWT := signTestTUIJWT(t, tuiSecret, map[string]any{
		"sub": "usr-wf", "org_id": "org-a", "user_id": "usr-wf",
		"bundle_tier": "tier_b", "billing_mode": "bundle_then_wallet", "fam": "fam-wf-1",
		"iat": now.Unix(), "exp": now.Add(time.Hour).Unix(),
	})

	call := func(method, path, body, token string, extra ...[2]string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(method, path, strings.NewReader(body))
		if body != "" {
			req.Header.Set("Content-Type", "application/json")
		}
		req.Header.Set("Authorization", "Bearer "+token)
		for _, h := range extra {
			req.Header.Set(h[0], h[1])
		}
		rec := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rec, req)
		return rec
	}

	// 1. Both free-tier (no billing_mode) and explicit bundle_only TUI JWTs are REFUSED 403 on paid managed tool!
	for name, tok := range map[string]string{"free_tier": freeTierJWT, "bundle_only": bundleOnlyJWT} {
		rec := call(http.MethodPost, "/v1/tools/execute", `{"tool":"paidapp__paid_search","arguments":{},"dry_run":false}`, tok)
		if rec.Code != http.StatusForbidden || !strings.Contains(rec.Body.String(), "bundle_wallet_fallback_disabled") {
			t.Fatalf("%s TUI JWT on paid managed tool must fail 403 bundle_wallet_fallback_disabled, got %d %s", name, rec.Code, rec.Body.String())
		}
	}
	if creditHolder.holds.Load() != 0 {
		t.Fatalf("refused bundle-only TUI JWT MUST take 0 wallet credit holds, got %d", creditHolder.holds.Load())
	}

	// 2. Also verify direct POST /mcp refuses paid managed tool for bundle-only TUI JWT!
	mcpHeaders := [][2]string{
		{"Accept", "application/json, text/event-stream"},
		{"MCP-Protocol-Version", "2025-06-18"},
	}
	initRec := call(http.MethodPost, "/mcp", crossOrgInit, bundleOnlyJWT, mcpHeaders...)
	if initRec.Code != http.StatusOK {
		t.Fatalf("bundle_only /mcp init=%d %s", initRec.Code, initRec.Body.String())
	}
	sessID := initRec.Header().Get("Mcp-Session-Id")
	mcpPaidRec := call(http.MethodPost, "/mcp", `{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"paidapp__paid_search","arguments":{}}}`,
		bundleOnlyJWT, append(mcpHeaders, [2]string{"Mcp-Session-Id", sessID})...)
	if !strings.Contains(mcpPaidRec.Body.String(), "bundle_wallet_fallback_disabled") {
		t.Fatalf("bundle_only /mcp tools/call on paid managed tool must refuse with bundle_wallet_fallback_disabled, got %d %s", mcpPaidRec.Code, mcpPaidRec.Body.String())
	}
	if creditHolder.holds.Load() != 0 {
		t.Fatalf("bundle-only /mcp tools/call MUST take 0 wallet credit holds, got %d", creditHolder.holds.Load())
	}

	// 3. Own-credential tool AND zero-credit managed tool STAY ALLOWED for free/bundle_only TUI JWTs!
	if rec := call(http.MethodPost, "/v1/tools/execute", `{"tool":"github__list_issues","arguments":{},"dry_run":false}`, bundleOnlyJWT); rec.Code != http.StatusOK {
		t.Fatalf("bundle_only TUI JWT on own-credential tool must succeed 200, got %d %s", rec.Code, rec.Body.String())
	}
	if rec := call(http.MethodPost, "/v1/tools/execute", `{"tool":"paidapp__free_ping","arguments":{},"dry_run":false}`, freeTierJWT); rec.Code != http.StatusOK {
		t.Fatalf("free-tier TUI JWT on zero-credit managed tool must succeed 200, got %d %s", rec.Code, rec.Body.String())
	}

	// 4. TUI JWT with billing_mode=bundle_then_wallet IS permitted on the paid managed tool and takes a credit hold!
	if rec := call(http.MethodPost, "/v1/tools/execute", `{"tool":"paidapp__paid_search","arguments":{},"dry_run":false}`, walletFallbackJWT); rec.Code != http.StatusOK {
		t.Fatalf("bundle_then_wallet TUI JWT on paid managed tool must succeed 200, got %d %s", rec.Code, rec.Body.String())
	}
	if creditHolder.holds.Load() != 1 {
		t.Fatalf("bundle_then_wallet TUI JWT must take 1 credit hold, got %d", creditHolder.holds.Load())
	}
}

// P1-5 + P2-3 regression: Full approval hold -> 403 approval_required with valid
// /mcp/approvals/<id> poll_url -> TUI JWT GET /mcp/approvals/<id> -> admin approve ->
// retry POST /v1/tools/execute with top-level approval_id AND with _meta -> 200 OK!
func TestToolsExecuteApprovalHoldPollApproveRetryEndToEnd(t *testing.T) {
	srv, mr, tuiSecret, adminToken, _ := newTUIMCPBridgeTestServer(t)

	rc, err := redisstate.NewClient(redisstate.Config{Address: mr.Addr(), Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = rc.Close() })

	codec, err := mcp.NewStateCodec([]string{"synthetic-p15-approval-codec-secret-key"}, false)
	if err != nil {
		t.Fatal(err)
	}
	manager := mcp.NewApprovalManager(redisstate.NewMCPApprovalStore(rc), codec, nil)

	m := srv.MCP()
	trackedUp := &adminUpstream{tools: []string{"list_issues"}}
	deps := *m.Deps()
	deps.Approvals = manager
	deps.ClientFactory = func(cc mcp.ClientConfig) (mcp.UpstreamClient, error) {
		if cc.URL == "http://github-appr.example" {
			return adminClient{up: trackedUp}, nil
		}
		return nil, fmt.Errorf("connect %s: %w", cc.URL, syscall.ECONNREFUSED)
	}
	m.SetDeps(deps)

	putOrg(t, srv, "org-a", `{
		"mcp":{
			"enabled":true,
			"access":{"default":"allow"},
			"servers":{"github":{"url":"http://github-appr.example","catalog_ref":"github/vendor-mcp@1.0.0"}},
			"virtual_servers":{
				"default":{
					"id":"vs_01APPROVALP15",
					"members":["github"],
					"access":{"default_for_org":true},
					"approval":{"require":"listed","tools":["github/*"]}
				}
			}
		}
	}`)

	deadline := time.Now().Add(3 * time.Second)
	for {
		w := serve(srv, http.MethodGet, "/-/mcp/tools?org_id=org-a", "", "Bearer "+adminToken)
		if strings.Contains(w.Body.String(), "list_issues") {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("org-a approval pool not ready: %s", w.Body.String())
		}
		time.Sleep(10 * time.Millisecond)
	}

	now := time.Now().UTC()
	aliceJWT := signTestTUIJWT(t, tuiSecret, map[string]any{
		"sub": "usr-alice", "org_id": "org-a", "user_id": "usr-alice",
		"bundle_tier": "tier_b", "fam": "fam-appr-1",
		"iat": now.Unix(), "exp": now.Add(time.Hour).Unix(),
	})

	call := func(method, path, body, token string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(method, path, strings.NewReader(body))
		if body != "" {
			req.Header.Set("Content-Type", "application/json")
		}
		req.Header.Set("Authorization", "Bearer "+token)
		rec := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rec, req)
		return rec
	}

	// Step 1: Initial live execute -> HTTP 403 approval_required with valid approval_id & /mcp/approvals/<id> poll_url!
	holdRec := call(http.MethodPost, "/v1/tools/execute", `{"tool":"github__list_issues","arguments":{"repo":"r1"},"dry_run":false}`, aliceJWT)
	if holdRec.Code != http.StatusForbidden {
		t.Fatalf("approval hold must return HTTP 403 (not 202), got %d %s", holdRec.Code, holdRec.Body.String())
	}
	var holdResp struct {
		OK         bool           `json:"ok"`
		Code       string         `json:"code"`
		ApprovalID string         `json:"approval_id"`
		PollURL    string         `json:"poll_url"`
		Metadata   map[string]any `json:"metadata"`
	}
	if err := json.Unmarshal(holdRec.Body.Bytes(), &holdResp); err != nil {
		t.Fatal(err)
	}
	if holdResp.Code != "approval_required" || holdResp.ApprovalID == "" ||
		!strings.HasPrefix(holdResp.PollURL, "/mcp/approvals/") ||
		strings.Contains(holdResp.PollURL, "/v1/tools/execute") {
		t.Fatalf("unexpected approval hold payload: %+v raw=%s", holdResp, holdRec.Body.String())
	}
	trackedUp.mu.Lock()
	callsBefore := len(trackedUp.calls)
	trackedUp.mu.Unlock()
	if callsBefore != 0 {
		t.Fatalf("held tool MUST NOT execute upstream, calls=%d", callsBefore)
	}

	// Step 2 (P2-3): TUI JWT polls GET /mcp/approvals/<id> directly -> 200 pending!
	pollPending := call(http.MethodGet, holdResp.PollURL, "", aliceJWT)
	if pollPending.Code != http.StatusOK || !strings.Contains(pollPending.Body.String(), `"status":"pending"`) {
		t.Fatalf("P2-3: TUI JWT GET %s failed: %d %s", holdResp.PollURL, pollPending.Code, pollPending.Body.String())
	}

	// Step 3: Admin approves the held approval record!
	adminRec, err := manager.Get(context.Background(), "org-a", holdResp.ApprovalID)
	if err != nil {
		t.Fatalf("manager.Get: %v", err)
	}
	decBody := fmt.Sprintf(`{"org_id":"org-a","decision":"approve","actor":"admin-1","args_hash":%q}`, adminRec.ArgsHash)
	decReq := httptest.NewRequest(http.MethodPost, "/-/mcp/approvals/"+holdResp.ApprovalID+"/decision", strings.NewReader(decBody))
	decReq.Header.Set("Content-Type", "application/json")
	decReq.Header.Set("Authorization", "Bearer "+adminToken)
	decRec := httptest.NewRecorder()
	srv.adminRouter.ServeHTTP(decRec, decReq)
	if decRec.Code != http.StatusOK || !strings.Contains(decRec.Body.String(), `"status":"approved"`) {
		t.Fatalf("admin approve failed: %d %s", decRec.Code, decRec.Body.String())
	}

	// Step 4: TUI JWT polls again -> 200 approved!
	pollApproved := call(http.MethodGet, holdResp.PollURL, "", aliceJWT)
	if pollApproved.Code != http.StatusOK || !strings.Contains(pollApproved.Body.String(), `"status":"approved"`) {
		t.Fatalf("poll approved failed: %d %s", pollApproved.Code, pollApproved.Body.String())
	}

	// Step 5: Retry POST /v1/tools/execute with top-level approval_id -> 200 OK & executes upstream once!
	retryBody := fmt.Sprintf(`{"tool":"github__list_issues","arguments":{"repo":"r1"},"dry_run":false,"approval_id":%q}`, holdResp.ApprovalID)
	retryRec := call(http.MethodPost, "/v1/tools/execute", retryBody, aliceJWT)
	if retryRec.Code != http.StatusOK || !strings.Contains(retryRec.Body.String(), `"ok":true`) || !strings.Contains(retryRec.Body.String(), `"text":"ok"`) {
		t.Fatalf("approved retry with top-level approval_id failed: %d %s", retryRec.Code, retryRec.Body.String())
	}
	trackedUp.mu.Lock()
	callsAfter := len(trackedUp.calls)
	trackedUp.mu.Unlock()
	if callsAfter != 1 {
		t.Fatalf("expected exactly 1 upstream execution after approval, got %d", callsAfter)
	}

	// Step 6: Also verify _meta["io.futureagi/approval_id"] retry path + conflicting IDs rejected 400!
	hold2 := call(http.MethodPost, "/v1/tools/execute", `{"tool":"github__list_issues","arguments":{"repo":"r2"},"dry_run":false}`, aliceJWT)
	if hold2.Code != http.StatusForbidden {
		t.Fatalf("second approval hold got %d %s", hold2.Code, hold2.Body.String())
	}
	var hold2Resp struct {
		ApprovalID string `json:"approval_id"`
	}
	_ = json.Unmarshal(hold2.Body.Bytes(), &hold2Resp)
	adminRec2, err := manager.Get(context.Background(), "org-a", hold2Resp.ApprovalID)
	if err != nil {
		t.Fatal(err)
	}
	decReq2 := httptest.NewRequest(http.MethodPost, "/-/mcp/approvals/"+hold2Resp.ApprovalID+"/decision",
		strings.NewReader(fmt.Sprintf(`{"org_id":"org-a","decision":"approve","actor":"admin-1","args_hash":%q}`, adminRec2.ArgsHash)))
	decReq2.Header.Set("Content-Type", "application/json")
	decReq2.Header.Set("Authorization", "Bearer "+adminToken)
	decRec2 := httptest.NewRecorder()
	srv.adminRouter.ServeHTTP(decRec2, decReq2)
	if decRec2.Code != http.StatusOK {
		t.Fatalf("second admin approve failed: %d %s", decRec2.Code, decRec2.Body.String())
	}
	// Conflicting top-level & _meta approval_id -> 400!
	conflictRec := call(http.MethodPost, "/v1/tools/execute",
		fmt.Sprintf(`{"tool":"github__list_issues","arguments":{"repo":"r2"},"dry_run":false,"approval_id":%q,"_meta":{"io.futureagi/approval_id":"other"}}`, hold2Resp.ApprovalID), aliceJWT)
	if conflictRec.Code != http.StatusBadRequest {
		t.Fatalf("conflicting approval_id must fail 400, got %d %s", conflictRec.Code, conflictRec.Body.String())
	}
	// Valid _meta retry -> 200 OK!
	metaRetryRec := call(http.MethodPost, "/v1/tools/execute",
		fmt.Sprintf(`{"tool":"github__list_issues","arguments":{"repo":"r2"},"dry_run":false,"_meta":{"io.futureagi/approval_id":%q}}`, hold2Resp.ApprovalID), aliceJWT)
	if metaRetryRec.Code != http.StatusOK || !strings.Contains(metaRetryRec.Body.String(), `"text":"ok"`) {
		t.Fatalf("approved retry with _meta approval_id failed: %d %s", metaRetryRec.Code, metaRetryRec.Body.String())
	}
}

// P2-2 regression: A virtual server with len(vs.Members) == 0 exposes ZERO servers in GET /v1/key,
// NOT all org servers!
func TestCallerKeyEmptyVirtualServerMembersExposesZeroApps(t *testing.T) {
	srv, _, tuiSecret, _, _ := newTUIMCPBridgeTestServer(t)
	putOrg(t, srv, "org-a", `{
		"mcp":{
			"enabled":true,
			"access":{"default":"allow"},
			"servers":{"github":{"url":"http://github.example","catalog_ref":"github/vendor-mcp@1.0.0"}},
			"virtual_servers":{
				"empty":{"id":"vs_01EMPTYMEM","title":"Empty","members":[],"access":{"default_for_org":true}}
			}
		}
	}`)
	now := time.Now().UTC()
	jwt := signTestTUIJWT(t, tuiSecret, map[string]any{
		"sub": "usr-alice", "org_id": "org-a", "user_id": "usr-alice",
		"bundle_tier": "tier_b", "fam": "fam-empty-vs",
		"iat": now.Unix(), "exp": now.Add(time.Hour).Unix(),
	})
	req := httptest.NewRequest(http.MethodGet, "/v1/key", nil)
	req.Header.Set("Authorization", "Bearer "+jwt)
	rec := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("GET /v1/key status=%d body=%s", rec.Code, rec.Body.String())
	}
	var out struct {
		Data callerKeyInfo `json:"data"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &out); err != nil {
		t.Fatal(err)
	}
	if out.Data.MCP == nil || len(out.Data.MCP.VirtualServers) != 1 || len(out.Data.MCP.ConnectedApps) != 0 {
		t.Fatalf("P2-2: empty vs.Members must expose 0 connected_apps, got %+v", out.Data.MCP)
	}
}

// P2-11 regression: On deployments with BOTH LicenseAuth.Enabled and OSSBundleActive,
// valid HS256 TUI JWTs succeed on /v1/* (never rejected 401 by LicenseAuth), while
// invalid JWTs are still rejected 401!
func TestLicenseAuthAdmitsVerifiedTUIJWTOnV1Routes(t *testing.T) {
	mr := miniredis.RunT(t)
	rc, err := redisstate.NewClient(redisstate.Config{Address: mr.Addr(), Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = rc.Close() })

	priv, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	pubDER, err := x509.MarshalPKIXPublicKey(&priv.PublicKey)
	if err != nil {
		t.Fatal(err)
	}
	pubPEM := string(pem.EncodeToMemory(&pem.Block{Type: "PUBLIC KEY", Bytes: pubDER}))

	const tuiSecret = "license-bridge-tui-jwt-secret-32bytes"
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.LicenseAuth = config.LicenseAuthConfig{Enabled: true, PublicKey: pubPEM}
	cfg.MCP.Enabled = true
	cfg.MCP.PublicURL = "https://gw.example.test"
	cfg.Routing.OSSBundle = config.OSSBundleConfig{
		Enabled:      true,
		Mode:         "serverless",
		TUIJWTSecret: tuiSecret,
		Tiers:        testBundleTierConfigs(),
	}

	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = reg.Close() })

	ks := auth.NewKeyStore(cfg.Auth)
	tenants := tenant.NewStore()
	engine := pipeline.NewEngine(authplugin.New(ks, true))
	srv := New(cfg, "", reg, engine, ks, nil, nil, nil, nil, tenants, nil, rc)
	releaseTestServer(t, srv)
	srv.ready.Store(true)

	now := time.Now().UTC()
	validJWT := signTestTUIJWT(t, tuiSecret, map[string]any{
		"sub": "usr-lic", "org_id": "org-lic", "user_id": "usr-lic",
		"bundle_tier": "tier_b", "fam": "fam-lic-1",
		"iat": now.Unix(), "exp": now.Add(time.Hour).Unix(),
	})

	req := httptest.NewRequest(http.MethodGet, "/v1/key", nil)
	req.Header.Set("Authorization", "Bearer "+validJWT)
	rec := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"key_type":"tui_jwt"`) {
		t.Fatalf("P2-11: valid TUI JWT on GET /v1/key with LicenseAuth enabled must succeed 200, got %d %s", rec.Code, rec.Body.String())
	}

	badReq := httptest.NewRequest(http.MethodGet, "/v1/key", nil)
	badReq.Header.Set("Authorization", "Bearer not.a.jwt")
	badRec := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(badRec, badReq)
	if badRec.Code != http.StatusUnauthorized {
		t.Fatalf("P2-11: invalid JWT with LicenseAuth enabled must still fail 401, got %d %s", badRec.Code, badRec.Body.String())
	}
}
