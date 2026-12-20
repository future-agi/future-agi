package mcpmock

import (
	"encoding/base64"
	"encoding/json"
	"io"
	"net/http"
	"regexp"
	"slices"
	"strings"
	"testing"
)

var headingPattern = regexp.MustCompile(`(?s)<h1[^>]*>(.*?)</h1>`)

// registerRaw registers a public client from a raw metadata document and
// returns its client id and the registration response.
func registerRaw(t *testing.T, base, metadata string) (string, map[string]any) {
	t.Helper()
	resp, err := http.Post(base+"/register", "application/json", strings.NewReader(metadata))
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	out := map[string]any{}
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil || resp.StatusCode != http.StatusCreated {
		t.Fatalf("register %s = %d %v", metadata, resp.StatusCode, out)
	}
	id, _ := out["client_id"].(string)
	if id == "" {
		t.Fatalf("register %s: no client_id", metadata)
	}
	return id, out
}

// consentFor GETs the consent page for clientID and returns the page and its
// first heading.
func consentFor(t *testing.T, m *Mock, base, clientID string) (page, heading string) {
	t.Helper()
	_, challenge := pkcePair()
	resp, err := noRedirect.Get(base + "/authorize?" + authQuery(clientID, m.resourceURI(), challenge, "S256").Encode())
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("consent for %s = %d %s", clientID, resp.StatusCode, body)
	}
	match := headingPattern.FindStringSubmatch(string(body))
	if match == nil {
		t.Fatalf("consent for %s has no heading: %s", clientID, body)
	}
	return string(body), strings.TrimSpace(match[1])
}

// TestConsentPageNamesTheRegisteredClient: like a real vendor, the mock's
// consent page names the client by the client_name it registered, says which
// site it is from (client_uri's host), and keeps the form the e2e walks drive.
func TestConsentPageNamesTheRegisteredClient(t *testing.T) {
	m, srv := testMock(t, "2026", "oauth")

	named, _ := registerRaw(t, srv.URL, `{"redirect_uris":["`+testRedirect+`"],"token_endpoint_auth_method":"none",`+
		`"client_name":"Future AGI","client_uri":"http://localhost:3031"}`)
	page, heading := consentFor(t, m, srv.URL, named)
	if heading != "Authorize Future AGI" {
		t.Errorf("heading = %q, want %q", heading, "Authorize Future AGI")
	}
	if strings.Contains(heading, named) {
		t.Errorf("heading %q names the generated client id %q", heading, named)
	}
	if !strings.Contains(page, "localhost:3031") {
		t.Errorf("the page does not say the client is from localhost:3031: %s", page)
	}
	for _, want := range []string{
		`<title>mcpmock consent</title>`,
		`name="viewport"`,
		`<input type="hidden" name="client_id" value="` + named + `">`,
		`<input type="hidden" name="login_hint" value="mcpmock-user">`,
		`<button type="submit" name="decision" value="approve">Approve</button>`,
		`<button type="submit" name="decision" value="deny">Deny</button>`,
		m.resourceURI(), "mcpmock-user",
	} {
		if !strings.Contains(page, want) {
			t.Errorf("the consent page lost %q: %s", want, page)
		}
	}

	unnamed := registerClient(t, srv.URL, "none").ClientID
	if _, heading := consentFor(t, m, srv.URL, unnamed); heading != "Authorize "+unnamed {
		t.Errorf("unnamed client heading = %q, want %q", heading, "Authorize "+unnamed)
	}

	hostile, registered := registerRaw(t, srv.URL, `{"redirect_uris":["`+testRedirect+`"],"token_endpoint_auth_method":"none",`+
		`"client_name":"<script>alert(1)</script>\"&","client_uri":"javascript:alert(1)"}`)
	if _, kept := registered["client_uri"]; kept {
		t.Errorf("a non-http(s) client_uri was kept: %v", registered["client_uri"])
	}
	page, heading = consentFor(t, m, srv.URL, hostile)
	if strings.Contains(page, "<script>") || strings.Contains(page, "javascript:") {
		t.Errorf("the hostile client metadata reached the page unescaped: %s", page)
	}
	if !strings.Contains(heading, "&lt;script&gt;alert(1)&lt;/script&gt;") {
		t.Errorf("hostile heading = %q, want the escaped client_name", heading)
	}
	if _, registered := registerRaw(t, srv.URL, `{"redirect_uris":["`+testRedirect+`"],"token_endpoint_auth_method":"none",`+
		`"client_uri":"/relative"}`); registered["client_uri"] != nil {
		t.Errorf("a relative client_uri was kept: %v", registered["client_uri"])
	}
}

