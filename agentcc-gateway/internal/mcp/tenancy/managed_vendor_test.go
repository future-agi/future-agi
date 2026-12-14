package tenancy

import (
	"context"
	"errors"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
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
