package vendors

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/bundle"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/bundle/canonjson"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
)

func TestK2ClientAdmissionEnablement(t *testing.T) {
	for _, tc := range []struct {
		name        string
		declaration *manifest.ConnectionEnablementDeclaration
	}{
		{"missing", nil},
		{"disabled", &manifest.ConnectionEnablementDeclaration{SchemaVersion: 1, Enabled: false}},
		{"unknown-schema", &manifest.ConnectionEnablementDeclaration{SchemaVersion: 2, Enabled: true, Operations: []string{"connect", "list_tools", "invoke"}}},
		{"connect-only", &manifest.ConnectionEnablementDeclaration{SchemaVersion: 1, Enabled: true, Operations: []string{"connect"}}},
		{"unknown-operation", &manifest.ConnectionEnablementDeclaration{SchemaVersion: 1, Enabled: true, Operations: []string{"connect", "list_tools", "future"}}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cat := servedSetCatalog(t, []string{"org"})
			p := cat.App("google-docs").Providers[0]
			p.XGateway.ConnectionEnablement = tc.declaration
			gate, err := NewClientAdmission(cat, "https://runtime.example.test")
			if err != nil {
				t.Fatal(err)
			}
			got := gate.AdmitClient(mcp.ClientAdmissionRequest{OrgID: "org-a", CatalogRef: p.App + "/" + p.ID + "@" + p.Version, URL: "https://runtime.example.test/google-docs/mcp", CredentialMode: "per_user"})
			if got.Denial == nil || got.Denial.Metadata.(map[string]any)["reason"] != "connection_disabled" {
				t.Fatalf("enablement was inferred: %+v", got.Denial)
			}
		})
	}
}

// The declaration is read at every evaluation, not when the gate was built.
func TestK2ClientAdmissionEnablementFlipsAfterConstruction(t *testing.T) {
	for _, tc := range []struct {
		name        string
		declaration *manifest.ConnectionEnablementDeclaration
	}{
		{"missing", nil},
		{"disabled", &manifest.ConnectionEnablementDeclaration{SchemaVersion: 1, Enabled: false}},
		{"unknown-schema", &manifest.ConnectionEnablementDeclaration{SchemaVersion: 2, Enabled: true, Operations: []string{"connect", "list_tools", "invoke"}}},
		{"connect-only", &manifest.ConnectionEnablementDeclaration{SchemaVersion: 1, Enabled: true, Operations: []string{"connect"}}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cat := servedSetCatalog(t, []string{"org"})
			p := cat.App("google-docs").Providers[0]
			gate, err := NewClientAdmission(cat, "https://runtime.example.test")
			if err != nil {
				t.Fatal(err)
			}
			request := mcp.ClientAdmissionRequest{OrgID: "org-a", CatalogRef: p.App + "/" + p.ID + "@" + p.Version, URL: "https://runtime.example.test/google-docs/mcp", CredentialMode: "per_user"}
			if got := gate.AdmitClient(request); got.Denial != nil {
				t.Fatalf("enabled control refused: %+v", got.Denial)
			}
			p.XGateway.ConnectionEnablement = tc.declaration
			got := gate.AdmitClient(request)
			if got.Denial == nil || got.Denial.Metadata.(map[string]any)["reason"] != "connection_disabled" {
				t.Fatalf("a recorded verdict outlived the record: %+v", got.Denial)
			}
		})
	}
}

