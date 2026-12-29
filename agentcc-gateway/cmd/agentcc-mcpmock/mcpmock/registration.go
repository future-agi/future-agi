package mcpmock

import (
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/url"
	"slices"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"
)

type registration struct {
	ClientID      string   `json:"client_id"`
	Secret        string   `json:"client_secret,omitempty"`
	RedirectURIs  []string `json:"redirect_uris"`
	AuthMethod    string   `json:"token_endpoint_auth_method"`
	GrantTypes    []string `json:"grant_types"`
	ResponseTypes []string `json:"response_types"`
	// ClientName, ClientURI, LogoURI and Scope are what the consent page
	// shows, as a real vendor's does: who is asking, from which site, under
	// which mark, and (when the request names none) for which access.
	ClientName string `json:"client_name,omitempty"`
	ClientURI  string `json:"client_uri,omitempty"`
	LogoURI    string `json:"logo_uri,omitempty"`
	Scope      string `json:"scope,omitempty"`
	// PolicyURI and TosURI are the client's privacy policy and terms (RFC
	// 7591 section 2), which the consent page links to.
	PolicyURI string `json:"policy_uri,omitempty"`
	TosURI    string `json:"tos_uri,omitempty"`
	// SoftwareID and SoftwareStatement are RFC 7591's software identifier
	// and software statement (section 2.3), kept as registered. The
	// statement's publisher (its payload's iss) is what the consent page
	// shows as "via <publisher>"; publisher is never serialised.
	SoftwareID        string `json:"software_id,omitempty"`
	SoftwareStatement string `json:"software_statement,omitempty"`
	publisher         string
}

// maxStatement bounds a software statement the mock keeps; maxPublisher the
// publisher name it shows from one.
const (
	maxStatement = 8 << 10
	maxPublisher = 64
)

// statementPublisher reads a software statement without fetching anything:
// ok is true for a compact JWS (three base64url segments) whose header is a
// JSON object naming an alg and whose payload is a JSON object, and publisher
// is then that payload's iss on one line ("" when it names none, or one
// longer than 64 characters or with a character that does not print). The
// mock holds no key, so it cannot check the signature: like a vendor that
// shows what a statement claims, it takes the iss as written.
func statementPublisher(raw string) (publisher string, ok bool) {
	if raw == "" || len(raw) > maxStatement {
		return "", false
	}
	parts := strings.Split(raw, ".")
	if len(parts) != 3 {
		return "", false
	}
	var header struct {
		Alg string `json:"alg"`
	}
	var claims map[string]any
	if !decodeSegment(parts[0], &header) || header.Alg == "" || !decodeSegment(parts[1], &claims) || claims == nil {
		return "", false
	}
	iss, _ := claims["iss"].(string)
	iss = strings.Join(strings.Fields(iss), " ")
	if utf8.RuneCountInString(iss) > maxPublisher || strings.IndexFunc(iss, func(r rune) bool { return !unicode.IsPrint(r) }) >= 0 {
		iss = ""
	}
	return iss, true
}

// decodeSegment decodes one unpadded base64url JWS segment as JSON into v.
func decodeSegment(segment string, v any) bool {
	raw, err := base64.RawURLEncoding.DecodeString(segment)
	return err == nil && json.Unmarshal(raw, v) == nil
}

// clientURIAllowed is the client_uri (or logo_uri) the mock keeps: an
// absolute http(s) URL with a host, at most 2 KiB. Anything else is ignored,
// not refused.
func clientURIAllowed(raw string) bool {
	if len(raw) > 2048 {
		return false
	}
	u, err := url.Parse(raw)
	return err == nil && u.IsAbs() && u.Host != "" && (u.Scheme == "http" || u.Scheme == "https")
}

// presentation is the registration's display metadata, with a client_uri,
// logo_uri, policy_uri or tos_uri that is not an absolute http(s) URL
// dropped, the name kept short, the scope reduced to its space-separated
// values (at most 1 KiB), a malformed or oversized software statement (or a
// software_id over 256 bytes) dropped, and a kept statement's publisher read.
func (c registration) presentation() registration {
	for _, uri := range []*string{&c.ClientURI, &c.LogoURI, &c.PolicyURI, &c.TosURI} {
		if !clientURIAllowed(*uri) {
			*uri = ""
		}
	}
	if len(c.SoftwareID) > 256 {
		c.SoftwareID = ""
	}
	var kept bool
	if c.publisher, kept = statementPublisher(c.SoftwareStatement); !kept {
		c.SoftwareStatement = ""
	}
	if c.Scope = strings.Join(strings.Fields(c.Scope), " "); len(c.Scope) > 1024 {
		c.Scope = ""
	}
	if name := []rune(strings.TrimSpace(c.ClientName)); len(name) > 100 {
		c.ClientName = string(name[:100])
	} else {
		c.ClientName = string(name)
	}
	return c
}

