package mcpmock

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
)

const (
	stagingBase = "https://staging.example.test/_mock-connectors"
	stagingPath = "/_mock-connectors"
)

// stagingServer serves NewStaging over the shared fixtures. Requests go to
// the test server; the URLs the mock publishes name stagingBase, as the
// ingress would show them.
func stagingServer(t *testing.T) *httptest.Server {
	t.Helper()
	return stagingServerWith(t, nil)
}

// stagingServerWith is stagingServer with named redirect origins (nil: the
// public base's own origin), as a deploy sets MCPMOCK_REDIRECT_ORIGINS when the
// product's sign-in callback is on another host than the mock.
func stagingServerWith(t *testing.T, redirectOrigins []string) *httptest.Server {
	t.Helper()
	fix, err := LoadFixtures(fixtureDir)
	if err != nil {
		t.Fatal(err)
	}
	h, err := NewStaging(StagingConfig{PublicBase: stagingBase, Fixtures: fix, RedirectOrigins: redirectOrigins})
	if err != nil {
		t.Fatal(err)
	}
	srv := httptest.NewServer(h)
	t.Cleanup(srv.Close)
	return srv
}

func stagingGet(t *testing.T, rawURL string, headers ...string) (int, http.Header, []byte) {
	t.Helper()
	req, _ := http.NewRequest(http.MethodGet, rawURL, nil)
	for _, h := range headers {
		name, value, _ := strings.Cut(h, ":")
		req.Header.Set(strings.TrimSpace(name), strings.TrimSpace(value))
	}
	resp, err := noRedirect.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	return resp.StatusCode, resp.Header, body
}

func stagingJSON(t *testing.T, rawURL string) map[string]any {
	t.Helper()
	status, _, body := stagingGet(t, rawURL)
	if status != http.StatusOK {
		t.Fatalf("GET %s = %d, want 200: %s", rawURL, status, body)
	}
	out := map[string]any{}
	if err := json.Unmarshal(body, &out); err != nil {
		t.Fatalf("GET %s: not JSON: %v: %s", rawURL, err, body)
	}
	return out
}

// local turns a URL the mock published (under stagingBase) into the test
// server's URL for the same path, as the ingress would carry it.
func local(t *testing.T, srv *httptest.Server, published string) string {
	t.Helper()
	u, err := url.Parse(published)
	if err != nil || u.Host != "staging.example.test" {
		t.Fatalf("published URL %q is not on the staging host", published)
	}
	return srv.URL + u.RequestURI()
}

// The health check the staging kit probes is the only thing at /healthz.
func TestStagingHealthz(t *testing.T) {
	srv := stagingServer(t)
	status, _, body := stagingGet(t, srv.URL+stagingPath+"/healthz")
	if status != http.StatusOK {
		t.Fatalf("healthz = %d: %s", status, body)
	}
}

// The mock answers 404 to everything but its own path and the two
// path-inserted well-known documents at the host root: no root endpoint, no
// plain well-known document, no control API and no journal of received
// requests (the control API changes the mock's state, and the journal is
// credential hashes: neither is for the public).
func TestStagingServesOnlyItsOwnPaths(t *testing.T) {
	srv := stagingServer(t)
	for _, p := range []string{
		"/", "/healthz", "/mcp", "/mcp-key", "/authorize", "/token", "/register", "/sse",
		"/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp",
		"/.well-known/oauth-authorization-server", "/.well-known/oauth-authorization-server/other",
		"/.well-known/oauth-protected-resource/_mock-connectors-other",
		"/.well-known/openid-configuration", "/.well-known/openid-configuration/_mock-connectors",
		"/__health", "/__received", "/__control/health", "/__control/reset",
		stagingPath + "/__health", stagingPath + "/__received", stagingPath + "/__charges",
		stagingPath + "/__control/health", stagingPath + "/__control/oauth/received",
		stagingPath + "/nothing", stagingPath + "x/healthz", "/_mock-connectors%2Fhealthz", "/_mock-connectors%2fmcp-key",
		"/.well-known/oauth-authorization-server%2F_mock-connectors",
	} {
		if status, _, _ := stagingGet(t, srv.URL+p); status != http.StatusNotFound {
			t.Errorf("GET %s = %d, want 404", p, status)
		}
	}
	resp, err := http.Post(srv.URL+stagingPath+"/__control/reset", "application/json", strings.NewReader("{}"))
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusNotFound {
		t.Errorf("POST control reset = %d, want 404", resp.StatusCode)
	}
}

