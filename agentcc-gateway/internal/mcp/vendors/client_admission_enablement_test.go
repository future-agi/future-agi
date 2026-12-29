package vendors

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
)

// The shared-key apps whose connection the catalog owner has reviewed and
// enabled. Every other shared-key app ships without an enablement.
var reviewedSharedKeyApps = map[string]bool{"mailgun": true, "mailjet": true, "activecampaign": true, "shopify": true}

// Base-catalog shared-key apps that were never enabled.
var neverEnabledSharedKeyApps = []string{"adyen", "clockify", "discord", "line", "openai", "printify", "sendgrid", "shipengine"}

// sharedKeyRequest is a valid shared-key request for p: the org's stored key
// on a catalog server at the runtime's endpoint for the app.
func sharedKeyRequest(p *manifest.Provider) mcp.ClientAdmissionRequest {
	return mcp.ClientAdmissionRequest{
		OrgID: "org-a", ServerID: p.App,
		CatalogRef:     p.App + "/" + p.ID + "@" + p.Version,
		URL:            apiKeyRuntime + "/" + p.App + "/mcp",
		CredentialMode: "shared",
	}
}

// A shared key admits an app only when its record enables the connection: the
// four reviewed apps are admitted, and every other shared-key app in the
// shipped catalog, the eight never-enabled ones among them, is refused as
// connection_disabled.
func TestSharedKeyAdmitsOnlyAppsWhoseConnectionIsEnabled(t *testing.T) {
	cat, err := connectors.Embedded()
	if err != nil {
		t.Fatal(err)
	}
	gate, err := NewClientAdmission(cat.Records, apiKeyRuntime)
	if err != nil {
		t.Fatal(err)
	}
	seen := map[string]bool{}
	for _, app := range cat.Records.Apps {
		p := app.Provider(k2Provider)
		if !sharedKeyApp(p) {
			continue
		}
		seen[app.ID] = true
		got := gate.AdmitClient(sharedKeyRequest(p))
		if connectionEnabled(p) {
			if got.Denial != nil {
				t.Errorf("%s: an enabled shared-key app was refused: %s", app.ID, reasonOf(got.Denial))
			}
			continue
		}
		if r := reasonOf(got.Denial); r != "connection_disabled" {
			t.Errorf("%s: reason %q, want connection_disabled", app.ID, r)
		}
	}
	for app := range reviewedSharedKeyApps {
		if !seen[app] {
			t.Errorf("the shipped catalog has no shared-key %s futureagi-rest provider", app)
		}
	}
	for _, app := range neverEnabledSharedKeyApps {
		if !seen[app] {
			t.Errorf("the shipped catalog has no shared-key %s futureagi-rest provider", app)
			continue
		}
		var p *manifest.Provider
		for _, a := range cat.Records.Apps {
			if a.ID == app {
				p = a.Provider(k2Provider)
				break
			}
		}
		if r := reasonOf(gate.AdmitClient(sharedKeyRequest(p)).Denial); r != "connection_disabled" {
			t.Errorf("never-enabled app %s: reason %q, want connection_disabled", app, r)
		}
	}
}

// The shipped Mailgun record with the given enablement, alone in a catalog.
func sharedKeyCatalog(t *testing.T, enablement *manifest.ConnectionEnablementDeclaration) (*manifest.Catalog, *manifest.Provider) {
	t.Helper()
	_, shipped := apiKeyGate(t)
	p := *shipped
	p.XGateway = nil
	if enablement != nil {
		p.XGateway = &manifest.ProviderXGateway{ConnectionEnablement: enablement}
	}
	return &manifest.Catalog{Apps: []*manifest.App{{ID: p.App, Providers: []*manifest.Provider{&p}}}}, &p
}

// Only a v1 declaration enabling connect, list_tools and invoke lets a shared
// key admit the app; anything less is connection_disabled. With no runtime the
// refusal is still runtime_unavailable, as it was.
func TestSharedKeyAppNeedsItsConnectionEnabled(t *testing.T) {
	enabled := func() *manifest.ConnectionEnablementDeclaration {
		return &manifest.ConnectionEnablementDeclaration{SchemaVersion: 1, Enabled: true, Operations: []string{"connect", "list_tools", "invoke"}}
	}
	for _, tc := range []struct {
		name        string
		declaration *manifest.ConnectionEnablementDeclaration
		want        string
	}{
		{"enabled", enabled(), ""},
		{"no declaration", nil, "connection_disabled"},
		{"disabled", &manifest.ConnectionEnablementDeclaration{SchemaVersion: 1, Enabled: false, Operations: []string{"connect", "list_tools", "invoke"}}, "connection_disabled"},
		{"unknown schema", &manifest.ConnectionEnablementDeclaration{SchemaVersion: 2, Enabled: true, Operations: []string{"connect", "list_tools", "invoke"}}, "connection_disabled"},
		{"connect only", &manifest.ConnectionEnablementDeclaration{SchemaVersion: 1, Enabled: true, Operations: []string{"connect"}}, "connection_disabled"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cat, p := sharedKeyCatalog(t, tc.declaration)
			gate, err := NewClientAdmission(cat, apiKeyRuntime)
			if err != nil {
				t.Fatal(err)
			}
			if r := reasonOf(gate.AdmitClient(sharedKeyRequest(p)).Denial); r != tc.want {
				t.Fatalf("reason %q, want %q", r, tc.want)
			}
		})
	}
	cat, p := sharedKeyCatalog(t, nil)
	gate, err := NewClientAdmission(cat, "")
	if err != nil {
		t.Fatal(err)
	}
	if r := reasonOf(gate.AdmitClient(sharedKeyRequest(p)).Denial); r != "runtime_unavailable" {
		t.Fatalf("without a runtime: reason %q, want runtime_unavailable", r)
	}
	disabledGate, err := NewClientAdmission(cat, apiKeyRuntime)
	if err != nil {
		t.Fatal(err)
	}
	moved := sharedKeyRequest(p)
	moved.Bound = &mcp.ClientBinding{CatalogRef: moved.CatalogRef, URL: moved.URL}
	moved.CatalogRef = ""
	if r := reasonOf(disabledGate.AdmitClient(moved).Denial); r != "binding_changed" {
		t.Fatalf("a binding moved off the catalog: reason %q, want binding_changed", r)
	}
	enabledCat, q := sharedKeyCatalog(t, enabled())
	enabledGate, err := NewClientAdmission(enabledCat, apiKeyRuntime)
	if err != nil {
		t.Fatal(err)
	}
	req := sharedKeyRequest(q)
	req.Bound = &mcp.ClientBinding{CatalogRef: req.CatalogRef, URL: apiKeyRuntime + "/sendgrid/mcp"}
	if r := reasonOf(enabledGate.AdmitClient(req).Denial); r != "binding_changed" {
		t.Fatalf("a changed binding: reason %q, want binding_changed", r)
	}
}