// clientShown is how the consent page names a client: its registered
// client_name (else the id), the host of its client_uri, the publisher its
// software statement names, its logo_uri, policy_uri and tos_uri, each ""
// when it registered none.
type clientShown struct {
	Name, From, Via, Logo, Policy, Terms string
}

// clientDisplay is how the consent page shows clientID, and the scope it
// registered ("" for none).
func (m *Mock) clientDisplay(clientID string) (shown clientShown, scope string) {
	m.oauth.mu.Lock()
	c := m.oauth.clients[clientID]
	m.oauth.mu.Unlock()
	shown = clientShown{Name: c.ClientName, Via: c.publisher, Logo: c.LogoURI, Policy: c.PolicyURI, Terms: c.TosURI}
	if shown.Name == "" {
		shown.Name = clientID
	}
	if u, err := url.Parse(c.ClientURI); err == nil && c.ClientURI != "" {
		shown.From = u.Host
	}
	return shown, c.Scope
}

type revocation struct {
	Digest   string `json:"token_sha256"`
	Hint     string `json:"token_type_hint"`
	ClientID string `json:"client_id"`
	Subject  string `json:"subject,omitempty"`
}

// DCR is fixture-only. Registrations never fetch software statements or URLs.
func (m *Mock) serveRegister(w http.ResponseWriter, r *http.Request) {
	if m.registrationAuthority != "" && !strings.EqualFold(r.Host, m.registrationAuthority) {
		http.NotFound(w, r)
		return
	}
	var c registration
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 64<<10)).Decode(&c); err != nil {
		tokenError(w, "invalid_client_metadata", "expected client metadata")
		return
	}
	if len(c.RedirectURIs) == 0 || len(c.RedirectURIs) > 16 {
		tokenError(w, "invalid_redirect_uri", "redirect_uris is required")
		return
	}
	for _, uri := range c.RedirectURIs {
		if !m.redirectFor(uri) {
			tokenError(w, "invalid_redirect_uri", "invalid redirect URI")
			return
		}
	}
	if c.AuthMethod == "" {
		c.AuthMethod = "client_secret_basic"
	}
	if !slices.Contains([]string{"none", "client_secret_post", "client_secret_basic"}, c.AuthMethod) {
		tokenError(w, "invalid_client_metadata", "unsupported token authentication")
		return
	}
	if len(c.GrantTypes) == 0 {
		c.GrantTypes = []string{"authorization_code"}
	}
	if len(c.ResponseTypes) == 0 {
		c.ResponseTypes = []string{"code"}
	}
	for _, grant := range c.GrantTypes {
		if grant != "authorization_code" && grant != "refresh_token" {
			tokenError(w, "invalid_client_metadata", "unsupported grant")
			return
		}
	}
	if len(c.ResponseTypes) != 1 || c.ResponseTypes[0] != "code" {
		tokenError(w, "invalid_client_metadata", "unsupported response type")
		return
	}
	c = c.presentation()
	c.ClientID = "mcpmock-client-" + randomID()
	c.Secret = ""
	if c.AuthMethod != "none" {
		c.Secret = "mcpmock-secret-" + randomID()
	}
	m.oauth.mu.Lock()
	m.oauth.clients[c.ClientID] = c
	m.oauth.mu.Unlock()
	w.Header().Set("Cache-Control", "no-store")
	_ = writeJSON(w, http.StatusCreated, c)
}

// registeredRedirect reports whether uri is exactly one of the redirect URIs
// clientID registered. A client_id the mock never registered has none.
func (m *Mock) registeredRedirect(clientID, uri string) bool {
	m.oauth.mu.Lock()
	defer m.oauth.mu.Unlock()
	c, registered := m.oauth.clients[clientID]
	return registered && slices.Contains(c.RedirectURIs, uri)
}

func (m *Mock) clientGrantAllowed(clientID, grant string) bool {
	m.oauth.mu.Lock()
	defer m.oauth.mu.Unlock()
	c, registered := m.oauth.clients[clientID]
	return registered && slices.Contains(c.GrantTypes, grant)
}