// The key endpoint takes only the mock's fixed synthetic key: a wrong key and
// no key are 401, the right one lists the tools.
func TestStagingKeyEndpointWantsTheFixedKey(t *testing.T) {
	srv := stagingServer(t)
	endpoint := srv.URL + stagingPath + "/mcp-key"
	init := map[string]any{"protocolVersion": "2025-11-25", "capabilities": map[string]any{},
		"clientInfo": map[string]any{"name": "t", "version": "1"}}
	for _, bad := range [][]string{nil, {"Authorization: Bearer wrong-key"}, {"Authorization: Bearer " + StagingKeyToken + "x"}, {"Authorization: " + StagingKeyToken}} {
		if r := rpc(t, endpoint, "initialize", 1, init, bad...); r.status != http.StatusUnauthorized {
			t.Errorf("headers %v: initialize = %d, want 401", bad, r.status)
		}
	}
	auth := "Authorization: Bearer " + StagingKeyToken
	r := rpc(t, endpoint, "initialize", 1, init, auth)
	if r.status != http.StatusOK || r.header.Get("Mcp-Session-Id") == "" {
		t.Fatalf("initialize with the key = %d, session %q: %s", r.status, r.header.Get("Mcp-Session-Id"), r.body)
	}
	sid := "Mcp-Session-Id: " + r.header.Get("Mcp-Session-Id")
	rpc(t, endpoint, "notifications/initialized", nil, nil, auth, sid)
	list := rpc(t, endpoint, "tools/list", 2, nil, auth, sid)
	if list.status != http.StatusOK || !strings.Contains(string(list.body), `"echo"`) {
		t.Fatalf("tools/list = %d: %s", list.status, list.body)
	}
	call := rpc(t, endpoint, "tools/call", 3, map[string]any{"name": "echo", "arguments": map[string]any{"message": "hello staging"}}, auth, sid)
	if call.status != http.StatusOK || !strings.Contains(string(call.body), "hello staging") {
		t.Fatalf("echo = %d: %s", call.status, call.body)
	}
}

