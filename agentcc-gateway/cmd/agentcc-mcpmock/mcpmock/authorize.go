package mcpmock

import (
	"encoding/json"
	"errors"
	"fmt"
	"html/template"
	"io"
	"net/http"
	"net/url"
	"slices"
	"strings"
	"time"
)

// authParams is one authorization request (query on GET, form on POST).
type authParams struct {
	ResponseType, ClientID, RedirectURI, State, Scope string
	Challenge, Method, Resource, Subject              string
}

func readAuthParams(v url.Values) authParams {
	return authParams{
		ResponseType: v.Get("response_type"), ClientID: v.Get("client_id"),
		RedirectURI: v.Get("redirect_uri"), State: v.Get("state"), Scope: v.Get("scope"),
		Challenge: v.Get("code_challenge"), Method: v.Get("code_challenge_method"),
		Resource: v.Get("resource"), Subject: v.Get("login_hint"),
	}
}

// redirectAllowed is OAuth 2.1's rule: HTTPS, or HTTP on a loopback host.
func redirectAllowed(raw string) bool {
	u, err := url.Parse(raw)
	if err != nil || !u.IsAbs() || u.Host == "" || u.Fragment != "" {
		return false
	}
	switch u.Scheme {
	case "https":
		return true
	case "http":
		h := u.Hostname()
		return h == "localhost" || h == "127.0.0.1" || h == "::1"
	}
	return false
}

// redirectFor is redirectAllowed plus, when the mock names its redirect
// origins, the rule that the URI's origin is one of them.
func (m *Mock) redirectFor(raw string) bool {
	if !redirectAllowed(raw) {
		return false
	}
	if len(m.cfg.RedirectOrigins) == 0 {
		return true
	}
	u, _ := url.Parse(raw)
	return slices.Contains(m.cfg.RedirectOrigins, strings.ToLower(u.Scheme+"://"+u.Host))
}

// redirectOrigins checks and normalises configured redirect origins: each is
// http(s)://host[:port] with no path, query or fragment, compared lower-case.
func redirectOrigins(in []string) ([]string, error) {
	var out []string
	for _, raw := range in {
		o := strings.TrimSpace(raw)
		u, err := url.Parse(o)
		if err != nil || (u.Scheme != "https" && u.Scheme != "http") || u.Host == "" ||
			(u.Path != "" && u.Path != "/") || u.RawQuery != "" || u.Fragment != "" || u.User != nil {
			return nil, fmt.Errorf("redirect origin %q must be scheme://host[:port] with nothing after it", raw)
		}
		o = strings.ToLower(u.Scheme + "://" + u.Host)
		if !slices.Contains(out, o) {
			out = append(out, o)
		}
	}
	return out, nil
}

// validate returns the OAuth error for a bad request, and whether it may be
// sent to the redirect_uri. It may not when the client is unregistered or the
// redirect_uri is not one it registered (RFC 6749 section 4.1.2.1): the
// resource owner sees the error instead.
func (m *Mock) validateAuth(p authParams) (code, desc string, redirectable bool) {
	switch {
	case p.ClientID == "" || !m.redirectFor(p.RedirectURI) || !m.registeredRedirect(p.ClientID, p.RedirectURI):
		return "invalid_request", "client_id must be a registered client and redirect_uri exactly one of its registered redirect URIs", false
	case p.ResponseType != "code":
		return "unsupported_response_type", "only response_type=code", true
	case !m.clientGrantAllowed(p.ClientID, "authorization_code"):
		return "unauthorized_client", "client did not register the authorization_code grant", true
	case p.Method != "S256" || len(p.Challenge) < 43 || len(p.Challenge) > 128:
		return "invalid_request", "PKCE with code_challenge_method=S256 is required", true
	case p.Resource != m.resourceURI():
		return "invalid_target", "resource must be this server's canonical URI " + m.resourceURI(), true
	}
	return "", "", true
}

// redirect sends the authorization response to the client, with iss
// (RFC 9207) on success and on error.
func (m *Mock) redirect(w http.ResponseWriter, r *http.Request, p authParams, q url.Values) {
	u, _ := url.Parse(p.RedirectURI)
	values := u.Query()
	for k, vs := range q {
		values[k] = vs
	}
	if p.State != "" {
		values.Set("state", p.State)
	}
	values.Set("iss", m.cfg.PublicURL)
	u.RawQuery = values.Encode()
	http.Redirect(w, r, u.String(), http.StatusFound)
}