// TestConsentPageNamesPreRegisteredClients: a client registered in advance
// is named by its client_name too.
func TestConsentPageNamesPreRegisteredClients(t *testing.T) {
	var client OAuthClient
	if err := json.Unmarshal([]byte(`{"redirect_uris":["`+testRedirect+`"],"token_endpoint_auth_method":"none",`+
		`"grant_types":["authorization_code"],"response_types":["code"],`+
		`"client_name":"Future AGI","client_uri":"https://console.e2e-public.test"}`), &client); err != nil {
		t.Fatal(err)
	}
	m, srv := testMockWith(t, "2026", Config{Auth: "oauth", OAuthClients: map[string]OAuthClient{"prereg-client": client}})
	page, heading := consentFor(t, m, srv.URL, "prereg-client")
	if heading != "Authorize Future AGI" || !strings.Contains(page, "console.e2e-public.test") {
		t.Errorf("pre-registered heading = %q, want %q and the client_uri host: %s", heading, "Authorize Future AGI", page)
	}
}

var (
	fromPattern        = regexp.MustCompile(`(?s)<p class="from">(.*?)</p>`)
	permissionsPattern = regexp.MustCompile(`(?s)<dt>Permissions</dt><dd>(.*?)</dd>`)
	returnsToPattern   = regexp.MustCompile(`(?s)<dt>Returns to</dt><dd>(.*?)</dd>`)
	tagPattern         = regexp.MustCompile(`<[^>]*>`)
)

// rowFor is the inner HTML of the first match of pattern in page, or fails.
func rowFor(t *testing.T, page string, pattern *regexp.Regexp) string {
	t.Helper()
	match := pattern.FindStringSubmatch(page)
	if match == nil {
		t.Fatalf("no %s on the consent page: %s", pattern, page)
	}
	return match[1]
}

// consentWith GETs the consent page for clientID with the request's scope set
// to scope ("" sends none).
func consentWith(t *testing.T, m *Mock, base, clientID, scope string) string {
	t.Helper()
	_, challenge := pkcePair()
	q := authQuery(clientID, m.resourceURI(), challenge, "S256")
	if scope == "" {
		q.Del("scope")
	} else {
		q.Set("scope", scope)
	}
	resp, err := noRedirect.Get(base + "/authorize?" + q.Encode())
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("consent for %s = %d %s", clientID, resp.StatusCode, body)
	}
	return string(body)
}

// statement is a compact JWS with the given header and claims and a dummy
// signature (the mock never checks one).
func statement(t *testing.T, header, claims map[string]any) string {
	t.Helper()
	segment := func(v map[string]any) string {
		raw, err := json.Marshal(v)
		if err != nil {
			t.Fatal(err)
		}
		return base64.RawURLEncoding.EncodeToString(raw)
	}
	return segment(header) + "." + segment(claims) + ".c2lnbmF0dXJl"
}

// futureAGIStatement is the statement a hosted connect app's client sends.
func futureAGIStatement(t *testing.T) string {
	return statement(t, map[string]any{"alg": "HS256", "typ": "JWT"},
		map[string]any{"iss": "Future AGI", "software_id": "6f1d2c4e-0000-5000-8000-000000000001", "client_name": "Acme Travel"})
}