// Every URL the OAuth mock publishes names the public base, and every one of
// them (the challenge's resource_metadata, the protected-resource document,
// the issuer's metadata at its three places) is served through the public
// path or the root path-inserted forms Django reads.
func TestStagingPublishesOnlyPublicBaseURLs(t *testing.T) {
	srv := stagingServer(t)
	// Django: protected-resource metadata at the root, path inserted.
	prm := stagingJSON(t, srv.URL+"/.well-known/oauth-protected-resource"+stagingPath+"/mcp")
	if prm["resource"] != stagingBase+"/mcp" {
		t.Errorf("resource = %v, want %s/mcp", prm["resource"], stagingBase)
	}
	servers, _ := prm["authorization_servers"].([]any)
	if len(servers) != 1 || servers[0] != stagingBase {
		t.Fatalf("authorization_servers = %v, want [%s]", servers, stagingBase)
	}
	// RFC 8414 path insertion for the issuer, at the host root.
	meta := stagingJSON(t, srv.URL+"/.well-known/oauth-authorization-server"+stagingPath)
	if meta["issuer"] != stagingBase {
		t.Errorf("issuer = %v, want %s", meta["issuer"], stagingBase)
	}
	for _, key := range []string{"authorization_endpoint", "token_endpoint", "registration_endpoint", "revocation_endpoint"} {
		v, _ := meta[key].(string)
		if !strings.HasPrefix(v, stagingBase+"/") {
			t.Errorf("%s = %q, want a URL under %s/", key, v, stagingBase)
		}
	}
	// The same document under the base, as OIDC discovery appends it to an
	// issuer that has a path (the third place Django tries).
	oidc := stagingJSON(t, srv.URL+stagingPath+"/.well-known/openid-configuration")
	if oidc["issuer"] != stagingBase || oidc["token_endpoint"] != meta["token_endpoint"] {
		t.Errorf("openid-configuration under the base differs from the authorization server metadata: %v", oidc)
	}
	// And RFC 8414 / RFC 9728 under the base, for clients that append the
	// well-known name to the base.
	if under := stagingJSON(t, srv.URL+stagingPath+"/.well-known/oauth-authorization-server"); under["issuer"] != stagingBase {
		t.Errorf("authorization server metadata under the base names issuer %v", under["issuer"])
	}
	if under := stagingJSON(t, srv.URL+stagingPath+"/.well-known/oauth-protected-resource/mcp"); under["resource"] != stagingBase+"/mcp" {
		t.Errorf("protected-resource metadata under the base names resource %v", under["resource"])
	}
	// The unauthenticated 401 names a resource_metadata URL that is served.
	r := rpc(t, srv.URL+stagingPath+"/mcp", "initialize", 1, map[string]any{"protocolVersion": "2025-11-25"})
	if r.status != http.StatusUnauthorized {
		t.Fatalf("initialize without a token = %d, want 401", r.status)
	}
	challenge := r.header.Get("Www-Authenticate")
	_, after, ok := strings.Cut(challenge, `resource_metadata="`)
	if !ok {
		t.Fatalf("challenge %q has no resource_metadata", challenge)
	}
	published, _, _ := strings.Cut(after, `"`)
	if !strings.HasPrefix(published, stagingBase+"/") {
		t.Fatalf("resource_metadata %q is not under %s", published, stagingBase)
	}
	if got := stagingJSON(t, local(t, srv, published)); got["resource"] != stagingBase+"/mcp" {
		t.Errorf("the challenge's metadata names resource %v", got["resource"])
	}
	// The key endpoint is not an OAuth resource: no metadata for it.
	if status, _, _ := stagingGet(t, srv.URL+"/.well-known/oauth-protected-resource"+stagingPath+"/mcp-key"); status != http.StatusNotFound {
		t.Errorf("protected-resource metadata for the key endpoint = %d, want 404", status)
	}
}