// serveAuthorize is the authorization endpoint. GET validates the request and
// shows a consent page; its form POSTs back with decision=approve or deny.
// The subject is login_hint (default mcpmock-user).
func (m *Mock) serveAuthorize(w http.ResponseWriter, r *http.Request) {
	if err := r.ParseForm(); err != nil {
		http.Error(w, "invalid_request: unreadable form", http.StatusBadRequest)
		return
	}
	p := readAuthParams(r.Form)
	if code, desc, redirectable := m.validateAuth(p); code != "" {
		if !redirectable {
			http.Error(w, code+": "+desc, http.StatusBadRequest)
			return
		}
		m.redirect(w, r, p, url.Values{"error": {code}, "error_description": {desc}})
		return
	}
	if p.Subject == "" {
		p.Subject = defaultSubject
	}
	if r.Method == http.MethodGet {
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		w.Header().Set("X-Frame-Options", "DENY")
		view := consentView{authParams: p, Action: m.authorizePath(), ReturnsTo: breakAfterSlashes(p.RedirectURI)}
		var registeredScope string
		view.clientShown, registeredScope = m.clientDisplay(p.ClientID)
		scope := p.Scope
		if strings.TrimSpace(scope) == "" {
			scope = registeredScope
		}
		view.Permissions = permissions(scope)
		_ = consentPage.Execute(w, view)
		return
	}
	if r.PostForm.Get("decision") != "approve" {
		m.redirect(w, r, p, url.Values{"error": {"access_denied"}})
		return
	}
	code := "mcpmock-code-" + randomID()
	m.oauth.mu.Lock()
	m.oauth.codes[code] = &authCode{clientID: p.ClientID, redirectURI: p.RedirectURI, challenge: p.Challenge,
		resource: p.Resource, scope: p.Scope, sub: p.Subject, exp: m.oauth.now().Add(authCodeTTL)}
	m.oauth.mu.Unlock()
	m.redirect(w, r, p, url.Values{"code": {code}})
}

// authorizePath is where the consent form posts back: the path of the public
// URL (empty for a bare origin) followed by /authorize, so a mock served under
// a path of its host posts under that path, not to the host root.
func (m *Mock) authorizePath() string {
	if u, err := url.Parse(m.cfg.PublicURL); err == nil {
		return strings.TrimRight(u.EscapedPath(), "/") + "/authorize"
	}
	return "/authorize"
}

// consentView is what the consent page shows: the request, and the client
// named the way a real vendor names it (its registered client_name, else its
// id, alone in the heading; one line under it with the host of its
// client_uri and "via" the publisher its software statement names; its
// logo_uri; links to its policy_uri and tos_uri), with the access asked for
// in readable words.
type consentView struct {
	authParams
	clientShown
	// Permissions are the requested scopes (the registered scope when the
	// request names none), each with its readable description.
	Permissions []permission
	// ReturnsTo is the redirect URI in pieces that each end at a slash of
	// its path, so the page wraps it only there.
	ReturnsTo []string
	// Action is where the form posts back (see authorizePath).
	Action string
}

// permission is one requested scope as the consent page lists it: what it
// lets the client do, and the raw scope. Known is false for a scope the mock
// has no words for, which the page shows as itself.
type permission struct {
	Description, Scope string
	Known              bool
}

// scopeDescriptions are the words the consent page uses for the scopes it
// knows: the mock's own (mcp) and the common OpenID Connect ones.
var scopeDescriptions = map[string]string{
	"mcp":            "Use this server's tools as you",
	"openid":         "Confirm who you are",
	"email":          "See your email address",
	"profile":        "See your name and profile",
	"offline_access": "Keep access when you are not using it",
}

// permissions lists the distinct space-separated scopes of scope, in order,
// at most 32.
func permissions(scope string) []permission {
	var out []permission
	seen := map[string]bool{}
	for _, s := range strings.Fields(scope) {
		if seen[s] || len(out) == 32 {
			continue
		}
		seen[s] = true
		desc, known := scopeDescriptions[s]
		if !known {
			desc = s
		}
		out = append(out, permission{Description: desc, Scope: s, Known: known})
	}
	return out
}

// breakAfterSlashes splits a URL after each slash that follows its
// scheme://host, so "http://h:1/a/b/" is "http://h:1/", "a/", "b/". The
// pieces join back to raw exactly.
func breakAfterSlashes(raw string) []string {
	start := 0
	if i := strings.Index(raw, "://"); i >= 0 {
		start = i + len("://")
	}
	var out []string
	for {
		j := strings.IndexByte(raw[start:], '/')
		if j < 0 {
			break
		}
		cut := start + j + 1
		out = append(out, raw[:cut])
		raw, start = raw[cut:], 0
	}
	if raw != "" {
		out = append(out, raw)
	}
	return out
}

