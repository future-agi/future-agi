package catalogparts_test

import (
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"testing"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate/catalogparts"
)

func mustLoad(t *testing.T, dir string) *manifest.Catalog {
	t.Helper()
	cat, err := manifest.LoadDir(os.DirFS(dir))
	if err != nil {
		t.Fatalf("LoadDir(%s): %v", dir, err)
	}
	if len(cat.Apps) == 0 && dir == "../../../../catalog/connectors" {
		embedded, err := connectors.Embedded()
		if err != nil {
			t.Fatalf("connectors.Embedded(): %v", err)
		}
		return embedded.Records
	}
	return cat
}

func load(t *testing.T, dir string) credtemplate.Catalog {
	t.Helper()
	return catalogparts.FromManifest(mustLoad(t, dir))
}

// TestFromManifestReadsDeclaredParts: a catalog the loader accepts gives
// each provider's version and auth.credentialParts, field for field, and a
// template built from it sends the constant part from the catalog
// (Close's constant Close-Scope).
func TestFromManifestReadsDeclaredParts(t *testing.T) {
	cat := load(t, "testdata")
	version, parts, ok := cat.CredentialParts("close", "close-mcp")
	want := []credtemplate.Declared{
		{In: credtemplate.InHeader, Name: "Close-API-Key", Secret: true},
		{In: credtemplate.InHeader, Name: "Close-Scope", Value: "fixture-scope"},
	}
	if !ok || version != "1.3.0" || len(parts) != len(want) || parts[0] != want[0] || parts[1] != want[1] {
		t.Fatalf("CredentialParts = %q %+v %v, want 1.3.0 %+v", version, parts, ok, want)
	}
	for _, missing := range [][2]string{{"close", "other"}, {"other", "close-mcp"}} {
		if _, _, ok := cat.CredentialParts(missing[0], missing[1]); ok {
			t.Errorf("CredentialParts(%s, %s) found a provider", missing[0], missing[1])
		}
	}

	var got http.Header
	srv := httptest.NewServer(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) { got = r.Header.Clone() }))
	defer srv.Close()
	tpl, err := credtemplate.ForCatalogSecret(srv.URL+"/mcp",
		credtemplate.Secret{Type: "api_key", In: "header", Name: "Close-API-Key", Value: "close-test-value"}, cat, "close/close-mcp@1.0.0")
	if err != nil {
		t.Fatal(err)
	}
	resp, err := (&http.Client{Transport: tpl.RoundTripper(nil)}).Get(srv.URL + "/mcp")
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if got.Get("Close-Api-Key") != "close-test-value" || got.Get("Close-Scope") != "fixture-scope" {
		t.Fatalf("the request carried the key: %t, the scope: %q", got.Get("Close-Api-Key") != "", got.Get("Close-Scope"))
	}
}

// TestFromManifestOnCN1Fixtures: the valid fixture catalog. Its Stripe
// provider declares a bearer key in Authorization, which a bearer push
// matches; its Close provider declares Close-Scope as non-secret with no
// value, which nothing can supply, so it is refused, never sent in part.
func TestFromManifestOnCN1Fixtures(t *testing.T) {
	cat := load(t, "../../../connectorcatalog/manifest/testdata/valid")
	if _, err := credtemplate.ForCatalogSecret("https://h.example.com/mcp",
		credtemplate.Secret{Type: "bearer", Value: "st-test-value"}, cat, "stripe/stripe-mcp@1.0.0"); err != nil {
		t.Fatalf("stripe: %v", err)
	}
	_, err := credtemplate.ForCatalogSecret("https://h.example.com/mcp",
		credtemplate.Secret{Type: "api_key", In: "header", Name: "Close-API-Key", Value: "close-test-value"}, cat, "close/close-mcp@1.0.0")
	var ce *credtemplate.Error
	if !errors.As(err, &ce) || ce.Field != "catalog_ref" {
		t.Fatalf("close: err %v, want a refusal on catalog_ref", err)
	}
}

// TestFromManifestNil: no catalog is a nil Catalog, so every catalog_ref
// is refused.
func TestFromManifestNil(t *testing.T) {
	if catalogparts.FromManifest(nil) != nil {
		t.Fatal("FromManifest(nil) is not nil")
	}
}

// TestRepoRazorpaySendsBasicBeforeTheStoredToken: Razorpay's hosted MCP server
// wants "Authorization: Basic <base64(key_id:key_secret)>". The repo catalog
// declares the "Basic " prefix on one secret Authorization part; the customer
// stores the encoded token alone (as the vault does) and the request that
// reaches the server carries exactly "Basic <the stored token>", once, never
// "Bearer", and never in the query or on another origin.
func TestRepoRazorpaySendsBasicBeforeTheStoredToken(t *testing.T) {
	cat := load(t, "../../../../catalog/connectors")
	const token = "cnpwX3Rlc3RfYWJjOnNlY3JldC12YWx1ZQ=="
	var seen []http.Header
	var queries []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seen = append(seen, r.Header.Clone())
		queries = append(queries, r.URL.RawQuery)
	}))
	defer srv.Close()
	other := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "" {
			t.Error("a request to another origin carried the credential")
		}
	}))
	defer other.Close()

	tpl, err := credtemplate.ForCatalogSecret(srv.URL+"/mcp",
		credtemplate.Secret{Type: "api_key", Header: "Authorization", Value: token}, cat, "razorpay/api-key@2.0.0")
	if err != nil {
		t.Fatalf("ForCatalogSecret: %v", err)
	}
	rt := tpl.RoundTripper(http.DefaultTransport)
	for _, u := range []string{srv.URL + "/mcp", other.URL + "/x"} {
		req, _ := http.NewRequest(http.MethodGet, u, nil)
		resp, err := rt.RoundTrip(req)
		if err != nil {
			t.Fatalf("RoundTrip %s: %v", u, err)
		}
		resp.Body.Close()
	}
	if len(seen) != 1 {
		t.Fatalf("%d requests reached the server, want 1", len(seen))
	}
	got := seen[0].Values("Authorization")
	if len(got) != 1 || got[0] != "Basic "+token {
		t.Errorf("Authorization = %q, want exactly [Basic <token>]", got)
	}
	if queries[0] != "" {
		t.Errorf("query = %q, want none", queries[0])
	}
	// A token pushed already carrying the prefix is refused, not sent twice.
	if _, err := credtemplate.ForCatalogSecret(srv.URL+"/mcp",
		credtemplate.Secret{Type: "bearer", Value: token}, cat, "razorpay/api-key@2.0.0"); err == nil {
		t.Error("a bearer push for a Basic provider was accepted")
	}
}