// A person signs in through the consent page with every request going
// through the public path: register, authorize (the page's form posts back
// under the base path, not to the host root), approve or deny, exchange the
// code, and call the tool with the token.
func TestStagingOAuthSignInThroughThePublicPath(t *testing.T) {
	// The product's callback is on another host than the mock, so the deploy
	// names that host's origin.
	srv := stagingServerWith(t, []string{"https://app.example.test"})
	reg := func() (clientID, secret string) {
		body := `{"redirect_uris":["https://app.example.test/callback"],"token_endpoint_auth_method":"client_secret_post","grant_types":["authorization_code","refresh_token"],"response_types":["code"]}`
		resp, err := http.Post(srv.URL+stagingPath+"/register", "application/json", strings.NewReader(body))
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		var out map[string]any
		_ = json.NewDecoder(resp.Body).Decode(&out)
		if resp.StatusCode != http.StatusCreated {
			t.Fatalf("register = %d: %v", resp.StatusCode, out)
		}
		return out["client_id"].(string), out["client_secret"].(string)
	}
	clientID, secret := reg()
	verifier, challenge := pkcePair()
	query := url.Values{"response_type": {"code"}, "client_id": {clientID}, "redirect_uri": {"https://app.example.test/callback"},
		"state": {"st-9"}, "scope": {"mcp"}, "resource": {stagingBase + "/mcp"},
		"code_challenge": {challenge}, "code_challenge_method": {"S256"}}
	status, _, page := stagingGet(t, srv.URL+stagingPath+"/authorize?"+query.Encode())
	if status != http.StatusOK {
		t.Fatalf("authorize = %d: %s", status, page)
	}
	if !strings.Contains(string(page), `action="`+stagingPath+`/authorize"`) {
		t.Fatalf("the consent form does not post under the base path:\n%s", page)
	}
	form := url.Values{}
	for k, v := range query {
		form[k] = v
	}
	// Deny: the redirect carries access_denied, state and iss.
	form.Set("decision", "deny")
	resp, err := noRedirect.PostForm(srv.URL+stagingPath+"/authorize", form)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	denied, _ := url.Parse(resp.Header.Get("Location"))
	if resp.StatusCode != http.StatusFound || denied.Query().Get("error") != "access_denied" || denied.Query().Get("state") != "st-9" || denied.Query().Get("iss") != stagingBase {
		t.Fatalf("deny = %d %s", resp.StatusCode, resp.Header.Get("Location"))
	}
	// Approve.
	form.Set("decision", "approve")
	resp, err = noRedirect.PostForm(srv.URL+stagingPath+"/authorize", form)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	approved, _ := url.Parse(resp.Header.Get("Location"))
	code := approved.Query().Get("code")
	if resp.StatusCode != http.StatusFound || code == "" || approved.Query().Get("iss") != stagingBase {
		t.Fatalf("approve = %d %s", resp.StatusCode, resp.Header.Get("Location"))
	}
	status, tok := tokenCall(t, srv.URL+stagingPath, url.Values{"grant_type": {"authorization_code"}, "code": {code},
		"client_id": {clientID}, "client_secret": {secret}, "redirect_uri": {"https://app.example.test/callback"},
		"code_verifier": {verifier}, "resource": {stagingBase + "/mcp"}})
	access, _ := tok["access_token"].(string)
	if status != http.StatusOK || access == "" {
		t.Fatalf("token = %d: %v", status, tok)
	}
	endpoint := srv.URL + stagingPath + "/mcp"
	auth := "Authorization: Bearer " + access
	r := rpc(t, endpoint, "initialize", 1, map[string]any{"protocolVersion": "2025-11-25", "capabilities": map[string]any{},
		"clientInfo": map[string]any{"name": "t", "version": "1"}}, auth)
	if r.status != http.StatusOK {
		t.Fatalf("initialize with the token = %d: %s", r.status, r.body)
	}
	sid := "Mcp-Session-Id: " + r.header.Get("Mcp-Session-Id")
	call := rpc(t, endpoint, "tools/call", 2, map[string]any{"name": "echo", "arguments": map[string]any{"message": "signed in"}}, auth, sid)
	if call.status != http.StatusOK || !strings.Contains(string(call.body), "signed in") {
		t.Fatalf("echo with the token = %d: %s", call.status, call.body)
	}
	// The key is not a token: the OAuth endpoint refuses it.
	if r := rpc(t, endpoint, "initialize", 1, map[string]any{"protocolVersion": "2025-11-25"}, "Authorization: Bearer "+StagingKeyToken); r.status != http.StatusUnauthorized {
		t.Errorf("the fixed key on the OAuth endpoint = %d, want 401", r.status)
	}
}

// The public base must be a URL with a path of its own to serve under.
func TestNewStagingRefusesAPublicBaseWithoutAPath(t *testing.T) {
	fix, err := LoadFixtures(fixtureDir)
	if err != nil {
		t.Fatal(err)
	}
	for _, base := range []string{
		"", "staging.example.test/_mock-connectors", "https://staging.example.test", "https://staging.example.test/",
		"https://staging.example.test/_mock-connectors?x=1", "https://staging.example.test/_mock-connectors#f",
		"ftp://staging.example.test/_mock-connectors", "https://staging.example.test/__x", "https://staging.example.test/a//b", "https://staging.example.test/_mock-connectors/..", "https://staging.example.test/a/./b",
	} {
		if _, err := NewStaging(StagingConfig{PublicBase: base, Fixtures: fix}); err == nil {
			t.Errorf("PublicBase %q was accepted", base)
		}
	}
	if _, err := NewStaging(StagingConfig{PublicBase: stagingBase + "/", Fixtures: fix}); err != nil {
		t.Errorf("a trailing slash is not an error: %v", err)
	}
}