var consentPage = template.Must(template.New("consent").Parse(`<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>mcpmock consent</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<style>
body{margin:0;font:16px/1.5 system-ui,sans-serif;background:Canvas;color:CanvasText}
main{box-sizing:border-box;max-width:28rem;margin:0 auto;padding:2rem 1.25rem}
header{display:flex;align-items:center;gap:.875rem;margin:0 0 .25rem}
header img{flex:none;width:48px;height:48px;border-radius:12px;object-fit:cover}
h1{font-size:1.5rem;line-height:1.25;margin:0;min-width:0;overflow-wrap:anywhere}
.from{margin:0 0 1.25rem;opacity:.75;overflow-wrap:anywhere}
dl{margin:0 0 1.5rem;display:grid;grid-template-columns:max-content minmax(0,1fr);gap:.375rem 1rem}
dt{opacity:.75}dd{margin:0;min-width:0;overflow-wrap:anywhere}
dd ul{margin:0;padding:0;list-style:none}
dd li+li{margin-top:.25rem}
.scope{font-size:.75rem;opacity:.75}
.path{overflow-wrap:break-word;word-break:normal}
.note{font-size:.875rem;opacity:.75}
form{display:flex;gap:.75rem;margin-top:1.5rem}
button{flex:1;font:inherit;padding:.625rem 1rem;border-radius:.5rem;border:1px solid GrayText;background:Canvas;color:CanvasText;cursor:pointer}
button[value=approve]{background:#2457c5;border-color:#2457c5;color:#fff}
.legal{font-size:.875rem}
@media (max-width:30rem){h1{font-size:1.25rem}dl{grid-template-columns:minmax(0,1fr);gap:0}dd+dt{margin-top:.5rem}}
</style></head>
<body><main>
<header>{{if .Logo}}<img src="{{.Logo}}" alt="" width="48" height="48" referrerpolicy="no-referrer">{{end}}<h1>Authorize {{.Name}}</h1></header>
{{if or .From .Via}}<p class="from">{{.From}}{{if and .From .Via}} · {{end}}{{if .Via}}via {{.Via}}{{end}}</p>{{end}}
<p><b>{{.Name}}</b> asks for access to this MCP server on your behalf.</p>
<dl>
<dt>Server</dt><dd><code>{{.Resource}}</code></dd>
<dt>Signed in as</dt><dd><b>{{.Subject}}</b></dd>
{{if .Permissions}}<dt>Permissions</dt><dd><ul>{{range .Permissions}}<li>{{if .Known}}{{.Description}} <code class="scope">{{.Scope}}</code>{{else}}<code>{{.Scope}}</code>{{end}}</li>{{end}}</ul></dd>
{{end}}<dt>Returns to</dt><dd><code class="path">{{range $i, $piece := .ReturnsTo}}{{if $i}}<wbr>{{end}}{{$piece}}{{end}}</code></dd>
</dl>
{{if or .Policy .Terms}}<p class="legal">{{if .Policy}}<a href="{{.Policy}}" rel="noopener noreferrer">Privacy policy</a>{{end}}{{if and .Policy .Terms}} · {{end}}{{if .Terms}}<a href="{{.Terms}}" rel="noopener noreferrer">Terms of service</a>{{end}}</p>
{{end}}<p class="note">Test authorization server (agentcc-mcpmock), client id <code>{{.ClientID}}</code>.</p>
<form method="post" action="{{.Action}}">
<input type="hidden" name="response_type" value="{{.ResponseType}}">
<input type="hidden" name="client_id" value="{{.ClientID}}">
<input type="hidden" name="redirect_uri" value="{{.RedirectURI}}">
<input type="hidden" name="state" value="{{.State}}">
<input type="hidden" name="scope" value="{{.Scope}}">
<input type="hidden" name="code_challenge" value="{{.Challenge}}">
<input type="hidden" name="code_challenge_method" value="{{.Method}}">
<input type="hidden" name="resource" value="{{.Resource}}">
<input type="hidden" name="login_hint" value="{{.Subject}}">
<button type="submit" name="decision" value="approve">Approve</button>
<button type="submit" name="decision" value="deny">Deny</button>
</form>
</main></body></html>
`))

// controlMintToken mints an access token without the browser flow, for tests:
// {"aud", "sub", "scope", "ttl_s"} (aud defaults to this server, so a test
// can mint one for another audience on purpose).
func (m *Mock) controlMintToken(w http.ResponseWriter, r *http.Request) {
	if m.oauth == nil {
		controlError(w, http.StatusNotFound, "the mock is not in OAuth mode (--auth oauth)")
		return
	}
	var req struct {
		Aud   string `json:"aud"`
		Sub   string `json:"sub"`
		Scope string `json:"scope"`
		TTLS  int    `json:"ttl_s"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil && !errors.Is(err, io.EOF) {
		controlError(w, http.StatusBadRequest, "token: "+err.Error())
		return
	}
	if req.Aud == "" {
		req.Aud = m.resourceURI()
	}
	if req.Sub == "" {
		req.Sub = defaultSubject
	}
	ttl := accessTokenTTL
	if req.TTLS != 0 {
		ttl = time.Duration(req.TTLS) * time.Second // a negative ttl mints an expired token
	}
	tok := m.oauth.mintAccess(req.Aud, "mcpmock-control", req.Scope, req.Sub, ttl)
	_ = writeJSON(w, http.StatusOK, map[string]any{"access_token": tok, "token_type": "Bearer",
		"expires_in": int(ttl.Seconds()), "aud": req.Aud, "sub": req.Sub})
}