// clientAuthenticated authenticates the client of a token or revocation
// request (RFC 6749 section 2.3). Only a registered client authenticates, and
// only with its registered token_endpoint_auth_method: none (client_id in the
// form, no secret), client_secret_post (id and secret in the form) or
// client_secret_basic (HTTP Basic, form-urlencoded per section 2.3.1). One
// method per request: Basic with a form secret, or with a different form
// client_id, is refused. viaHeader reports an Authorization header attempt,
// which a refusal must answer with a 401 Basic challenge.
func (m *Mock) clientAuthenticated(r *http.Request) (id string, ok, viaHeader bool) {
	id, secret := r.PostForm.Get("client_id"), r.PostForm.Get("client_secret")
	viaHeader = r.Header.Get("Authorization") != ""
	if viaHeader {
		rawID, rawSecret, isBasic := r.BasicAuth()
		basicID, idErr := url.QueryUnescape(rawID)
		basicSecret, secretErr := url.QueryUnescape(rawSecret)
		if !isBasic || idErr != nil || secretErr != nil || secret != "" || (id != "" && id != basicID) {
			return basicID, false, true
		}
		id, secret = basicID, basicSecret
	}
	m.oauth.mu.Lock()
	c, registered := m.oauth.clients[id]
	m.oauth.mu.Unlock()
	switch {
	case !registered:
		return id, false, viaHeader
	case c.AuthMethod == "none":
		return id, !viaHeader && secret == "", viaHeader
	case (c.AuthMethod == "client_secret_basic") != viaHeader:
		return id, false, viaHeader
	}
	return id, subtle.ConstantTimeCompare([]byte(secret), []byte(c.Secret)) == 1, viaHeader
}

// clientError is RFC 6749 section 5.2's invalid_client: 401, with a Basic
// challenge when the client tried the Authorization header.
func clientError(w http.ResponseWriter, viaHeader bool) {
	if viaHeader {
		w.Header().Set("WWW-Authenticate", `Basic realm="mcpmock"`)
	}
	_ = writeJSON(w, http.StatusUnauthorized, map[string]any{"error": "invalid_client", "error_description": "client authentication failed"})
}

// RFC 7009 deliberately returns 200 for unknown or foreign tokens. Receipt
// hashes let walks compare tokens without putting raw credentials in reports.
func (m *Mock) serveRevoke(w http.ResponseWriter, r *http.Request) {
	if err := r.ParseForm(); err != nil {
		tokenError(w, "invalid_request", "expected form")
		return
	}
	id, ok, viaHeader := m.clientAuthenticated(r)
	if !ok {
		clientError(w, viaHeader)
		return
	}
	tok := r.PostForm.Get("token")
	if tok == "" {
		tokenError(w, "invalid_request", "token is required")
		return
	}
	digest := sha256.Sum256([]byte(tok))
	receipt := revocation{Digest: "sha256:" + hex.EncodeToString(digest[:]), Hint: r.PostForm.Get("token_type_hint"), ClientID: id}
	o := m.oauth
	o.mu.Lock()
	if rt, found := o.refresh[tok]; found && rt.clientID == id {
		o.revoked[rt.family] = true
		receipt.Subject = rt.sub
	}
	if at, found := o.access[tok]; found && at.clientID == id {
		delete(o.access, tok)
		receipt.Subject = at.sub
		if at.family != "" {
			o.revoked[at.family] = true
		}
	}
	o.revocations = append(o.revocations, receipt)
	o.mu.Unlock()
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(http.StatusOK)
}

func (m *Mock) oauthReceipts(w http.ResponseWriter, _ *http.Request) {
	o := m.oauth
	o.mu.Lock()
	defer o.mu.Unlock()
	clients := make([]registration, 0, len(o.clients))
	for _, c := range o.clients {
		c.Secret = ""
		clients = append(clients, c)
	}
	slices.SortFunc(clients, func(a, b registration) int {
		if a.ClientID < b.ClientID {
			return -1
		}
		if a.ClientID > b.ClientID {
			return 1
		}
		return 0
	})
	receipts := append([]revocation{}, o.revocations...)
	_ = writeJSON(w, http.StatusOK, map[string]any{"registrations": clients, "revocations": receipts})
}

func (m *Mock) oauthLifetime(w http.ResponseWriter, r *http.Request) {
	var body struct {
		Seconds int `json:"access_ttl_seconds"`
	}
	if json.NewDecoder(r.Body).Decode(&body) != nil || body.Seconds < 1 || body.Seconds > 900 {
		tokenError(w, "invalid_request", "access_ttl_seconds must be 1..900")
		return
	}
	m.oauth.mu.Lock()
	m.oauth.ttl = time.Duration(body.Seconds) * time.Second
	m.oauth.mu.Unlock()
	_ = writeJSON(w, http.StatusOK, body)
}