// With no public path set, the mock behaves as before: the consent page posts
// to /authorize and the endpoints are at the root.
func TestConsentPageActionIsRootWithoutAPublicPath(t *testing.T) {
	_, srv := testMock(t, "dual", "oauth")
	reg := `{"redirect_uris":["` + testRedirect + `"]}`
	resp, err := http.Post(srv.URL+"/register", "application/json", strings.NewReader(reg))
	if err != nil {
		t.Fatal(err)
	}
	var c map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&c)
	resp.Body.Close()
	_, challenge := pkcePair()
	q := authQuery(c["client_id"].(string), srv.URL+"/mcp", challenge, "S256")
	status, _, page := stagingGet(t, srv.URL+"/authorize?"+q.Encode())
	if status != http.StatusOK || !strings.Contains(string(page), `action="/authorize"`) {
		t.Fatalf("authorize = %d:\n%s", status, page)
	}
}

// The staging service is switched on by MCPMOCK_PUBLIC_BASE alone; it listens
// on :8080 unless MCPMOCK_LISTEN says another address. Unset, the binary stays
// the e2e mock.
func TestStagingEnv(t *testing.T) {
	env := func(m map[string]string) func(string) (string, bool) {
		return func(k string) (string, bool) { v, ok := m[k]; return v, ok }
	}
	if _, _, on, err := StagingEnv(env(nil)); on || err != nil {
		t.Fatalf("no variables: on %t, err %v; want off", on, err)
	}
	if _, _, on, err := StagingEnv(env(map[string]string{EnvStagingPublicBase: ""})); on || err != nil {
		t.Fatalf("empty %s: on %t, err %v; want off", EnvStagingPublicBase, on, err)
	}
	cfg, listen, on, err := StagingEnv(env(map[string]string{EnvStagingPublicBase: stagingBase}))
	if !on || err != nil || cfg.PublicBase != stagingBase || listen != ":8080" {
		t.Fatalf("base only: %+v %q %t %v", cfg, listen, on, err)
	}
	if _, listen, _, _ := StagingEnv(env(map[string]string{EnvStagingPublicBase: stagingBase, EnvStagingListen: "127.0.0.1:9"})); listen != "127.0.0.1:9" {
		t.Errorf("listen = %q", listen)
	}
	if _, _, _, err := StagingEnv(env(map[string]string{EnvStagingPublicBase: "https://staging.example.test"})); err == nil {
		t.Error("a base with no path was accepted")
	}
}

// Staging mode keeps no journal of requests or charges (it serves neither), so a
// long-lived instance does not grow.
func TestStagingKeepsNoJournal(t *testing.T) {
	fix, err := LoadFixtures(fixtureDir)
	if err != nil {
		t.Fatal(err)
	}
	m, err := New(Config{Auth: "bearer:k", Path: "/mcp"}, fix)
	if err != nil {
		t.Fatal(err)
	}
	m.DisableJournal()
	srv := httptest.NewServer(m.Handler())
	defer srv.Close()
	m.SetPublicURL(srv.URL)
	init := map[string]any{"protocolVersion": "2025-11-25", "capabilities": map[string]any{}, "clientInfo": map[string]any{"name": "t", "version": "1"}}
	r := rpc(t, srv.URL+"/mcp", "initialize", 1, init, "Authorization: Bearer k")
	sid := "Mcp-Session-Id: " + r.header.Get("Mcp-Session-Id")
	rpc(t, srv.URL+"/mcp", "tools/call", 2, map[string]any{"name": "echo", "arguments": map[string]any{"message": "x"}}, "Authorization: Bearer k", sid)
	rpc(t, srv.URL+"/mcp", "initialize", 3, init, "Authorization: Bearer wrong")
	if got := m.State().ReceivedLast(0, ""); len(got) != 0 {
		t.Errorf("%d journal entries kept", len(got))
	}
	if charges, _ := m.State().Charges(); len(charges) != 0 {
		t.Errorf("%d charges kept", len(charges))
	}
}
