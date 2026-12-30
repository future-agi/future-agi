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