// TestConsentPageShowsTheAppLogoPermissionsAndReturnPath: the consent page
// shows what a real vendor shows from the registered metadata: the logo
// beside a heading that names the app alone, one line under it with the
// client's site and "via" the publisher its software statement names (never
// the name again), the requested access in readable words with the raw scope
// after it, and the return address, which wraps only after a slash.
func TestConsentPageShowsTheAppLogoPermissionsAndReturnPath(t *testing.T) {
	m, srv := testMock(t, "2026", "oauth")
	const logo = "http://localhost:8100/connect/app-mark/signed-value.svg"
	signed := futureAGIStatement(t)
	id, registered := registerRaw(t, srv.URL, `{"redirect_uris":["`+testRedirect+`"],"token_endpoint_auth_method":"none",`+
		`"client_name":"Acme Travel","client_uri":"http://localhost:3031",`+
		`"logo_uri":"`+logo+`","scope":"  mcp   openid ","software_id":"6f1d2c4e-0000-5000-8000-000000000001",`+
		`"software_statement":"`+signed+`"}`)
	if registered["logo_uri"] != logo || registered["scope"] != "mcp openid" {
		t.Errorf("registration kept logo_uri %v and scope %v, want %q and %q", registered["logo_uri"], registered["scope"], logo, "mcp openid")
	}
	if registered["software_statement"] != signed || registered["software_id"] != "6f1d2c4e-0000-5000-8000-000000000001" {
		t.Errorf("registration did not keep the software statement and id: %v", registered)
	}

	page, heading := consentFor(t, m, srv.URL, id)
	if heading != "Authorize Acme Travel" {
		t.Errorf("heading = %q", heading)
	}
	wantHeader := `<header><img src="` + logo + `" alt="" width="48" height="48" referrerpolicy="no-referrer"><h1>Authorize Acme Travel</h1></header>`
	if !strings.Contains(page, wantHeader) {
		t.Errorf("the logo is not beside the heading, want %s in: %s", wantHeader, page)
	}
	if from := rowFor(t, page, fromPattern); from != "localhost:3031 · via Future AGI" {
		t.Errorf("p.from = %q", from)
	}
	if n := strings.Count(page, `<p class="from">`); n != 1 {
		t.Errorf("%d host lines, want one", n)
	}
	if !strings.Contains(page, "@media (max-width:30rem){h1{font-size:1.25rem}") {
		t.Errorf("the heading does not shrink on a narrow screen: %s", page)
	}
	if strings.Contains(page, `class="legal"`) {
		t.Errorf("a client with no policy_uri or tos_uri shows legal links: %s", page)
	}
	if !strings.Contains(page, "<b>Acme Travel</b> asks for access to this MCP server on your behalf.") {
		t.Errorf("the access sentence is gone: %s", page)
	}
	// The request asks for mcp (authQuery), so that is what the page lists.
	perms := rowFor(t, page, permissionsPattern)
	if perms != `<ul><li>Use this server&#39;s tools as you <code class="scope">mcp</code></li></ul>` {
		t.Errorf("Permissions = %s", perms)
	}
	if strings.Contains(page, "<dt>Scope</dt>") {
		t.Errorf("the raw Scope row is still there: %s", page)
	}
	for _, row := range []string{"<dt>Server</dt>", "<dt>Signed in as</dt>", "<dt>Returns to</dt>"} {
		if !strings.Contains(page, row) {
			t.Errorf("the page lost the %s row", row)
		}
	}
	returns := rowFor(t, page, returnsToPattern)
	if returns != `<code class="path">http://127.0.0.1:9/<wbr>callback</code>` {
		t.Errorf("Returns to = %s", returns)
	}
	if text := tagPattern.ReplaceAllString(returns, ""); text != testRedirect {
		t.Errorf("Returns to reads %q, want %q", text, testRedirect)
	}
	if !strings.Contains(page, `<form method="post" action="/authorize">`) {
		t.Errorf("the form no longer posts to the authorize path: %s", page)
	}
	if !strings.Contains(page, `<input type="hidden" name="scope" value="mcp">`) {
		t.Errorf("the form no longer carries the requested scope: %s", page)
	}
	for _, rule := range []string{`name="color-scheme" content="light dark"`, "background:Canvas", "@media (max-width:30rem)", "minmax(0,1fr)"} {
		if !strings.Contains(page, rule) {
			t.Errorf("the page lost %q (dark mode or narrow layout)", rule)
		}
	}
}

// TestConsentPagePermissionsReadAsWords: each distinct requested scope is
// listed once, in order; a scope the mock has no words for shows as itself;
// with no scope in the request the registered scope is listed; with neither
// there is no Permissions row; a scope is escaped like any other input.
func TestConsentPagePermissionsReadAsWords(t *testing.T) {
	m, srv := testMock(t, "2026", "oauth")
	plain := registerClient(t, srv.URL, "none").ClientID

	perms := rowFor(t, consentWith(t, m, srv.URL, plain, "mcp files.read mcp offline_access"), permissionsPattern)
	want := `<ul><li>Use this server&#39;s tools as you <code class="scope">mcp</code></li>` +
		`<li><code>files.read</code></li>` +
		`<li>Keep access when you are not using it <code class="scope">offline_access</code></li></ul>`
	if perms != want {
		t.Errorf("Permissions = %s\nwant %s", perms, want)
	}

	if page := consentWith(t, m, srv.URL, plain, ""); strings.Contains(page, "<dt>Permissions</dt>") {
		t.Errorf("a request with no scope from a client that registered none lists permissions: %s", page)
	}
	scoped, _ := registerRaw(t, srv.URL, `{"redirect_uris":["`+testRedirect+`"],"token_endpoint_auth_method":"none","scope":"mcp"}`)
	if perms := rowFor(t, consentWith(t, m, srv.URL, scoped, ""), permissionsPattern); !strings.Contains(perms, "Use this server&#39;s tools as you") {
		t.Errorf("with no requested scope the registered one is not listed: %s", perms)
	}

	page := consentWith(t, m, srv.URL, plain, `<script>x</script>`)
	if strings.Contains(page, "<script>") || !strings.Contains(page, "&lt;script&gt;x&lt;/script&gt;") {
		t.Errorf("a hostile scope reached the page unescaped: %s", page)
	}
}

