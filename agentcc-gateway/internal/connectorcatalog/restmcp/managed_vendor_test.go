package restmcp

import (
	"encoding/base64"
	"net/http"
	"strings"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

func TestCompileAndExtractManagedVendorCredential(t *testing.T) {
	spec, err := compileCredential("brave-search", []string{"search.brave.com"}, manifest.Auth{
		Kind: manifest.AuthManagedVendor,
	})
	if err != nil {
		t.Fatalf("compileCredential(managed_vendor): %v", err)
	}
	if !spec.bearer {
		t.Fatalf("expected managed_vendor spec to accept bearer platform credential")
	}

	// Request with platform bearer key succeeds and scrubs the secret.
	req := httptest.NewRequest(http.MethodPost, "https://connectors.test/brave-search/mcp", nil)
	req.Header.Set("Authorization", "Bearer BSA-managed-platform-key-12345")
	cred, ch := spec.extract(req)
	if ch != nil || cred == nil {
		t.Fatalf("extract with bearer failed: cred=%v challenge=%+v", cred, ch)
	}
	if got := cred.header.Get("Authorization"); got != "Bearer BSA-managed-platform-key-12345" {
		t.Fatalf("Authorization = %q", got)
	}
	if scrubbed := cred.scrub("leak BSA-managed-platform-key-12345 here"); scrubbed != "leak [redacted] here" {
		t.Fatalf("scrub did not redact managed key: %q", scrubbed)
	}

	// Missing bearer fails closed with a challenge.
	reqNoAuth := httptest.NewRequest(http.MethodPost, "https://connectors.test/brave-search/mcp", nil)
	if cred, ch := spec.extract(reqNoAuth); cred != nil || ch == nil {
		t.Fatalf("expected challenge when Authorization header missing, got cred=%v ch=%+v", cred, ch)
	}
}


func TestCompileAndExtractNoAuthRESTCredential(t *testing.T) {
	spec, err := compileCredential("arxiv", []string{"export.arxiv.org"}, manifest.Auth{
		Kind: manifest.AuthNone,
	})
	if err != nil {
		t.Fatalf("compileCredential(none): %v", err)
	}
	if !spec.noAuth {
		t.Fatalf("expected noAuth spec")
	}
	req := httptest.NewRequest(http.MethodPost, "https://connectors.test/arxiv/mcp", nil)
	cred, ch := spec.extract(req)
	if ch != nil || cred == nil {
		t.Fatalf("extract(none) failed: cred=%v ch=%+v", cred, ch)
	}
	if len(cred.header) != 0 || len(cred.query) != 0 {
		t.Fatalf("expected empty credential for none auth, got header=%v query=%v", cred.header, cred.query)
	}
}

func TestCompileAndExtractStandaloneManagedVendorCredentialParts(t *testing.T) {
	specHeader, err := compileCredential("serper", []string{"google.serper.dev"}, manifest.Auth{
		Kind: manifest.AuthManagedVendor,
		CredentialParts: []manifest.CredentialPart{
			{In: "header", Name: "X-API-KEY", Secret: true},
		},
	})
	if err != nil {
		t.Fatalf("compileCredential(managed_vendor header): %v", err)
	}
	req := httptest.NewRequest(http.MethodPost, "https://connectors.test/serper/mcp", nil)
	req.Header.Set("Authorization", "Bearer serper-platform-secret-999")
	cred, ch := specHeader.extract(req)
	if ch != nil || cred == nil {
		t.Fatalf("extract standalone managed header failed: cred=%v ch=%+v", cred, ch)
	}
	if got := cred.header.Get("X-API-KEY"); got != "serper-platform-secret-999" {
		t.Fatalf("X-API-KEY = %q", got)
	}
	if scrubbed := cred.scrub("error with serper-platform-secret-999"); scrubbed != "error with [redacted]" {
		t.Fatalf("scrub failed: %q", scrubbed)
	}

	specQuery, err := compileCredential("alphavantage", []string{"www.alphavantage.co"}, manifest.Auth{
		Kind: manifest.AuthManagedVendor,
		CredentialParts: []manifest.CredentialPart{
			{In: "query", Name: "apikey", Secret: true},
		},
	})
	if err != nil {
		t.Fatalf("compileCredential(managed_vendor query): %v", err)
	}
	reqQ := httptest.NewRequest(http.MethodPost, "https://connectors.test/alphavantage/mcp", nil)
	reqQ.Header.Set("Authorization", "Bearer av-platform-secret-777")
	credQ, chQ := specQuery.extract(reqQ)
	if chQ != nil || credQ == nil {
		t.Fatalf("extract standalone managed query failed: cred=%v ch=%+v", credQ, chQ)
	}
	if got := credQ.query.Get("apikey"); got != "av-platform-secret-777" {
		t.Fatalf("query apikey = %q", got)
	}
}

func TestManagedBearerFallbackBasicLiteralUser(t *testing.T) {
	spec, err := compileCredential("mailgun", []string{"api.mailgun.net"}, manifest.Auth{
		Kind: manifest.AuthManagedVendor,
		CredentialParts: []manifest.CredentialPart{
			{In: "header", Name: "X-Mailgun-API-Key", Secret: true, BasicUser: "api"},
		},
	})
	if err != nil {
		t.Fatalf("compileCredential(managed_vendor basicUser): %v", err)
	}
	req := httptest.NewRequest(http.MethodPost, "https://connectors.test/mailgun/mcp", nil)
	req.Header.Set("Authorization", "Bearer mg-platform-key-555")
	cred, ch := spec.extract(req)
	if ch != nil || cred == nil {
		t.Fatalf("extract basicUser managed failed: cred=%v ch=%+v", cred, ch)
	}
	want := "Basic " + base64.StdEncoding.EncodeToString([]byte("api:mg-platform-key-555"))
	if got := cred.header.Get("Authorization"); got != want {
		t.Fatalf("Authorization = %q, want %q", got, want)
	}
	if scrubbed := cred.scrub("leak mg-platform-key-555"); strings.Contains(scrubbed, "mg-platform-key-555") {
		t.Fatalf("scrub failed: %q", scrubbed)
	}
}


func TestNoAuthRESTServerServesInitializeAndToolsListAndRefusesAuthDowngrade(t *testing.T) {
	app, prov := gmailCopy(t)
	app.ID = "arxiv"
	app.Name = "arXiv"
	app.Vendor.Name = "arXiv"
	app.Vendor.Domains = []string{"export.arxiv.org"}
	prov.App = "arxiv"
	prov.Transport.URL = "https://{connectorsHost}/arxiv/mcp"
	prov.Auth = manifest.Auth{Kind: manifest.AuthNone}
	tool := toolNamed(t, prov, "get_profile")
	tool.Name = "search_papers"
	tool.Operation.Path = "/api/query"
	editSchema(t, tool, func(m map[string]any) {
		m["x-origin"] = "https://export.arxiv.org"
	})
	prov.Tools.Items = []manifest.Tool{*tool}
	prov.GeneratedTools = nil

	compiled, err := Compile(&manifest.Catalog{Apps: []*manifest.App{app}})
	if err != nil {
		t.Fatalf("Compile(none): %v", err)
	}
	srv, err := New(compiled, Options{})
	if err != nil {
		t.Fatalf("New: %v", err)
	}

	// initialize without Authorization header -> 200
	initReq := httptest.NewRequest(http.MethodPost, "http://connectors.test/arxiv/mcp", strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"test","version":"1.0"}}}`))
	initReq.Header.Set("Content-Type", "application/json")
	initReq.Header.Set("Accept", "application/json, text/event-stream")
	w := httptest.NewRecorder()
	srv.ServeHTTP(w, initReq)
	if w.Code != http.StatusOK {
		t.Fatalf("initialize status = %d, body = %s", w.Code, w.Body.String())
	}

	// tools/list without Authorization header -> 200 with search_papers
	listReq := httptest.NewRequest(http.MethodPost, "http://connectors.test/arxiv/mcp", strings.NewReader(`{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}`))
	listReq.Header.Set("Content-Type", "application/json")
	listReq.Header.Set("Accept", "application/json, text/event-stream")
	listReq.Header.Set("Mcp-Protocol-Version", "2025-11-25")
	w2 := httptest.NewRecorder()
	srv.ServeHTTP(w2, listReq)
	if w2.Code != http.StatusOK || !strings.Contains(w2.Body.String(), "search_papers") {
		t.Fatalf("tools/list status = %d, body = %s", w2.Code, w2.Body.String())
	}

	// Duplicate path with none + api_key must be refused (never downgrade auth).
	sibling := *prov
	sibling.ID = "api-key-sibling"
	sibling.Auth = manifest.Auth{
		Kind: manifest.AuthAPIKey,
		CredentialParts: []manifest.CredentialPart{
			{In: "header", Name: "X-API-Key", Secret: true},
		},
	}
	app.Providers = []*manifest.Provider{prov, &sibling}
	if _, err := Compile(&manifest.Catalog{Apps: []*manifest.App{app}}); err == nil || !strings.Contains(err.Error(), "already served") {
		t.Fatalf("expected duplicate path refusal for none+api_key, got err=%v", err)
	}
}

func TestManagedBearerFallbackEnforcesManagedToolAllowlist(t *testing.T) {
	// Build a dual-REST app (BYO api_key has 2 tools: safe_list + account_leak;
	// managed_vendor has ONLY safe_list) and verify managedBearerFallback
	// strictly restricts tools/list and tools/call to safe_list.
	app, byo := gmailCopy(t)
	app.ID = "elevenlabs"
	app.Name = "ElevenLabs"
	app.Vendor.Name = "ElevenLabs"
	app.Vendor.Domains = []string{"api.elevenlabs.io"}

	byo.ID = "futureagi-rest"
	byo.App = "elevenlabs"
	byo.Transport.URL = "https://{connectorsHost}/elevenlabs/mcp"
	byo.Auth = manifest.Auth{
		Kind: manifest.AuthAPIKey,
		CredentialParts: []manifest.CredentialPart{
			{In: "header", Name: "xi-api-key", Secret: true},
		},
	}
	safeTool := *toolNamed(t, byo, "get_profile")
	safeTool.Name = "list_models"
	safeTool.Operation.Path = "/v1/models"
	editSchema(t, &safeTool, func(m map[string]any) {
		m["x-origin"] = "https://api.elevenlabs.io"
	})
	leakTool := *toolNamed(t, byo, "get_profile")
	leakTool.Name = "get_user_info"
	leakTool.Operation.Path = "/v1/user"
	editSchema(t, &leakTool, func(m map[string]any) {
		m["x-origin"] = "https://api.elevenlabs.io"
	})
	byo.Tools.Items = []manifest.Tool{safeTool, leakTool}
	byo.GeneratedTools = nil

	managed := *byo
	managed.ID = "managed"
	managed.Auth = manifest.Auth{Kind: manifest.AuthManagedVendor}
	managed.Tools.Items = []manifest.Tool{safeTool}
	managed.GeneratedTools = nil

	app.Providers = []*manifest.Provider{byo, &managed}
	compiled, err := Compile(&manifest.Catalog{Apps: []*manifest.App{app}})
	if err != nil {
		t.Fatalf("Compile(dual rest): %v", err)
	}
	srv, err := New(compiled, Options{})
	if err != nil {
		t.Fatalf("New: %v", err)
	}

	// 1. Managed platform Bearer request sees ONLY list_models in tools/list.
	listManaged := httptest.NewRequest(http.MethodPost, "http://connectors.test/elevenlabs/mcp",
		strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}`))
	listManaged.Header.Set("Content-Type", "application/json")
	listManaged.Header.Set("Accept", "application/json, text/event-stream")
	listManaged.Header.Set("Mcp-Protocol-Version", "2025-11-25")
	listManaged.Header.Set("Authorization", "Bearer platform-managed-key-secret")
	w := httptest.NewRecorder()
	srv.ServeHTTP(w, listManaged)
	if w.Code != http.StatusOK {
		t.Fatalf("managed tools/list status=%d body=%s", w.Code, w.Body.String())
	}
	if !strings.Contains(w.Body.String(), "list_models") {
		t.Fatalf("managed tools/list missing list_models: %s", w.Body.String())
	}
	if strings.Contains(w.Body.String(), "get_user_info") {
		t.Fatalf("SECURITY LEAK: managed tools/list exposed BYO-only get_user_info: %s", w.Body.String())
	}

	// 2. Managed platform Bearer tools/call for get_user_info is refused as unknown tool.
	callLeak := httptest.NewRequest(http.MethodPost, "http://connectors.test/elevenlabs/mcp",
		strings.NewReader(`{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"get_user_info","arguments":{}}}`))
	callLeak.Header.Set("Content-Type", "application/json")
	callLeak.Header.Set("Accept", "application/json, text/event-stream")
	callLeak.Header.Set("Mcp-Protocol-Version", "2025-11-25")
	callLeak.Header.Set("Authorization", "Bearer platform-managed-key-secret")
	wCall := httptest.NewRecorder()
	srv.ServeHTTP(wCall, callLeak)
	if wCall.Code != http.StatusOK || !strings.Contains(wCall.Body.String(), "unknown tool") {
		t.Fatalf("SECURITY LEAK: managed tools/call did not reject get_user_info: status=%d body=%s", wCall.Code, wCall.Body.String())
	}

	// 3. BYO xi-api-key request still sees both tools.
	listBYO := httptest.NewRequest(http.MethodPost, "http://connectors.test/elevenlabs/mcp",
		strings.NewReader(`{"jsonrpc":"2.0","id":3,"method":"tools/list","params":{}}`))
	listBYO.Header.Set("Content-Type", "application/json")
	listBYO.Header.Set("Accept", "application/json, text/event-stream")
	listBYO.Header.Set("Mcp-Protocol-Version", "2025-11-25")
	listBYO.Header.Set("xi-api-key", "user-byo-key-12345")
	wBYO := httptest.NewRecorder()
	srv.ServeHTTP(wBYO, listBYO)
	if wBYO.Code != http.StatusOK || !strings.Contains(wBYO.Body.String(), "list_models") || !strings.Contains(wBYO.Body.String(), "get_user_info") {
		t.Fatalf("BYO tools/list missing expected tools: status=%d body=%s", wBYO.Code, wBYO.Body.String())
	}
}

