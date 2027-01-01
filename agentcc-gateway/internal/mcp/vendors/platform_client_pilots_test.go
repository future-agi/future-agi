package vendors

import (
	"encoding/json"
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
)

const pilotRuntime = "https://runtime.example.test"

// launchedPilots is every Google and Microsoft app served with FutureAGI's own
// OAuth client, and that client's group. It is written out here, not read from
// platformClientPilots, so a change to that list has to be made twice.
var launchedPilots = map[string]string{
	"gmail": "google", "google-calendar": "google", "google-docs": "google",
	"google-drive": "google", "google-sheets": "google", "google-slides": "google",
	"google-admin": "google", "google-chat": "google", "google-contacts": "google",
	"google-forms": "google", "google-meet": "google", "google-tasks": "google",
	"gcp-gcs": "google", "gcp-pubsub": "google", "youtube": "google",
	"microsoft-excel": "microsoft", "microsoft-onedrive": "microsoft",
	"microsoft-onenote": "microsoft", "microsoft-outlook": "microsoft",
	"microsoft-planner": "microsoft", "microsoft-sharepoint": "microsoft",
	"microsoft-teams": "microsoft", "microsoft-todo": "microsoft",
	"azure-devops": "microsoft",
}

func shippedCatalog(t *testing.T) *manifest.Catalog {
	t.Helper()
	cat, err := connectors.Embedded()
	if err != nil {
		t.Fatal(err)
	}
	return cat.Records
}

func pilotRequest(p *manifest.Provider) mcp.ClientAdmissionRequest {
	return mcp.ClientAdmissionRequest{
		OrgID: "org-a", ServerID: p.App, CatalogRef: p.App + "/" + p.ID + "@" + p.Version,
		URL: pilotRuntime + "/" + p.App + "/mcp", CredentialMode: "per_user",
	}
}

// The shipped records, unchanged, are admitted with either client. Microsoft's
// gate is the control plane's: the gateway reads no MICROSOFT_CONNECT_ENABLED,
// so its answer is the same with the gate open and closed, and with it closed
// the control plane starts no sign-in and hands over no token.
func TestShippedPlatformPilotsAreAdmitted(t *testing.T) {
	cat := shippedCatalog(t)
	if len(platformClientPilots) != len(launchedPilots) {
		t.Errorf("platformClientPilots has %d apps, want %d", len(platformClientPilots), len(launchedPilots))
	}
	for _, gate := range []string{"true", "false"} {
		t.Setenv("MICROSOFT_CONNECT_ENABLED", gate)
		admission, err := NewClientAdmission(cat, pilotRuntime)
		if err != nil {
			t.Fatal(err)
		}
		for app, group := range launchedPilots {
			t.Run(gate+"/"+app, func(t *testing.T) {
				if platformClientPilots[app] != group {
					t.Fatalf("platformClientPilots[%s] = %q, want %q", app, platformClientPilots[app], group)
				}
				record := cat.App(app)
				if record == nil || record.Lifecycle.Status != "active" || record.DefaultProvider != k2Provider {
					t.Fatalf("%s is not an active app served by %s", app, k2Provider)
				}
				p := record.Provider(k2Provider)
				if p == nil || p.Lifecycle.Status != "active" {
					t.Fatalf("%s/%s is not active", app, k2Provider)
				}
				if got := k2ClientSource(p); got != "org+platform" {
					t.Errorf("client source %q, want org+platform", got)
				}
				if got := admission.AdmitClient(pilotRequest(p)); got.Denial != nil {
					t.Fatalf("refused: %s %v", got.Denial.Message, got.Denial.Metadata)
				}
				shared := pilotRequest(p)
				shared.CredentialMode = "shared"
				if admission.AdmitClient(shared).Denial == nil {
					t.Error("a shared account was admitted")
				}
			})
		}
	}
}