// TestConsentPageDropsABadLogo: a logo_uri that is not an absolute http(s)
// URL is dropped at registration, and a client without a logo gets no image.
func TestConsentPageDropsABadLogo(t *testing.T) {
	m, srv := testMock(t, "2026", "oauth")
	for _, bad := range []string{"javascript:alert(1)", "/connect/app-mark/x.svg", "data:image/svg+xml,<svg/>", "https://" + strings.Repeat("a", 2048) + ".test/x.svg"} {
		meta, _ := json.Marshal(map[string]any{"redirect_uris": []string{testRedirect}, "token_endpoint_auth_method": "none",
			"client_name": "Acme Travel", "logo_uri": bad})
		id, registered := registerRaw(t, srv.URL, string(meta))
		if _, kept := registered["logo_uri"]; kept {
			t.Errorf("logo_uri %.40q was kept", bad)
		}
		if page, _ := consentFor(t, m, srv.URL, id); strings.Contains(page, "<img") {
			t.Errorf("logo_uri %.40q reached the page: %s", bad, page)
		}
	}
	if page, _ := consentFor(t, m, srv.URL, registerClient(t, srv.URL, "none").ClientID); strings.Contains(page, "<img") {
		t.Errorf("a client without a logo_uri shows an image: %s", page)
	}
}

// TestConsentPageHostLine: the line under the heading shows the client_uri
// host and the statement's publisher, either alone when the client
// registered only one, and is absent with neither. A statement that is not a
// compact JWS of two JSON objects is dropped at registration; one with no
// usable iss is kept but names no publisher; a hostile iss is escaped.
func TestConsentPageHostLine(t *testing.T) {
	m, srv := testMock(t, "2026", "oauth")
	hs256 := map[string]any{"alg": "HS256"}
	register := func(fields map[string]any) (string, map[string]any) {
		t.Helper()
		fields["redirect_uris"] = []string{testRedirect}
		fields["token_endpoint_auth_method"] = "none"
		fields["client_name"] = "Acme Travel"
		meta, _ := json.Marshal(fields)
		return registerRaw(t, srv.URL, string(meta))
	}
	fromOf := func(id string) (string, bool) {
		page, _ := consentFor(t, m, srv.URL, id)
		match := fromPattern.FindStringSubmatch(page)
		if match == nil {
			return "", false
		}
		return match[1], true
	}

	viaOnly, _ := register(map[string]any{"software_statement": futureAGIStatement(t)})
	if from, _ := fromOf(viaOnly); from != "via Future AGI" {
		t.Errorf("statement only: p.from = %q", from)
	}
	hostOnly, _ := register(map[string]any{"client_uri": "https://app.example.test/home"})
	if from, _ := fromOf(hostOnly); from != "app.example.test" {
		t.Errorf("client_uri only: p.from = %q", from)
	}
	neither, _ := register(map[string]any{})
	if from, shown := fromOf(neither); shown {
		t.Errorf("no client_uri and no statement: p.from = %q", from)
	}

	for name, bad := range map[string]string{
		"two segments":     "eyJhbGciOiJIUzI1NiJ9.eyJpc3MiOiJYIn0",
		"not base64":       "!!!.###.sig",
		"payload no json":  base64.RawURLEncoding.EncodeToString([]byte(`{"alg":"HS256"}`)) + "." + base64.RawURLEncoding.EncodeToString([]byte("nope")) + ".sig",
		"header no alg":    statement(t, map[string]any{"typ": "JWT"}, map[string]any{"iss": "Future AGI"}),
		"payload an array": base64.RawURLEncoding.EncodeToString([]byte(`{"alg":"HS256"}`)) + "." + base64.RawURLEncoding.EncodeToString([]byte(`["Future AGI"]`)) + ".sig",
		"oversized":        statement(t, hs256, map[string]any{"iss": "Future AGI", "pad": strings.Repeat("a", maxStatement)}),
	} {
		id, registered := register(map[string]any{"client_uri": "http://localhost:3031", "software_statement": bad})
		if _, kept := registered["software_statement"]; kept {
			t.Errorf("%s: the malformed statement was kept", name)
		}
		if from, _ := fromOf(id); from != "localhost:3031" {
			t.Errorf("%s: p.from = %q", name, from)
		}
	}

	for name, iss := range map[string]any{"no iss": nil, "number": 7, "too long": strings.Repeat("x", maxPublisher+1), "control": "Future\u0007AGI"} {
		claims := map[string]any{"software_id": "x"}
		if iss != nil {
			claims["iss"] = iss
		}
		signed := statement(t, hs256, claims)
		id, registered := register(map[string]any{"client_uri": "http://localhost:3031", "software_statement": signed})
		if registered["software_statement"] != signed {
			t.Errorf("%s: a well-formed statement was not kept", name)
		}
		if from, _ := fromOf(id); from != "localhost:3031" {
			t.Errorf("%s: p.from = %q, want no publisher", name, from)
		}
	}

	spaced, _ := register(map[string]any{"software_statement": statement(t, hs256, map[string]any{"iss": "  Future \n  AGI "})})
	if from, _ := fromOf(spaced); from != "via Future AGI" {
		t.Errorf("a spaced iss: p.from = %q", from)
	}
	hostile, _ := register(map[string]any{"software_statement": statement(t, hs256, map[string]any{"iss": `<script>x</script>`})})
	page, _ := consentFor(t, m, srv.URL, hostile)
	if strings.Contains(page, "<script>") || !strings.Contains(page, "via &lt;script&gt;x&lt;/script&gt;") {
		t.Errorf("a hostile publisher reached the page unescaped: %s", page)
	}
}

