package vendors

import (
	"encoding/json"
	"slices"
	"testing"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
)

// shippedDiscord is the embedded bundle's Discord records, unchanged, so the
// test fails if the shipped declaration stops being admitted.
func shippedDiscord(t *testing.T) *manifest.Catalog {
	t.Helper()
	var bundle struct {
		Providers []json.RawMessage `json:"providers"`
	}
	if err := json.Unmarshal(connectors.BundleJSON(), &bundle); err != nil {
		t.Fatal(err)
	}
	app := &manifest.App{ID: "discord"}
	for _, raw := range bundle.Providers {
		var head struct{ App, ID string }
		if json.Unmarshal(raw, &head) != nil || head.App != "discord" {
			continue
		}
		p := &manifest.Provider{}
		if err := json.Unmarshal(raw, p); err != nil {
			t.Fatal(err)
		}
		app.Providers = append(app.Providers, p)
	}
	if app.Provider("oauth") == nil || app.Provider("futureagi-rest") == nil {
		t.Fatal("the bundle has no discord/oauth or no discord/futureagi-rest")
	}
	return &manifest.Catalog{Apps: []*manifest.App{app}}
}

func TestDiscordOAuthAdmission(t *testing.T) {
	const runtime = "https://runtime.example.test"
	good := mcp.ClientAdmissionRequest{OrgID: "org-a", CatalogRef: "discord/oauth@1.0.0", URL: runtime + "/discord/mcp", CredentialMode: "per_user"}
	for _, tc := range []struct {
		name   string
		record func(*manifest.Provider)
		ask    func(*mcp.ClientAdmissionRequest)
		reason string // "" admits
	}{
		{name: "shipped"},
		{name: "org client only", record: func(p *manifest.Provider) { p.Auth.OAuth2.ClientSources = []string{"org"} }},
		{name: "no client source", record: func(p *manifest.Provider) { p.Auth.OAuth2.ClientSources = nil }, reason: "client_source_unavailable"},
		{name: "unknown client source", record: func(p *manifest.Provider) { p.Auth.OAuth2.ClientSources = []string{"org", "future"} }, reason: "client_source_unavailable"},
		{name: "not enabled", record: func(p *manifest.Provider) { p.XGateway = nil }, reason: "connection_disabled"},
		{name: "no pkce", record: func(p *manifest.Provider) { p.Auth.OAuth2.PKCE = false }, reason: "provider_unavailable"},
		{name: "another client group", record: func(p *manifest.Provider) { p.Auth.OAuth2.ClientGroup = "google-like" }, reason: "provider_unavailable"},
		{name: "another publisher", record: func(p *manifest.Provider) { p.Publisher = "vendor" }, reason: "provider_unavailable"},
		{name: "shared credential", ask: func(r *mcp.ClientAdmissionRequest) { r.CredentialMode = "shared" }, reason: "posture_unavailable"},
		{name: "pushed secret", ask: func(r *mcp.ClientAdmissionRequest) { r.PushedSecret = true }, reason: "posture_unavailable"},
		{name: "another host", ask: func(r *mcp.ClientAdmissionRequest) { r.URL = "https://evil.example/discord/mcp" }, reason: "endpoint_unavailable"},
		{name: "another app's path", ask: func(r *mcp.ClientAdmissionRequest) { r.URL = runtime + "/gmail/mcp" }, reason: "endpoint_unavailable"},
		{name: "another major version", ask: func(r *mcp.ClientAdmissionRequest) { r.CatalogRef = "discord/oauth@9.0.0" }, reason: "client_source_unavailable"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cat, request := shippedDiscord(t), good
			if tc.record != nil {
				tc.record(cat.App("discord").Provider("oauth"))
			}
			if tc.ask != nil {
				tc.ask(&request)
			}
			gate, err := NewClientAdmission(cat, runtime)
			if err != nil {
				t.Fatal(err)
			}
			got := gate.AdmitClient(request)
			if tc.reason == "" {
				if got.Denial != nil {
					t.Fatalf("refused: %+v", got.Denial)
				}
				return
			}
			if got.Denial == nil || got.Denial.Metadata.(map[string]any)["reason"] != tc.reason {
				t.Fatalf("denial = %+v, want %s", got.Denial, tc.reason)
			}
		})
	}
}

// The pin is the pair: neither the id "oauth" on another app nor another id on
// Discord is a K2 reference, and Discord's bot provider is still one.
func TestDeclaredOAuthPilotIsThePair(t *testing.T) {
	for ref, want := range map[string]bool{
		"discord/oauth@1.0.0": true, "discord/oauth": true, "discord/futureagi-rest@1.0.1": true,
		"linear/oauth@1.0.0": false, "stripe/oauth@1.0.0": false, "discord/other@1.0.0": false,
		"unknown/@1.0.0": false, "discord/": false, "discord": false, "": false,
	} {
		if got := K2Reference(ref); got != want {
			t.Errorf("K2Reference(%q) = %v, want %v", ref, got, want)
		}
	}
	cat := shippedDiscord(t)
	other := *cat.App("discord").Provider("oauth")
	other.App = "linear"
	if declaredOAuthProvider(&other) || providerClientSource(&other, "platform") {
		t.Error("another app was admitted by copying Discord's record")
	}
	const addr = "agentcc-connectors:8790"
	gate, err := NewClientAdmission(cat, "")
	if err != nil {
		t.Fatal(err)
	}
	if !gate.RuntimeEndpoint("discord/oauth@1.0.0", "http://"+addr+"/discord/mcp", addr) {
		t.Error("the runtime cannot be dialled for discord/oauth")
	}
	if gate.RuntimeEndpoint("discord/oauth@1.0.0", "http://"+addr+"/gmail/mcp", addr) {
		t.Error("discord/oauth may dial another app's path")
	}
}

