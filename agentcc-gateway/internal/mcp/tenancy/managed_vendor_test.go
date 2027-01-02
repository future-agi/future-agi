package tenancy

import (
	"context"
	"errors"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type stubManagedCreds struct {
	headers http.Header
	err     error
	calls   int
	gotApp  string
}

func (s *stubManagedCreds) ManagedAuth(orgID, serverID, appID string) mcp.HeaderSource {
	return stubManagedSource{parent: s, appID: appID}
}

type stubManagedSource struct {
	parent *stubManagedCreds
	appID  string
}

func (s stubManagedSource) Header(context.Context) (http.Header, error) {
	s.parent.calls++
	s.parent.gotApp = s.appID
	if s.parent.err != nil {
		return nil, s.parent.err
	}
	return s.parent.headers.Clone(), nil
}

func TestManagedVendorOrgServerUsesPlatformKeySource(t *testing.T) {
	sp, err := orgSpec("tavily", tenant.MCPServerSettings{
		URL:               "https://mcp.tavily.com/mcp",
		Transport:         "http",
		Era:               "auto",
		CatalogRef:        "tavily/managed@1.0.0",
		CredentialMode:    "none",
		CredentialState:   "active",
		ManagedByPlatform: true,
		BillingMode:       "managed",
	}, nil)
	if err != nil {
		t.Fatalf("orgSpec: %v", err)
	}
	if !sp.managed || !sp.managedVendor {
		t.Fatalf("expected managed && managedVendor, got managed=%v managedVendor=%v", sp.managed, sp.managedVendor)
	}

	// Wired ManagedVendorCredentials attaches Authorization: Bearer <platform_key>.
	stub := &stubManagedCreds{
		headers: http.Header{"Authorization": {"Bearer tvly-platform-secret-fixture"}},
	}
	cfg, _, cleanup, err := constructionAuth(context.Background(), "org-1", sp, nil, &mcp.Deps{
		ManagedVendorCredentials: stub,
	})
	defer cleanup()
	if err != nil {
		t.Fatalf("constructionAuth: %v", err)
	}
	if cfg.Auth.Source == nil {
		t.Fatal("expected cfg.Auth.Source to be set for managed_vendor server")
	}
	hdr, err := cfg.Auth.Source.Header(context.Background())
	if err != nil {
		t.Fatalf("Auth.Source.Header: %v", err)
	}
	if hdr.Get("Authorization") != "Bearer tvly-platform-secret-fixture" || stub.gotApp != "tavily" {
		t.Fatalf("unexpected header=%v app=%q", hdr, stub.gotApp)
	}

	// Unwired ManagedVendorCredentials fails closed with ErrManagedCredentialsOff.
	if _, _, _, err := constructionAuth(context.Background(), "org-1", sp, nil, &mcp.Deps{}); !errors.Is(err, mcp.ErrManagedCredentialsOff) {
		t.Fatalf("expected ErrManagedCredentialsOff when unwired, got %v", err)
	}
}

type stubPlacedManagedCreds struct {
	stubManagedCreds
	gotIn     string
	gotName   string
	gotPrefix string
	gotURL    string
	placed    bool
}

func (s *stubPlacedManagedCreds) ManagedAuthForURL(orgID, serverID, appID, serverURL string) mcp.HeaderSource {
	s.gotURL = serverURL
	return s.ManagedAuth(orgID, serverID, appID)
}

func (s *stubPlacedManagedCreds) ManagedAuthWithPlacement(orgID, serverID, appID, serverURL, in, name, prefix string) mcp.HeaderSource {
	s.placed = true
	s.gotURL = serverURL
	s.gotIn = in
	s.gotName = name
	s.gotPrefix = prefix
	return s.ManagedAuth(orgID, serverID, appID)
}

type stubManagedPartsEntry struct {
	kind  string
	parts []credtemplate.Declared
}

type stubManagedPartsCatalog map[string]stubManagedPartsEntry

func (c stubManagedPartsCatalog) CredentialParts(app, provider string) (string, []credtemplate.Declared, bool) {
	e, ok := c[app+"/"+provider]
	return "1.0.0", e.parts, ok
}

func (c stubManagedPartsCatalog) ProviderKind(app, provider string) string {
	return c[app+"/"+provider].kind
}

type stubNoKindCatalog map[string][]credtemplate.Declared

func (c stubNoKindCatalog) CredentialParts(app, provider string) (string, []credtemplate.Declared, bool) {
	parts, ok := c[app+"/"+provider]
	return "1.0.0", parts, ok
}

func TestManagedVendorOrgServerUsesCatalogCredentialPlacement(t *testing.T) {
	cat := stubManagedPartsCatalog{
		"ref/managed":         {kind: "vendor_mcp", parts: []credtemplate.Declared{{In: credtemplate.InHeader, Name: "x-ref-api-key", Secret: true}}},
		"browserbase/managed": {kind: "vendor_mcp", parts: []credtemplate.Declared{{In: credtemplate.InQuery, Name: "browserbaseApiKey", Secret: true}}},
		"elevenlabs/managed":  {kind: "rest"},
		"cohere/managed":      {kind: "rest", parts: []credtemplate.Declared{{In: credtemplate.InHeader, Name: "x-api-key", Secret: true}}},
	}

	// 1. ref/managed passes header x-ref-api-key placement to ManagedAuthWithPlacement.
	spRef, err := orgSpec("ref", tenant.MCPServerSettings{
		URL:               "https://api.ref.tools/mcp",
		Transport:         "http",
		Era:               "auto",
		CatalogRef:        "ref/managed@1.0.0",
		CredentialMode:    "none",
		CredentialState:   "active",
		ManagedByPlatform: true,
		BillingMode:       "managed",
	}, cat)
	if err != nil {
		t.Fatalf("orgSpec(ref): %v", err)
	}
	stubRef := &stubPlacedManagedCreds{
		stubManagedCreds: stubManagedCreds{headers: http.Header{"X-Ref-Api-Key": {"ref-key"}}},
	}
	_, _, cleanup, err := constructionAuth(context.Background(), "org-1", spRef, nil, &mcp.Deps{
		ManagedVendorCredentials: stubRef,
	})
	defer cleanup()
	if err != nil {
		t.Fatalf("constructionAuth(ref): %v", err)
	}
	if !stubRef.placed || stubRef.gotIn != "header" || stubRef.gotName != "x-ref-api-key" || stubRef.gotPrefix != "" {
		t.Fatalf("ref placement = (%v, %q, %q, %q), want (true, header, x-ref-api-key, empty)", stubRef.placed, stubRef.gotIn, stubRef.gotName, stubRef.gotPrefix)
	}

	// 2. browserbase/managed passes query browserbaseApiKey placement.
	spBB, err := orgSpec("browserbase", tenant.MCPServerSettings{
		URL:               "https://mcp.browserbase.com/mcp",
		Transport:         "http",
		Era:               "auto",
		CatalogRef:        "browserbase/managed@1.0.0",
		CredentialMode:    "none",
		CredentialState:   "active",
		ManagedByPlatform: true,
		BillingMode:       "managed",
	}, cat)
	if err != nil {
		t.Fatalf("orgSpec(browserbase): %v", err)
	}
	stubBB := &stubPlacedManagedCreds{}
	_, _, cleanupBB, err := constructionAuth(context.Background(), "org-1", spBB, nil, &mcp.Deps{
		ManagedVendorCredentials: stubBB,
	})
	defer cleanupBB()
	if err != nil {
		t.Fatalf("constructionAuth(browserbase): %v", err)
	}
	if !stubBB.placed || stubBB.gotIn != "query" || stubBB.gotName != "browserbaseApiKey" {
		t.Fatalf("browserbase placement = (%v, %q, %q), want (true, query, browserbaseApiKey)", stubBB.placed, stubBB.gotIn, stubBB.gotName)
	}

	// 3. REST managed provider with no credentialParts keeps ManagedAuthForURL (Bearer to restmcp).
	spEL, err := orgSpec("elevenlabs", tenant.MCPServerSettings{
		URL:               "https://connectors.test/elevenlabs/mcp",
		Transport:         "http",
		Era:               "auto",
		CatalogRef:        "elevenlabs/managed@1.0.0",
		CredentialMode:    "none",
		CredentialState:   "active",
		ManagedByPlatform: true,
		BillingMode:       "managed",
	}, cat)
	if err != nil {
		t.Fatalf("orgSpec(elevenlabs): %v", err)
	}
	stubEL := &stubPlacedManagedCreds{}
	_, _, cleanupEL, err := constructionAuth(context.Background(), "org-1", spEL, nil, &mcp.Deps{
		ManagedVendorCredentials: stubEL,
	})
	defer cleanupEL()
	if err != nil {
		t.Fatalf("constructionAuth(elevenlabs): %v", err)
	}
	if stubEL.placed {
		t.Fatalf("elevenlabs REST managed should keep default Bearer ManagedAuthForURL, not custom placement")
	}

	// 4. REST managed provider MUST keep default Bearer even if credentialParts were present.
	spCohere, err := orgSpec("cohere", tenant.MCPServerSettings{
		URL:               "https://connectors.test/cohere/mcp",
		Transport:         "http",
		Era:               "auto",
		CatalogRef:        "cohere/managed@1.0.0",
		CredentialMode:    "none",
		CredentialState:   "active",
		ManagedByPlatform: true,
		BillingMode:       "managed",
	}, cat)
	if err != nil {
		t.Fatalf("orgSpec(cohere): %v", err)
	}
	stubCohere := &stubPlacedManagedCreds{}
	_, _, cleanupCohere, err := constructionAuth(context.Background(), "org-1", spCohere, nil, &mcp.Deps{
		ManagedVendorCredentials: stubCohere,
	})
	defer cleanupCohere()
	if err != nil {
		t.Fatalf("constructionAuth(cohere): %v", err)
	}
	if stubCohere.placed {
		t.Fatalf("cohere REST managed must stay Bearer even if credentialParts are declared")
	}

	// 5. Catalog without ProviderKind fails closed to default Bearer.
	noKindCat := stubNoKindCatalog{
		"ref/managed": {{In: credtemplate.InHeader, Name: "x-ref-api-key", Secret: true}},
	}
	spFailClosed, err := orgSpec("ref", tenant.MCPServerSettings{
		URL:               "https://api.ref.tools/mcp",
		Transport:         "http",
		Era:               "auto",
		CatalogRef:        "ref/managed@1.0.0",
		CredentialMode:    "none",
		CredentialState:   "active",
		ManagedByPlatform: true,
		BillingMode:       "managed",
	}, noKindCat)
	if err != nil {
		t.Fatalf("orgSpec(noKind): %v", err)
	}
	stubNoKind := &stubPlacedManagedCreds{}
	_, _, cleanupNoKind, err := constructionAuth(context.Background(), "org-1", spFailClosed, nil, &mcp.Deps{
		ManagedVendorCredentials: stubNoKind,
	})
	defer cleanupNoKind()
	if err != nil {
		t.Fatalf("constructionAuth(noKind): %v", err)
	}
	if stubNoKind.placed {
		t.Fatalf("catalog without ProviderKind must fail closed to default Bearer")
	}
}
