package mcpmock

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"slices"
	"strings"
	"testing"
)

func TestCatalogOAuthDistinctHostAndPrivateTrust(t *testing.T) {
	const mcp = "mcp.e2e-public.test:8443"
	const reg = "registration.e2e-public.test:8443"
	const as = "/.well-known/oauth-authorization-server"
	const prm = "/.well-known/oauth-protected-resource/mcp"
	fix, err := LoadFixtures(fixtureDir)
	if err != nil {
		t.Fatal(err)
	}
	mock, err := New(Config{Auth: "oauth", PublicURL: "https://" + mcp, RegistrationURL: "https://" + reg + "/register"}, fix)
	if err != nil {
		t.Fatal(err)
	}
	srv := httptest.NewTLSServer(mock.Handler())
	defer srv.Close()
	srv.Client().CheckRedirect = noRedirect.CheckRedirect
	const client = `{"redirect_uris":["` + testRedirect + `"],"token_endpoint_auth_method":"none"}`
	call := func(c *http.Client, method, host, path, body string) (*http.Response, error) {
		t.Helper()
		req, err := http.NewRequest(method, srv.URL+path, strings.NewReader(body))
		if err != nil {
			t.Fatal(err)
		}
		req.Host = host
		if method == "POST" {
			if path == "/register" {
				req.Header.Set("Content-Type", "application/json")
			} else {
				req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
			}
		}
		return c.Do(req)
	}
	trusted := func(method, host, path, body string, status int, out any) string {
		t.Helper()
		res, err := call(srv.Client(), method, host, path, body)
		if err != nil {
			t.Fatal(err)
		}
		defer res.Body.Close()
		if res.StatusCode != status {
			t.Fatalf("%s %s %s: got %d, want %d", method, host, path, res.StatusCode, status)
		}
		if out != nil {
			if err := json.NewDecoder(res.Body).Decode(out); err != nil {
				t.Fatal(err)
			}
		}
		return res.Header.Get("Location")
	}
	for _, phase := range []struct{ method, host, path, body string }{
		{"GET", mcp, prm, ""},
		{"POST", reg, "/register", client},
		{"POST", mcp, "/token", "code=never-sent"},
	} {
		res, err := call(http.DefaultClient, phase.method, phase.host, phase.path, phase.body)
		if res != nil {
			res.Body.Close()
		}
		if err == nil || !strings.Contains(err.Error(), "certificate") {
			t.Fatalf("untrusted %s reached HTTP or refused for a non-TLS reason: %v", phase.path, err)
		}
	}
	read := func() []oauthRequestCount {
		t.Helper()
		var got []oauthRequestCount
		trusted("GET", mcp, "/__control/oauth/request-counts", "", 200, &got)
		return got
	}
	if got := read(); len(got) != 0 {
		t.Fatal("untrusted TLS left an HTTP receipt")
	}
	trusted("GET", mcp, prm, "", 200, nil)
	var metadata map[string]any
	trusted("GET", mcp, as, "", 200, &metadata)
	if metadata["registration_endpoint"] != "https://"+reg+"/register" || metadata["token_endpoint"] != "https://"+mcp+"/token" {
		t.Fatal("registration must move to the discovered host without moving the token endpoint")
	}
	trusted("POST", mcp, "/register", client, 404, nil)
	var registered registration
	trusted("POST", reg, "/register", client, 201, &registered)
	verifier, challenge := pkcePair()
	q := authQuery(registered.ClientID, mock.resourceURI(), challenge, "S256")
	trusted("GET", mcp, "/authorize?"+q.Encode(), "", 200, nil)
	q.Set("decision", "approve")
	location, err := url.Parse(trusted("POST", mcp, "/authorize", q.Encode(), 302, nil))
	if err != nil || location.Query().Get("code") == "" || location.Query().Get("iss") != "https://"+mcp {
		t.Fatal("consent did not return to the client with the mock issuer and a code")
	}
	form := url.Values{
		"grant_type": {"authorization_code"}, "client_id": {registered.ClientID}, "redirect_uri": {testRedirect},
		"code": {location.Query().Get("code")}, "code_verifier": {verifier}, "resource": {mock.resourceURI()},
	}
	var token map[string]any
	trusted("POST", mcp, "/token", form.Encode(), 200, &token)
	if token["access_token"] == nil {
		t.Fatal("a trusted exchange did not return an access token")
	}
	want := []oauthRequestCount{
		{oauthRequest{"GET", as, mcp}, 1},
		{oauthRequest{"GET", prm, mcp}, 1},
		{oauthRequest{"POST", "/register", mcp}, 1},
		{oauthRequest{"POST", "/register", reg}, 1},
		{oauthRequest{"POST", "/token", mcp}, 1},
	}
	if got := read(); !slices.Equal(got, want) {
		t.Fatalf("unexpected OAuth request counts: got %v, want %v", got, want)
	}
}