func TestCompileRefusesAuthorizationHeaderBYOWithNarrowedManagedTools(t *testing.T) {
	app, byo := gmailCopy(t)
	app.ID = "shared-auth-demo"
	app.Name = "SharedAuthDemo"
	app.Vendor.Name = "SharedAuthDemo"
	app.Vendor.Domains = []string{"api.sharedauth.test"}

	byo.ID = "futureagi-rest"
	byo.App = "shared-auth-demo"
	byo.Transport.URL = "https://{connectorsHost}/shared-auth-demo/mcp"
	byo.Auth = manifest.Auth{
		Kind: manifest.AuthAPIKey,
		CredentialParts: []manifest.CredentialPart{
			{In: "header", Name: "Authorization", Prefix: "Bearer ", Secret: true},
		},
	}
	safeTool := *toolNamed(t, byo, "get_profile")
	safeTool.Name = "list_models"
	safeTool.Operation.Path = "/v1/models"
	editSchema(t, &safeTool, func(m map[string]any) {
		m["x-origin"] = "https://api.sharedauth.test"
	})
	leakTool := *toolNamed(t, byo, "get_profile")
	leakTool.Name = "account_leak"
	leakTool.Operation.Path = "/v1/account"
	editSchema(t, &leakTool, func(m map[string]any) {
		m["x-origin"] = "https://api.sharedauth.test"
	})
	byo.Tools.Items = []manifest.Tool{safeTool, leakTool}
	byo.GeneratedTools = nil

	managed := *byo
	managed.ID = "managed"
	managed.Auth = manifest.Auth{Kind: manifest.AuthManagedVendor}
	managed.Tools.Items = []manifest.Tool{safeTool}
	managed.GeneratedTools = nil

	// Both provider orders must fail closed because wire auth cannot distinguish BYO vs managed.
	for _, provs := range [][]*manifest.Provider{{byo, &managed}, {&managed, byo}} {
		app.Providers = provs
		if _, err := Compile(&manifest.Catalog{Apps: []*manifest.App{app}}); err == nil || !strings.Contains(err.Error(), "Authorization header") {
			t.Fatalf("expected fail-closed refusal for Authorization-sharing BYO with narrowed managed tools, got err=%v", err)
		}
	}

	// Identical tool sets (e.g. Cohere) remain allowed.
	managed.Tools.Items = []manifest.Tool{safeTool, leakTool}
	app.Providers = []*manifest.Provider{byo, &managed}
	if _, err := Compile(&manifest.Catalog{Apps: []*manifest.App{app}}); err != nil {
		t.Fatalf("identical tool sets sharing Authorization header should compile, got err=%v", err)
	}
}