func shippedDeclaredOAuthProvider(t *testing.T, appID string) (*manifest.App, *manifest.Provider) {
	t.Helper()
	var bundle struct {
		Providers []json.RawMessage `json:"providers"`
	}
	if err := json.Unmarshal(connectors.BundleJSON(), &bundle); err != nil {
		t.Fatal(err)
	}
	app := &manifest.App{ID: appID}
	for _, raw := range bundle.Providers {
		var head struct{ App, ID string }
		if json.Unmarshal(raw, &head) != nil || head.App != appID {
			continue
		}
		p := &manifest.Provider{}
		if err := json.Unmarshal(raw, p); err != nil {
			t.Fatal(err)
		}
		app.Providers = append(app.Providers, p)
	}
	providerID := declaredOAuthPilots[appID]
	if providerID == "" {
		t.Fatalf("no declared pilot for %s", appID)
	}
	provider := app.Provider(providerID)
	if provider == nil {
		t.Fatalf("bundle has no %s/%s", appID, providerID)
	}
	return app, provider
}

func TestLaneKDeclaredOAuthPilotAdmission(t *testing.T) {
	const runtime = "https://runtime.example.test"
	for _, appID := range []string{"outreach", "quickbooks", "reddit", "salesloft", "zoho-crm", "zoho-desk"} {
		t.Run(appID, func(t *testing.T) {
			app, provider := shippedDeclaredOAuthProvider(t, appID)
			if provider.Kind != manifest.KindREST || provider.Publisher != "futureagi" {
				t.Fatalf("provider shape = kind %q publisher %q", provider.Kind, provider.Publisher)
			}
			if provider.Auth.OAuth2 == nil || !provider.Auth.OAuth2.PKCE {
				t.Fatal("declared provider must use PKCE")
			}
			if provider.Auth.OAuth2.ClientGroup != appID {
				t.Fatalf("client group = %q, want %q", provider.Auth.OAuth2.ClientGroup, appID)
			}
			if !slices.Equal(provider.Auth.OAuth2.ClientSources, []string{"org", "platform"}) {
				t.Fatalf("client sources = %v", provider.Auth.OAuth2.ClientSources)
			}
			request := mcp.ClientAdmissionRequest{
				OrgID: "org-a", CatalogRef: appID + "/futureagi-rest@" + provider.Version,
				URL: runtime + "/" + appID + "/mcp", CredentialMode: "per_user",
			}
			gate, err := NewClientAdmission(&manifest.Catalog{Apps: []*manifest.App{app}}, runtime)
			if err != nil {
				t.Fatal(err)
			}
			if got := gate.AdmitClient(request); got.Denial != nil {
				t.Fatalf("admission denied: %+v", got.Denial)
			}
			provider.Auth.OAuth2.ClientSources = nil
			if got := gate.AdmitClient(request); got.Denial == nil || got.Denial.Metadata.(map[string]any)["reason"] != "client_source_unavailable" {
				t.Fatalf("missing-source admission = %+v", got.Denial)
			}
		})
	}
}

// TestFlagshipOAuthAdmission pins the three flagship records to the same
// catalog-backed admission path used by quick-connect.
func TestFlagshipOAuthAdmission(t *testing.T) {
	var bundle struct {
		Providers []json.RawMessage
	}
	if err := json.Unmarshal(connectors.BundleJSON(), &bundle); err != nil {
		t.Fatal(err)
	}
	const runtime = "https://runtime.example.test"
	for _, appID := range []string{"youtube", "linkedin", "spotify"} {
		t.Run(appID, func(t *testing.T) {
			app := &manifest.App{ID: appID}
			for _, raw := range bundle.Providers {
				var head struct{ App, ID string }
				if json.Unmarshal(raw, &head) != nil || head.App != appID || head.ID != "futureagi-rest" {
					continue
				}
				p := &manifest.Provider{}
				if err := json.Unmarshal(raw, p); err != nil {
					t.Fatal(err)
				}
				app.Providers = append(app.Providers, p)
			}
			p := app.Provider("futureagi-rest")
			if p == nil {
				t.Fatal("missing flagship REST provider")
			}
			if k2ClientSource(p) != "org+platform" || !connectionEnabled(p) {
				t.Fatalf("provider is not platform-enabled: source=%q enablement=%v", k2ClientSource(p), p.XGateway)
			}
			if appID == "youtube" {
				if !googleProvider(p) || !p.Auth.OAuth2.PKCE {
					t.Fatal("YouTube must remain a PKCE Google provider")
				}
			} else if !declaredOAuthProvider(p) {
				t.Fatal("flagship provider is not admitted as a declared OAuth provider")
			} else if appID == "linkedin" && p.Auth.OAuth2.PKCE {
				t.Fatal("LinkedIn's confidential token endpoint requires pkce=false")
			} else if appID == "spotify" && !p.Auth.OAuth2.PKCE {
				t.Fatal("Spotify must remain a PKCE provider")
			}
			gate, err := NewClientAdmission(&manifest.Catalog{Apps: []*manifest.App{app}}, runtime)
			if err != nil {
				t.Fatal(err)
			}
			got := gate.AdmitClient(mcp.ClientAdmissionRequest{
				OrgID: "org-a", CatalogRef: appID + "/futureagi-rest@" + p.Version,
				URL: runtime + "/" + appID + "/mcp", CredentialMode: "per_user",
			})
			if got.Denial != nil {
				t.Fatalf("platform-enabled flagship was refused: %+v", got.Denial)
			}
		})
	}
}
