package vendors

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
)

const apiKeyRuntime = "https://runtime.example.test"

// The shipped Mailgun record: a shared API-key REST app with no OAuth client.
func apiKeyGate(t *testing.T) (*ClientAdmission, *manifest.Provider) {
	t.Helper()
	cat, err := connectors.Embedded()
	if err != nil {
		t.Fatal(err)
	}
	app := cat.Records.App("mailgun")
	if app == nil || app.Provider(k2Provider) == nil {
		t.Fatal("the shipped catalog has no mailgun futureagi-rest provider")
	}
	p := app.Provider(k2Provider)
	if p.Auth.Kind != manifest.AuthAPIKey || p.Auth.OAuth2 != nil {
		t.Fatalf("mailgun is not a plain API-key provider: kind %q oauth2 %v", p.Auth.Kind, p.Auth.OAuth2)
	}
	gate, err := NewClientAdmission(cat.Records, apiKeyRuntime)
	if err != nil {
		t.Fatal(err)
	}
	return gate, p
}

func apiKeyRequest(p *manifest.Provider) mcp.ClientAdmissionRequest {
	return mcp.ClientAdmissionRequest{
		OrgID: "org-a", ServerID: "mailgun",
		CatalogRef:     p.App + "/" + p.ID + "@" + p.Version,
		URL:            apiKeyRuntime + "/mailgun/mcp",
		CredentialMode: "shared",
	}
}

func reasonOf(d *mcp.Denial) string {
	if d == nil {
		return ""
	}
	m, _ := d.Metadata.(map[string]any)
	r, _ := m["reason"].(string)
	return r
}

// An app whose credential is the org's stored API key is admitted by that
// credential, not by an OAuth client source it does not have.
func TestAPIKeyRESTAppIsAdmittedByItsSharedCredential(t *testing.T) {
	gate, p := apiKeyGate(t)
	if got := gate.AdmitClient(apiKeyRequest(p)); got.Denial != nil {
		t.Fatalf("a shared API-key REST app was refused: %s", reasonOf(got.Denial))
	}
}

// The postures an API-key app is still refused in, each by its own reason.
func TestAPIKeyRESTAppRefusals(t *testing.T) {
	gate, p := apiKeyGate(t)
	for _, tc := range []struct {
		name   string
		mutate func(*mcp.ClientAdmissionRequest)
		want   string
	}{
		{"no organization", func(r *mcp.ClientAdmissionRequest) { r.OrgID = "" }, "posture_unavailable"},
		{"no credential", func(r *mcp.ClientAdmissionRequest) { r.CredentialMode = "none" }, "posture_unavailable"},
		{"a per-user credential", func(r *mcp.ClientAdmissionRequest) { r.CredentialMode = "per_user" }, "posture_unavailable"},
		{"an inline credential", func(r *mcp.ClientAdmissionRequest) { r.InlineAuth = true }, "posture_unavailable"},
		{"a managed server", func(r *mcp.ClientAdmissionRequest) { r.Managed = true }, "posture_unavailable"},
		{"a built-in server", func(r *mcp.ClientAdmissionRequest) { r.Builtin = true }, "posture_unavailable"},
		{"another endpoint", func(r *mcp.ClientAdmissionRequest) { r.URL = "https://elsewhere.example.test/mailgun/mcp" }, "endpoint_unavailable"},
		{"another app's endpoint", func(r *mcp.ClientAdmissionRequest) { r.URL = apiKeyRuntime + "/sendgrid/mcp" }, "endpoint_unavailable"},
		{"a changed binding", func(r *mcp.ClientAdmissionRequest) {
			r.Bound = &mcp.ClientBinding{CatalogRef: r.CatalogRef, URL: apiKeyRuntime + "/sendgrid/mcp"}
		}, "binding_changed"},
		{"another major version", func(r *mcp.ClientAdmissionRequest) { r.CatalogRef = p.App + "/" + p.ID + "@99.0.0" }, "client_source_unavailable"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := apiKeyRequest(p)
			tc.mutate(&req)
			got := gate.AdmitClient(req)
			if got.Denial == nil {
				t.Fatalf("admitted, want %s", tc.want)
			}
			if r := reasonOf(got.Denial); r != tc.want {
				t.Fatalf("reason %q, want %q", r, tc.want)
			}
		})
	}
}

// With no runtime configured every connector entry is still refused.
func TestAPIKeyRESTAppWithoutRuntimeIsRefused(t *testing.T) {
	_, p := apiKeyGate(t)
	cat, _ := connectors.Embedded()
	gate, err := NewClientAdmission(cat.Records, "")
	if err != nil {
		t.Fatal(err)
	}
	if r := reasonOf(gate.AdmitClient(apiKeyRequest(p)).Denial); r != "runtime_unavailable" {
		t.Fatalf("reason %q, want runtime_unavailable", r)
	}
}

// An OAuth connector with no client source is refused exactly as before.
func TestOAuthAppWithNoClientSourceIsStillRefused(t *testing.T) {
	cat := servedSetCatalog(t, nil)
	p := cat.App("google-docs").Providers[0]
	gate, err := NewClientAdmission(cat, apiKeyRuntime)
	if err != nil {
		t.Fatal(err)
	}
	for _, mode := range []string{"per_user", "shared"} {
		got := gate.AdmitClient(mcp.ClientAdmissionRequest{
			OrgID: "org-a", CatalogRef: p.App + "/" + p.ID + "@" + p.Version,
			URL: apiKeyRuntime + "/google-docs/mcp", CredentialMode: mode,
		})
		if r := reasonOf(got.Denial); r != "client_source_unavailable" {
			t.Fatalf("mode %s: reason %q, want client_source_unavailable", mode, r)
		}
	}
}

// The org's stored key, pushed with the server, is an API-key app's own
// credential: it admits the app. An OAuth app takes no pushed secret, so its
// per-user posture is refused with one, as it was when a pushed secret read as
// an inline credential.
func TestPushedKeyAdmitsAnAPIKeyAppAndRefusesAnOAuthApp(t *testing.T) {
	gate, p := apiKeyGate(t)
	req := apiKeyRequest(p)
	req.PushedSecret = true
	if got := gate.AdmitClient(req); got.Denial != nil {
		t.Fatalf("an API-key app with its pushed key was refused: %s", reasonOf(got.Denial))
	}

	cat := servedSetCatalog(t, []string{"org"})
	d := cat.App("google-docs").Providers[0]
	oauth, err := NewClientAdmission(cat, apiKeyRuntime)
	if err != nil {
		t.Fatal(err)
	}
	request := mcp.ClientAdmissionRequest{
		OrgID: "org-a", CatalogRef: d.App + "/" + d.ID + "@" + d.Version,
		URL: apiKeyRuntime + "/google-docs/mcp", CredentialMode: "per_user",
	}
	if got := oauth.AdmitClient(request); got.Denial != nil {
		t.Fatalf("the OAuth control was refused: %s", reasonOf(got.Denial))
	}
	request.PushedSecret = true
	if r := reasonOf(oauth.AdmitClient(request).Denial); r != "posture_unavailable" {
		t.Fatalf("an OAuth app with a pushed secret: reason %q, want posture_unavailable", r)
	}
}