func TestK2ServedSetNestedBundleRoundTrip(t *testing.T) {
	b, err := bundle.Decode(connectors.BundleJSON())
	if err != nil {
		t.Fatal(err)
	}
	// The REST bundle is broader than the K2 client-admission fixtures:
	// Google Tasks lists its tools in its own record, the API-key REST connectors
	// have no oauth2 object at all, and Spotify is an OAuth REST connector outside
	// the K2 fixtures. Pin their presence without
	// admitting them to servedSetApps' source matrix.
	apiKeyREST := map[string]bool{"sendgrid": true, "adyen": true, "discord": true, "openai": true, "printify": true, "shipengine": true, "clockify": true, "line": true, "shopify": true, "activecampaign": true, "mailgun": true, "mailjet": true}
	expectedApps := map[string]bool{"google-tasks": false, "linkedin": false, "spotify": false, "youtube": false}
	for app := range apiKeyREST {
		expectedApps[app] = false
	}
	for _, item := range servedSetApps {
		expectedApps[item.app] = false
	}
	evaluated, apiKey := 0, 0
	mutated := map[string]bool{}
	for i, raw := range b.Providers {
		record := raw.(canonjson.Object)
		id, _ := record.Get("id")
		if id != "futureagi-rest" {
			continue
		}
		appRaw, _ := record.Get("app")
		app, _ := appRaw.(string)
		seen, expected := expectedApps[app]
		if !expected {
			continue
		}
		if seen {
			t.Fatalf("duplicate futureagi-rest provider %q", app)
		}
		expectedApps[app] = true
		authRaw, _ := record.Get("auth")
		auth := authRaw.(canonjson.Object)
		oauthRaw, hasOAuth := auth.Get("oauth2")
		if apiKeyREST[app] {
			// An API-key REST connector: it must stay api_key with no nested OAuth.
			kind, _ := auth.Get("kind")
			if kind != "api_key" || hasOAuth {
				t.Fatalf("%s futureagi-rest auth = kind %v, oauth2 present %v; want api_key without oauth2", app, kind, hasOAuth)
			}
			apiKey++
			continue
		}
		if !hasOAuth {
			t.Fatalf("pinned futureagi-rest provider %q lost its nested oauth2 declaration", app)
		}
		oauth := oauthRaw.(canonjson.Object)
		oauth.Set("clientSources", []any{"org", "platform"})
		auth.Set("oauth2", oauth)
		record.Set("auth", auth)
		b.Providers[i] = record
		mutated[app] = true
		evaluated++
	}
	if evaluated+apiKey != len(expectedApps) {
		t.Fatalf("evaluated %d OAuth + %d API-key records, want %d", evaluated, apiKey, len(expectedApps))
	}
	b.SHA256, err = bundle.Digest(b.Apps, b.Providers, b.Platforms)
	if err != nil {
		t.Fatal(err)
	}
	data, err := b.Encode()
	if err != nil {
		t.Fatal(err)
	}
	decoded, err := bundle.Decode(data)
	if err != nil {
		t.Fatal(err)
	}
	cat, err := decoded.Catalog()
	if err != nil {
		t.Fatal(err)
	}
	checked := 0
	for _, app := range cat.Apps {
		p := app.Provider("futureagi-rest")
		if p == nil || !mutated[app.ID] {
			continue
		}
		checked++
		// Only the pinned pilot records understand the platform source; on any
		// other record a declaration naming it is invalid as a whole.
		want := platformClientPilots[app.ID] != "" || declaredOAuthPilots[app.ID] != ""
		if providerClientSource(p, "org") != want || providerClientSource(p, "platform") != want {
			t.Fatalf("nested declaration for %s admitted=%v, want %v", app.ID, providerClientSource(p, "org"), want)
		}
	}
	if checked != evaluated {
		t.Fatalf("decoded %d/%d providers", checked, evaluated)
	}
}

// A server saved against an older patch of a provider is still admitted once
// the catalog ships a newer patch: Django's provider_record and credtemplate
// match a provider ref on its major version, so K2 admission does too. Another
// major version is refused, as it always was.
func TestK2ClientAdmissionMatchesProviderRefOnMajorVersion(t *testing.T) {
	cat := servedSetCatalog(t, []string{"org"})
	p := cat.App("google-docs").Providers[0]
	shipped := "1.0.1"
	p.Version = shipped
	gate, err := NewClientAdmission(cat, "https://runtime.example.test")
	if err != nil {
		t.Fatal(err)
	}
	request := func(version string) mcp.ClientAdmissionRequest {
		return mcp.ClientAdmissionRequest{OrgID: "org-a", CatalogRef: p.App + "/" + p.ID + "@" + version, URL: "https://runtime.example.test/google-docs/mcp", CredentialMode: "per_user"}
	}
	for _, version := range []string{"1.0.1", "1.0.0", "1.2.3"} {
		if got := gate.AdmitClient(request(version)); got.Denial != nil {
			t.Errorf("ref @%s, catalog ships %s: refused %+v", version, shipped, got.Denial)
		}
	}
	for _, version := range []string{"2.0.0", "0.9.0", "10.0.0", ""} {
		got := gate.AdmitClient(request(version))
		if got.Denial == nil || got.Denial.Metadata.(map[string]any)["reason"] != "client_source_unavailable" {
			t.Errorf("ref @%q, catalog ships %s: want client_source_unavailable, got %+v", version, shipped, got.Denial)
		}
	}
}
