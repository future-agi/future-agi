package emit

import (
	"os"
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

func repairProvider(t *testing.T, app, provider string) (*manifest.App, *manifest.Provider) {
	t.Helper()
	cat, err := manifest.LoadDir(os.DirFS(wave1Root))
	if err != nil {
		t.Fatalf("catalog/connectors does not load:\n%v", err)
	}
	a := cat.App(app)
	if a == nil {
		t.Fatalf("app %s is not in the catalog", app)
	}
	p := a.Provider(provider)
	if p == nil {
		t.Fatalf("app %s has no provider %s", app, provider)
	}
	return a, p
}

// Capsule's authentication page: "you might receive a new refresh token as
// part of the response. In this case you must discard the old refresh token".
func TestCapsuleRefreshMayRotate(t *testing.T) {
	_, p := repairProvider(t, "capsule-crm", "mcp")
	if !p.Auth.OAuth2.Refresh.Rotates {
		t.Error("capsule-crm refresh.rotates is false, but Capsule says a refresh can return a new refresh token that replaces the old one")
	}
}

// The Typeform MCP server's own protected-resource metadata lists the scopes
// it accepts, and its docs say a connection must be granted all of them.
func TestTypeformScopesAreTheServersScopesSupported(t *testing.T) {
	_, p := repairProvider(t, "typeform", "mcp")
	want := []string{
		"accounts:read", "automations:read", "automations:write", "contacts:read", "contacts:write",
		"forms:read", "forms:write", "pages:read", "pages:write", "responses:read", "responses:write",
		"insights:read", "packages:read", "subscriptions:read", "webhooks:read", "webhooks:write",
		"workspaces:read", "workspaces:write", "offline_access",
	}
	got := slices.Clone(p.Auth.OAuth2.Scopes)
	slices.Sort(got)
	slices.Sort(want)
	if !slices.Equal(got, want) {
		t.Errorf("typeform scopes = %v, want %v", got, want)
	}
}

// Datadog lists UK1 as a site; the access-token provider names it like its
// api-and-app-key and OAuth siblings do.
func TestDatadogAccessTokenNamesUK1(t *testing.T) {
	_, p := repairProvider(t, "datadog", "access-token")
	v, ok := p.Transport.URLVariables["site"]
	if !ok {
		t.Fatal("datadog access-token has no site variable")
	}
	if !strings.Contains(v.Pattern, `uk1\.datadoghq\.com`) || !strings.Contains(v.Description, "uk1.datadoghq.com") {
		t.Errorf("site variable does not name uk1.datadoghq.com: pattern=%q", v.Pattern)
	}
}

// Airtable is the one OSS public-client OAuth server of this repair: its
// inclusion rests on three saved pages and is pinned here.
func TestAirtableStaysInOSSWithItsEvidence(t *testing.T) {
	a, p := repairProvider(t, "airtable", "mcp")
	pc := p.XOmega.PublicClient
	if pc == nil || !pc.Supported || len(pc.Evidence) < 3 {
		t.Fatalf("airtable public client = %+v, want supported with 3 evidence pages", pc)
	}
	listed := manifest.OSSListed(a)
	if len(listed) != 1 || listed[0].Provider.ID != "mcp" {
		t.Errorf("OSS lists %d airtable server(s), want exactly the mcp provider", len(listed))
	}
}