// Every pilot asks for a refresh token: Google by access_type=offline, Entra by
// the offline_access scope. Without one a connection ends within the hour.
func TestShippedPlatformPilotsAskForARefreshToken(t *testing.T) {
	cat := shippedCatalog(t)
	for app, group := range launchedPilots {
		o := cat.App(app).Provider(k2Provider).Auth.OAuth2
		if !o.PKCE {
			t.Errorf("%s declares no PKCE", app)
		}
		if group == "google" {
			if o.ExtraAuthorizeParams["access_type"] != "offline" || o.ExtraAuthorizeParams["prompt"] != "consent" {
				t.Errorf("%s authorize parameters %v ask for no refresh token", app, o.ExtraAuthorizeParams)
			}
			continue
		}
		if !slices.Contains(o.Scopes, "offline_access") {
			t.Errorf("%s scopes %v ask for no refresh token", app, o.Scopes)
		}
		if !strings.HasPrefix(o.TokenURL, "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/") {
			t.Errorf("%s signs in at %s, not Entra's v2 endpoint", app, o.TokenURL)
		}
	}
}

// Azure DevOps scopes are named under its Entra resource; .default, which would
// grant whatever the app registration holds, stays refused.
func TestAzureDevOpsAsksForNamedEntraScopes(t *testing.T) {
	p := shippedCatalog(t).App("azure-devops").Provider(k2Provider)
	for _, scope := range p.Auth.OAuth2.Scopes {
		if scope != "offline_access" && !strings.HasPrefix(scope, "499b84ac-1321-427f-aa17-267ca6975798/vso.") {
			t.Errorf("scope %q is not an Azure DevOps permission", scope)
		}
	}
	changed := *p
	oauth := *p.Auth.OAuth2
	oauth.Scopes = []string{"offline_access", "499b84ac-1321-427f-aa17-267ca6975798/.default"}
	changed.Auth.OAuth2 = &oauth
	if microsoftProvider(&changed) {
		t.Error("a .default scope was admitted")
	}
}

// The pin is app, provider and client group together.
func TestPlatformSourceNeedsThePinnedRecord(t *testing.T) {
	cat := shippedCatalog(t)
	for _, tc := range []struct {
		name string
		edit func(*manifest.Provider)
	}{
		{"another app", func(p *manifest.Provider) { p.App = "contoso-mail" }},
		{"another provider", func(p *manifest.Provider) { p.ID = "other" }},
		{"no client group", func(p *manifest.Provider) { p.Auth.OAuth2.ClientGroup = "" }},
		{"another client group", func(p *manifest.Provider) { p.Auth.OAuth2.ClientGroup = "other" }},
	} {
		for app := range launchedPilots {
			p := *cat.App(app).Provider(k2Provider)
			oauth := *p.Auth.OAuth2
			p.Auth.OAuth2 = &oauth
			tc.edit(&p)
			if providerClientSource(&p, "platform") || providerClientSource(&p, "org") {
				t.Errorf("%s: %s still understands the platform source", tc.name, app)
			}
		}
	}
	google := *cat.App("google-chat").Provider(k2Provider)
	oauth := *google.Auth.OAuth2
	oauth.ClientGroup = "microsoft"
	google.Auth.OAuth2 = &oauth
	if providerClientSource(&google, "platform") {
		t.Error("a Google app was admitted with Microsoft's client")
	}
}

// BigQuery and Analytics are Google's own MCP servers: no K2 reference, so the
// ordinary per-person sign-in serves them and this policy leaves them alone.
func TestGoogleVendorMCPServersAreNotK2(t *testing.T) {
	cat := shippedCatalog(t)
	admission, err := NewClientAdmission(cat, pilotRuntime)
	if err != nil {
		t.Fatal(err)
	}
	for _, app := range []string{"google-bigquery", "google-analytics"} {
		p := cat.App(app).Provider("mcp")
		if p == nil || p.Kind != manifest.KindVendorMCP || p.Lifecycle.Status != "active" {
			t.Fatalf("%s has no active vendor MCP provider", app)
		}
		request := pilotRequest(p)
		request.URL = p.Transport.URL
		if K2Reference(request.CatalogRef) || admission.AdmitClient(request).Denial != nil {
			t.Errorf("%s is held by the K2 policy", app)
		}
		o := p.Auth.OAuth2
		if o.ClientGroup != "google" || !slices.Equal(o.ClientSources, []string{"org", "platform"}) || !o.PKCE ||
			o.ExtraAuthorizeParams["access_type"] != "offline" {
			raw, _ := json.Marshal(o)
			t.Errorf("%s cannot sign in with the platform's Google client: %s", app, raw)
		}
	}
}
