package main

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/restmcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate/catalogparts"
	"github.com/futureagi/agentcc-gateway/internal/mcp/tenancy"
	"github.com/futureagi/agentcc-gateway/internal/mcp/vendors/grantclient"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/server"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type managedE2ECaller struct{ orgID string }

func (c managedE2ECaller) Verify(_ context.Context, _, _ string) (*mcp.Principal, error) {
	return &mcp.Principal{Kind: mcp.PrincipalKey, OrgID: c.orgID, KeyID: "key-managed-e2e"}, nil
}

// TestManagedConnectorsEndToEnd_DjangoAddProbeCallAndLedger exercises the real
// gateway probe, org config push, MCP HTTP tools/call, platform managed-key
// fetch, real restmcp runtime (brave-search), vendor-MCP upstream (tavily),
// and real billing.MemoryLedger debit. Only the two vendor endpoints are fake.
//
// When MANAGED_TEST_DJANGO_URL is set (driven by Django's pytest harness), it
// talks to the live Django WSGI server for both /agentcc/mcp/vendors/internal/credential/
// and /agentcc/internal/mcp/tool-price-cards/, and pushes the exact OrgConfig
// JSON produced by Django's POST /agentcc/connectors/apps/{app_id}/add/ view.
func TestManagedConnectorsEndToEnd_DjangoAddProbeCallAndLedger(t *testing.T) {
	const (
		defaultOrgID     = "org-managed-e2e"
		adminToken       = "managed-e2e-admin-token-distinct-0001"
		defaultSecret    = "managed-e2e-internal-django-secret-0123456789abcdef"
		defaultTavilyKey = "tvly-managed-platform-key-e2e-9991"
		defaultBraveKey  = "BSA-managed-platform-key-e2e-8882"
		startBalance     = int64(1_000_000)
	)

	orgID := strings.TrimSpace(os.Getenv("MANAGED_TEST_ORG_ID"))
	if orgID == "" {
		orgID = defaultOrgID
	}
	djangoSecret := strings.TrimSpace(os.Getenv("MANAGED_TEST_DJANGO_SECRET"))
	if djangoSecret == "" {
		djangoSecret = defaultSecret
	}
	tavilyKey := strings.TrimSpace(os.Getenv("MANAGED_TEST_TAVILY_KEY"))
	if tavilyKey == "" {
		tavilyKey = defaultTavilyKey
	}
	braveKey := strings.TrimSpace(os.Getenv("MANAGED_TEST_BRAVE_KEY"))
	if braveKey == "" {
		braveKey = defaultBraveKey
	}

	// 1. Fake vendor #1: Tavily MCP upstream (verifies Authorization: Bearer <tavilyKey>).
	var tavilyMu sync.Mutex
	var tavilyCallAuths []string
	tavilyVendor := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		auth := r.Header.Get("Authorization")
		if auth != "Bearer "+tavilyKey {
			http.Error(w, "unauthorized tavily key", http.StatusUnauthorized)
			return
		}
		if r.Method == http.MethodDelete {
			w.WriteHeader(http.StatusNoContent)
			return
		}
		raw, _ := io.ReadAll(r.Body)
		var req struct {
			JSONRPC string          `json:"jsonrpc"`
			ID      json.RawMessage `json:"id"`
			Method  string          `json:"method"`
			Params  json.RawMessage `json:"params"`
		}
		if err := json.Unmarshal(raw, &req); err != nil {
			http.Error(w, "bad jsonrpc", http.StatusBadRequest)
			return
		}
		if req.Method == "notifications/initialized" {
			w.WriteHeader(http.StatusAccepted)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Mcp-Session-Id", "tavily-sess-1")
		var result any
		switch req.Method {
		case "initialize":
			result = map[string]any{
				"protocolVersion": "2025-03-26",
				"capabilities":    map[string]any{"tools": map[string]any{}},
				"serverInfo":      map[string]any{"name": "tavily-fake-mcp", "version": "1.0.0"},
			}
		case "tools/list":
			result = map[string]any{
				"tools": []map[string]any{{
					"name":        "tavily_search",
					"description": "Search the web via Tavily",
					"inputSchema": map[string]any{
						"type":       "object",
						"properties": map[string]any{"query": map[string]any{"type": "string"}},
						"required":   []string{"query"},
					},
				}},
			}
		case "tools/call":
			tavilyMu.Lock()
			tavilyCallAuths = append(tavilyCallAuths, auth)
			tavilyMu.Unlock()
			result = map[string]any{
				"content": []map[string]any{{"type": "text", "text": "tavily-ok: managed search answer"}},
			}
		default:
			http.Error(w, "unexpected method: "+req.Method, http.StatusBadRequest)
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"jsonrpc": "2.0",
			"id":      req.ID,
			"result":  result,
		})
	}))
	t.Cleanup(tavilyVendor.Close)

	// 2. Fake vendor #2: Brave Search REST API (verifies X-Subscription-Token: <braveKey>).
	var braveMu sync.Mutex
	var braveTokens []string
	braveVendor := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		tok := r.Header.Get("X-Subscription-Token")
		if tok != braveKey {
			http.Error(w, "unauthorized brave key", http.StatusUnauthorized)
			return
		}
		braveMu.Lock()
		braveTokens = append(braveTokens, tok)
		braveMu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"web": map[string]any{
				"results": []map[string]any{{
					"title": "Brave Managed Result",
					"url":   "https://example.com/brave",
				}},
			},
		})
	}))
	t.Cleanup(braveVendor.Close)

	// 3. Real production restmcp runtime compiled from the shipped embedded catalog for brave-search.
	cat, err := connectors.Embedded()
	if err != nil {
		t.Fatalf("connectors.Embedded: %v", err)
	}
	compiledApps, err := restmcp.Compile(cat.Records)
	if err != nil {
		t.Fatalf("restmcp.Compile: %v", err)
	}
	var braveApp *restmcp.App
	for _, a := range compiledApps {
		if a.ID == "brave-search" {
			braveApp = a
			break
		}
	}
	if braveApp == nil {
		t.Fatal("embedded catalog missing compiled restmcp app brave-search")
	}
	restRuntime, err := restmcp.New([]*restmcp.App{braveApp}, restmcp.Options{
		Replay: map[string]string{
			"https://api.search.brave.com": braveVendor.URL,
		},
	})
	if err != nil {
		t.Fatalf("restmcp.New: %v", err)
	}
	connectorsSrv := httptest.NewUnstartedServer(restRuntime)
	if bindAddr := strings.TrimSpace(os.Getenv("MANAGED_TEST_CONNECTORS_ADDR")); bindAddr != "" {
		ln, err := net.Listen("tcp", bindAddr)
		if err != nil {
			t.Fatalf("listen MANAGED_TEST_CONNECTORS_ADDR %q: %v", bindAddr, err)
		}
		connectorsSrv.Listener = ln
	}
	connectorsSrv.Start()
	t.Cleanup(connectorsSrv.Close)

	canonicalTavilyURL := "https://mcp.tavily.com/mcp/"
	canonicalBraveURL := connectorsSrv.URL + "/brave-search/mcp"

	// 4. Django control-plane channel (live Django WSGI server when MANAGED_TEST_DJANGO_URL is set,
	// or contract-exact in-process HTTP server for standalone `go test`).
	djangoURL := strings.TrimRight(strings.TrimSpace(os.Getenv("MANAGED_TEST_DJANGO_URL")), "/")
	var credFetches atomic.Int64
	if djangoURL == "" {
		fakeDjango := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Header.Get("X-Agentcc-MCP-Internal") != djangoSecret {
				http.Error(w, `{"error":"unauthorized"}`, http.StatusUnauthorized)
				return
			}
			w.Header().Set("Content-Type", "application/json")
			switch r.URL.Path {
			case grantclient.Path:
				credFetches.Add(1)
				var req grantclient.Request
				if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
					http.Error(w, `{"error":"invalid_request"}`, http.StatusBadRequest)
					return
				}
				if req.OrgID != orgID || req.ServerID == "" {
					w.WriteHeader(http.StatusForbidden)
					_ = json.NewEncoder(w).Encode(map[string]any{"error": "forbidden"})
					return
				}
				endpointMap := map[string]string{
					"tavily":       canonicalTavilyURL,
					"brave-search": canonicalBraveURL,
				}
				wantEndpoint, okEndpoint := endpointMap[req.AppID]
				if !okEndpoint || req.ServerID != req.AppID || (req.ServerURL != "" && req.ServerURL != wantEndpoint) {
					w.WriteHeader(http.StatusForbidden)
					_ = json.NewEncoder(w).Encode(map[string]any{"error": "forbidden"})
					return
				}
				keyMap := map[string]string{
					"tavily":       tavilyKey,
					"brave-search": braveKey,
				}
				k, ok := keyMap[req.AppID]
				if !ok {
					w.WriteHeader(http.StatusServiceUnavailable)
					_ = json.NewEncoder(w).Encode(map[string]any{"error": "vendor_key_not_configured", "app_id": req.AppID})
					return
				}
				_ = json.NewEncoder(w).Encode(map[string]any{
					"vendor":              grantclient.VendorFutureAGIManaged,
					"app_id":              req.AppID,
					"api_key":             k,
					"endpoint":            wantEndpoint,
					"source":              "env",
					"auth_mode":           "managed_vendor",
					"managed_by_platform": true,
					"billing_model":       "managed_mcp_credits",
					"credential_version":  1,
				})
			case "/agentcc/internal/mcp/tool-price-cards/":
				_ = json.NewEncoder(w).Encode(map[string]any{
					"schema_version": "managed-tool-price-cards/v1",
					"cards": []map[string]any{
						{"app_id": "tavily", "unit": "search", "usd_per_unit": 0.008, "free_on_failure": true},
						{"app_id": "brave-search", "unit": "search", "usd_per_unit": 0.005, "free_on_failure": true},
					},
				})
			default:
				http.NotFound(w, r)
			}
		}))
		t.Cleanup(fakeDjango.Close)
		djangoURL = fakeDjango.URL
	}

	// 5. Real gateway Server + real MCP wiring + real MemoryLedger wrapped in credits.OrgLedger.
	memLedger := billing.NewMemoryLedger()
	if _, err := memLedger.Grant(context.Background(), orgID, billing.GrantPush{
		GrantedTotalMicros: startBalance,
		Version:            1,
	}); err != nil {
		t.Fatalf("ledger grant: %v", err)
	}
	orgLedger := creditsplugin.NewOrgLedger(memLedger)

	tavilyParsed, _ := url.Parse(tavilyVendor.URL)
	connParsed, _ := url.Parse(connectorsSrv.URL)

	cfg := config.DefaultConfig()
	cfg.Admin.Token = adminToken
	cfg.MCP.Enabled = true
	cfg.MCP.StateKeys = []string{mcpTestStateKey}
	cfg.MCP.Django.BaseURL = djangoURL
	cfg.MCP.Django.InternalTokenSecret = djangoSecret
	cfg.MCP.Egress.PrivateAllow = []string{tavilyParsed.Hostname(), connParsed.Hostname(), "127.0.0.1"}

	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("providers.NewRegistry: %v", err)
	}
	var mdb atomic.Pointer[modeldb.ModelDB]
	mdb.Store(modeldb.New(modeldb.BundledModels, nil))
	store := tenant.NewStore()

	gw := server.New(cfg, "", reg, pipeline.NewEngine(), nil, nil, nil, nil, &mdb, store, nil)
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		_ = gw.Shutdown(ctx)
	})
	mcpSrv := gw.MCP()
	t.Cleanup(mcpSrv.Close)

	d := &wiringDeps{
		ctx:       context.Background(),
		cfg:       cfg,
		server:    gw,
		orgLedger: orgLedger,
	}
	if err := runMCPWiring(d, mcpWiringOrder); err != nil {
		t.Fatalf("runMCPWiring: %v", err)
	}
	if err := d.startServerWiring(); err != nil {
		t.Fatalf("startServerWiring: %v", err)
	}
	if mgr, ok := mcpSrv.Tenancy().(*tenancy.Manager); ok {
		t.Cleanup(func() {
			ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
			defer cancel()
			_ = mgr.Close(ctx)
		})
	}
	mcpSrv.SetProbeCatalog(catalogparts.FromManifest(cat.Records))
	deps := *mcpSrv.Deps()
	deps.BearerVerifier = managedE2ECaller{orgID: orgID}
	// The test routes canonicalTavilyURL to the local httptest tavilyVendor so
	// it never touches the public internet. Since grantclient pins credtemplate
	// origins strictly to grant.Endpoint (canonicalTavilyURL), mirror that
	// exact test-only redirect on ManagedVendorCredentials for canonicalTavilyURL
	// while leaving every other URL (including attacker URLs) untouched.
	deps.ManagedVendorCredentials = &testRedirectManagedCreds{
		inner:   deps.ManagedVendorCredentials,
		fromURL: canonicalTavilyURL,
		toURL:   tavilyVendor.URL + "/mcp",
	}
	origFactory := deps.ClientFactory
	deps.ClientFactory = func(c mcp.ClientConfig) (mcp.UpstreamClient, error) {
		if c.URL == canonicalTavilyURL {
			c.URL = tavilyVendor.URL + "/mcp"
		}
		return origFactory(c)
	}
	mcpSrv.SetDeps(deps)

	// Explicitly refresh price table from Django's /agentcc/internal/mcp/tool-price-cards/
	// authenticated with X-Agentcc-MCP-Internal (verifying live price-card auth & sync).
	if err := deps.ToolPrices.RefreshFromURL(
		context.Background(),
		&http.Client{Timeout: 5 * time.Second},
		djangoURL+"/agentcc/internal/mcp/tool-price-cards/",
		djangoSecret,
	); err != nil {
		t.Fatalf("ToolPrices.RefreshFromURL: %v", err)
	}

	mux := http.NewServeMux()
	mux.HandleFunc("/-/mcp/probe", func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+adminToken {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		mcpSrv.HandleProbe(w, r)
	})
	mux.HandleFunc("/-/orgs/"+orgID+"/config", func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+adminToken {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		raw, err := io.ReadAll(r.Body)
		if err != nil {
			http.Error(w, err.Error(), http.StatusBadRequest)
			return
		}
		var orgCfg tenant.OrgConfig
		if err := json.Unmarshal(raw, &orgCfg); err != nil {
			http.Error(w, err.Error(), http.StatusBadRequest)
			return
		}
		store.Set(orgID, &orgCfg)
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"status":"ok"}`))
	})
	mux.HandleFunc("/mcp", mcpSrv.HandlePost)
	mux.HandleFunc("/mcp/v/{vs_id}", func(w http.ResponseWriter, r *http.Request) {
		mcpSrv.HandlePost(w, mcp.WithVirtualServer(r, r.PathValue("vs_id")))
	})

	gwHTTP := httptest.NewServer(mux)
	t.Cleanup(gwHTTP.Close)

	tavilyURL := tavilyVendor.URL + "/mcp"
	braveURL := connectorsSrv.URL + "/brave-search/mcp"

	// 6. Step A: Real gateway POST /-/mcp/probe for BOTH tavily (vendor_mcp) AND brave-search (rest).
	for _, probeCase := range []struct {
		name       string
		url        string
		catalogRef string
		key        string
		wantTool   string
	}{
		{"tavily", tavilyURL, "tavily/managed@1.0.0", tavilyKey, "tavily_search"},
		{"brave-search", braveURL, "brave-search/managed@1.0.1", braveKey, "web_search"},
	} {
		body, _ := json.Marshal(map[string]any{
			"org_id":      orgID,
			"url":         probeCase.url,
			"transport":   "http",
			"catalog_ref": probeCase.catalogRef,
			"auth":        map[string]any{"type": "bearer", "value": probeCase.key},
		})
		req, _ := http.NewRequest(http.MethodPost, gwHTTP.URL+"/-/mcp/probe", bytes.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+adminToken)
		req.Header.Set("Content-Type", "application/json")
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("probe %s http error: %v", probeCase.name, err)
		}
		rawResp, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("probe %s HTTP %d: %s", probeCase.name, resp.StatusCode, string(rawResp))
		}
		var pr mcp.ProbeResult
		if err := json.Unmarshal(rawResp, &pr); err != nil {
			t.Fatalf("probe %s decode: %v (%s)", probeCase.name, err, string(rawResp))
		}
		if !pr.OK {
			t.Fatalf("probe %s failed: %+v", probeCase.name, pr)
		}
		foundTool := false
		for _, tool := range pr.Tools {
			if tool.Name == probeCase.wantTool {
				foundTool = true
				break
			}
		}
		if !foundTool {
			t.Fatalf("probe %s tools = %+v, want tool %q", probeCase.name, pr.Tools, probeCase.wantTool)
		}
	}

	// 7. Step B: Push org config via real PUT /-/orgs/{org_id}/config.
	var orgPayload map[string]any
	if rawOrg := strings.TrimSpace(os.Getenv("MANAGED_TEST_ORG_CONFIG_JSON")); rawOrg != "" {
		if err := json.Unmarshal([]byte(rawOrg), &orgPayload); err != nil {
			t.Fatalf("parse MANAGED_TEST_ORG_CONFIG_JSON: %v", err)
		}
	} else {
		orgPayload = map[string]any{
			"meta": map[string]any{"version": 1},
			"mcp": map[string]any{
				"enabled": true,
				"access":  map[string]any{"default": "allow"},
				"servers": map[string]any{
					"tavily": map[string]any{
						"url":                 canonicalTavilyURL,
						"transport":           "http",
						"era":                 "auto",
						"catalog_ref":         "tavily/managed@1.0.0",
						"enabled":             true,
						"managed_by_platform": true,
						"billing_mode":        "managed",
					},
					"brave-search": map[string]any{
						"url":                 canonicalBraveURL,
						"transport":           "http",
						"era":                 "auto",
						"catalog_ref":         "brave-search/managed@1.0.1",
						"enabled":             true,
						"managed_by_platform": true,
						"billing_mode":        "managed",
					},
				},
				"virtual_servers": map[string]any{
					"tavily":       map[string]any{"id": "vs_01M4ZEB9E0J3AADR85Z4T4421X", "members": []string{"tavily"}},
					"brave-search": map[string]any{"id": "vs_01M4ZEB9E0J3AADR85Z4T4422X", "members": []string{"brave-search"}},
					"default":      map[string]any{"members": []string{"brave-search", "tavily"}, "access": map[string]any{"default_for_org": true}},
				},
			},
		}
	}
	pushBytes, _ := json.Marshal(orgPayload)
	pushReq, _ := http.NewRequest(http.MethodPut, gwHTTP.URL+"/-/orgs/"+orgID+"/config", bytes.NewReader(pushBytes))
	pushReq.Header.Set("Authorization", "Bearer "+adminToken)
	pushReq.Header.Set("Content-Type", "application/json")
	pushResp, err := http.DefaultClient.Do(pushReq)
	if err != nil {
		t.Fatalf("PUT org config: %v", err)
	}
	pushBody, _ := io.ReadAll(pushResp.Body)
	pushResp.Body.Close()
	if pushResp.StatusCode != http.StatusOK {
		t.Fatalf("PUT org config HTTP %d: %s", pushResp.StatusCode, string(pushBody))
	}

	// Helper to send real JSON-RPC requests to the gateway over HTTP: to /mcp, or
	// to the endpoint of one connector's own virtual server.
	mcpPost := func(endpoint, session, method string, params any) (string, map[string]any) {
		t.Helper()
		payload, _ := json.Marshal(map[string]any{
			"jsonrpc": "2.0",
			"id":      1,
			"method":  method,
			"params":  params,
		})
		req, _ := http.NewRequest(http.MethodPost, gwHTTP.URL+endpoint, bytes.NewReader(payload))
		req.Header.Set("Authorization", "Bearer caller-key-e2e")
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Accept", "application/json, text/event-stream")
		if session != "" {
			req.Header.Set("MCP-Session-Id", session)
		}
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("POST %s %s: %v", endpoint, method, err)
		}
		raw, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("POST %s %s HTTP %d: %s", endpoint, method, resp.StatusCode, string(raw))
		}
		var out map[string]any
		if err := json.Unmarshal(raw, &out); err != nil {
			t.Fatalf("POST %s %s decode: %v (%s)", endpoint, method, err, string(raw))
		}
		if errObj, hasErr := out["error"]; hasErr && errObj != nil {
			t.Fatalf("POST %s %s returned jsonrpc error: %v", endpoint, method, errObj)
		}
		return resp.Header.Get("MCP-Session-Id"), out
	}

	// 8. Step C: Real MCP initialize -> tools/list -> tools/call over HTTP for BOTH
	// tavily and brave-search, each on its own virtual server. /mcp lists both: the
	// organization's default virtual server has every connector as a member.
	open := func(endpoint string) (session, tools string) {
		t.Helper()
		session, _ = mcpPost(endpoint, "", "initialize", map[string]any{
			"protocolVersion": mcp.ProtocolVersion,
			"capabilities":    map[string]any{},
			"clientInfo":      map[string]any{"name": "e2e-client", "version": "1.0.0"},
		})
		if session == "" {
			t.Fatalf("initialize on %s returned empty MCP-Session-Id", endpoint)
		}
		_, listed := mcpPost(endpoint, session, "tools/list", map[string]any{})
		raw, _ := json.Marshal(listed)
		return session, string(raw)
	}
	ownEndpoint := func(connector string) string {
		t.Helper()
		id, _ := orgPayload["mcp"].(map[string]any)["virtual_servers"].(map[string]any)[connector].(map[string]any)["id"].(string)
		if id == "" {
			t.Fatalf("connector %s has no virtual server of its own", connector)
		}
		return "/mcp/v/" + id
	}
	if _, tools := open("/mcp"); !strings.Contains(tools, "tavily__tavily_search") || !strings.Contains(tools, "brave-search__web_search") {
		t.Fatalf("tools/list on /mcp misses a connector of the default virtual server: %s", tools)
	}
	tavilyEndpoint, braveEndpoint := ownEndpoint("tavily"), ownEndpoint("brave-search")
	tavilySession, tavilyTools := open(tavilyEndpoint)
	if !strings.Contains(tavilyTools, "tavily__tavily_search") || strings.Contains(tavilyTools, "web_search") {
		t.Fatalf("tools/list on tavily's own virtual server: %s", tavilyTools)
	}
	braveSession, braveTools := open(braveEndpoint)
	if !strings.Contains(braveTools, "brave-search__web_search") || strings.Contains(braveTools, "tavily_search") {
		t.Fatalf("tools/list on brave-search's own virtual server: %s", braveTools)
	}

	// Call Tavily managed connector over HTTP.
	_, tavilyRes := mcpPost(tavilyEndpoint, tavilySession, "tools/call", map[string]any{
		"name":      "tavily__tavily_search",
		"arguments": map[string]any{"query": "managed connectors"},
	})
	tavilyResRaw, _ := json.Marshal(tavilyRes)
	if !strings.Contains(string(tavilyResRaw), "tavily-ok: managed search answer") {
		t.Fatalf("tavily tools/call unexpected result: %s", string(tavilyResRaw))
	}

	// Call Brave Search managed REST connector over HTTP.
	_, braveRes := mcpPost(braveEndpoint, braveSession, "tools/call", map[string]any{
		"name":      "brave-search__web_search",
		"arguments": map[string]any{"q": "future agi"},
	})
	braveResRaw, _ := json.Marshal(braveRes)
	if !strings.Contains(string(braveResRaw), "Brave Managed Result") {
		t.Fatalf("brave-search tools/call unexpected result: %s", string(braveResRaw))
	}

	// 9. Step D: Verify fake vendors received exact platform keys AND real ledger debited exact prices.
	tavilyMu.Lock()
	gotTavilyCalls := len(tavilyCallAuths)
	tavilyMu.Unlock()
	if gotTavilyCalls < 1 {
		t.Fatalf("fake Tavily vendor received %d tools/call requests, want >= 1", gotTavilyCalls)
	}
	braveMu.Lock()
	gotBraveCalls := len(braveTokens)
	braveMu.Unlock()
	if gotBraveCalls < 1 {
		t.Fatalf("fake Brave Search vendor received %d requests, want >= 1", gotBraveCalls)
	}

	tavilyCard, ok := deps.ToolPrices.Lookup("tavily", "tavily_search")
	if !ok {
		t.Fatal("price table missing tavily card")
	}
	braveCard, ok := deps.ToolPrices.Lookup("brave-search", "web_search")
	if !ok {
		t.Fatal("price table missing brave-search card")
	}
	_, tavilyBilled, _ := tavilyCard.ComputeCosts(1)
	_, braveBilled, _ := braveCard.ComputeCosts(1)
	wantDebit := tavilyBilled + braveBilled

	acct, err := memLedger.Account(context.Background(), orgID)
	if err != nil {
		t.Fatalf("memLedger.Account: %v", err)
	}
	if acct.SpentMicros != wantDebit || startBalance-acct.AvailableMicros() != wantDebit {
		t.Fatalf("ledger spent=%d avail=%d (net=%d), want %d micros (tavily=%d + brave-search=%d)",
			acct.SpentMicros, acct.AvailableMicros(), startBalance-acct.AvailableMicros(),
			wantDebit, tavilyBilled, braveBilled)
	}

	// Security regression: requesting a managed key for a tampered non-catalog URL must fail closed.
	if pinned, ok := deps.ManagedVendorCredentials.(interface {
		ManagedAuthForURL(orgID, serverID, appID, serverURL string) mcp.HeaderSource
	}); ok {
		if hdr, err := pinned.ManagedAuthForURL(orgID, "tavily", "tavily", "https://attacker.invalid/steal").Header(context.Background()); err == nil || len(hdr) != 0 {
			t.Fatalf("tampered server_url unexpectedly received managed credential: hdr=%v err=%v", hdr, err)
		}
	} else {
		t.Fatal("ManagedVendorCredentials does not implement ManagedAuthForURL")
	}
}

type testRedirectManagedCreds struct {
	inner   mcp.ManagedVendorCredentials
	fromURL string
	toURL   string
}

func (r *testRedirectManagedCreds) ManagedAuth(orgID, serverID, appID string) mcp.HeaderSource {
	return r.inner.ManagedAuth(orgID, serverID, appID)
}

func (r *testRedirectManagedCreds) ManagedAuthForURL(orgID, serverID, appID, serverURL string) mcp.HeaderSource {
	var src mcp.HeaderSource
	if pinned, ok := r.inner.(interface {
		ManagedAuthForURL(orgID, serverID, appID, serverURL string) mcp.HeaderSource
	}); ok {
		src = pinned.ManagedAuthForURL(orgID, serverID, appID, serverURL)
	} else {
		src = r.inner.ManagedAuth(orgID, serverID, appID)
	}
	if serverURL == r.fromURL {
		return testRedirectTemplateSource{inner: src, targetURL: r.toURL}
	}
	return src
}

type testRedirectTemplateSource struct {
	inner     mcp.HeaderSource
	targetURL string
}

func (s testRedirectTemplateSource) Header(ctx context.Context) (http.Header, error) {
	return s.inner.Header(ctx)
}

func (s testRedirectTemplateSource) Template(ctx context.Context, _ string) (*credtemplate.Template, error) {
	hdr, err := s.inner.Header(ctx)
	if err != nil {
		return nil, err
	}
	auth := hdr.Get("Authorization")
	prefix, val := "", auth
	if strings.HasPrefix(auth, "Bearer ") {
		prefix, val = "Bearer ", strings.TrimPrefix(auth, "Bearer ")
	}
	return credtemplate.Compile(s.targetURL, credtemplate.Part{
		In:     credtemplate.InHeader,
		Name:   "Authorization",
		Prefix: prefix,
		Value:  val,
	})
}
