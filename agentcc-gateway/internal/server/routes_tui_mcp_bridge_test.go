package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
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
	execRec := call(http.MethodPost, "/v1/tools/execute", `{"tool":"github__list_issues","arguments":{}}`, aliceJWT)
	if execRec.Code != http.StatusOK || !strings.Contains(execRec.Body.String(), `"text":"ok"`) {
		t.Fatalf("TUI JWT /v1/tools/execute=%d %s", execRec.Code, execRec.Body.String())
	}
	// Unlinked TUI user receives structured 401 auth_required with connect_url & next_command!
	unlinkedRec := call(http.MethodPost, "/v1/tools/execute", `{"tool":"github__list_issues","arguments":{}}`, unlinkedJWT)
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