// TestConsentPageLinksPolicyAndTerms: a registered policy_uri and tos_uri
// are linked under the details, either alone; one that is not an absolute
// http(s) URL is dropped at registration and not linked.
func TestConsentPageLinksPolicyAndTerms(t *testing.T) {
	m, srv := testMock(t, "2026", "oauth")
	legalPattern := regexp.MustCompile(`(?s)<p class="legal">(.*?)</p>`)
	register := func(policy, terms string) (string, map[string]any) {
		t.Helper()
		meta, _ := json.Marshal(map[string]any{"redirect_uris": []string{testRedirect}, "token_endpoint_auth_method": "none",
			"client_name": "Acme Travel", "policy_uri": policy, "tos_uri": terms})
		return registerRaw(t, srv.URL, string(meta))
	}

	both, _ := register("https://app.example.test/privacy", "https://app.example.test/terms?a=1&b=2")
	page, _ := consentFor(t, m, srv.URL, both)
	want := `<a href="https://app.example.test/privacy" rel="noopener noreferrer">Privacy policy</a> · ` +
		`<a href="https://app.example.test/terms?a=1&amp;b=2" rel="noopener noreferrer">Terms of service</a>`
	if got := rowFor(t, page, legalPattern); got != want {
		t.Errorf("legal links = %s\nwant %s", got, want)
	}
	termsOnly, _ := register("", "http://localhost:3031/terms")
	page, _ = consentFor(t, m, srv.URL, termsOnly)
	if got := rowFor(t, page, legalPattern); got != `<a href="http://localhost:3031/terms" rel="noopener noreferrer">Terms of service</a>` {
		t.Errorf("terms only = %s", got)
	}
	for _, bad := range []string{"javascript:alert(1)", "/privacy", "data:text/html,x"} {
		id, registered := register(bad, bad)
		if registered["policy_uri"] != nil || registered["tos_uri"] != nil {
			t.Errorf("%q was kept: %v", bad, registered)
		}
		if page, _ := consentFor(t, m, srv.URL, id); strings.Contains(page, `class="legal"`) || strings.Contains(page, "javascript:") {
			t.Errorf("%q reached the page: %s", bad, page)
		}
	}
}

// TestBreakAfterSlashes: the return address is cut only after the slashes of
// its path, never inside scheme://, and the pieces join back exactly.
func TestBreakAfterSlashes(t *testing.T) {
	for raw, want := range map[string][]string{
		"http://localhost:8100/connect/callback/": {"http://localhost:8100/", "connect/", "callback/"},
		"https://app.example.test/cb?x=1":         {"https://app.example.test/", "cb?x=1"},
		"https://app.example.test":                {"https://app.example.test"},
		"relative/path":                           {"relative/", "path"},
		"":                                        nil,
	} {
		got := breakAfterSlashes(raw)
		if !slices.Equal(got, want) {
			t.Errorf("breakAfterSlashes(%q) = %q, want %q", raw, got, want)
		}
		if strings.Join(got, "") != raw {
			t.Errorf("breakAfterSlashes(%q) pieces join to %q", raw, strings.Join(got, ""))
		}
	}
}
