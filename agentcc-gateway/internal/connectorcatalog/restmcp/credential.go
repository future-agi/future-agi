package restmcp

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

// credentialSpec is where a provider's credential arrives on an MCP request
// and where it goes on the vendor request: the same place for both.
type credentialSpec struct {
	app                   string
	noAuth                bool       // auth.kind == none: public zero-auth REST endpoint
	bearer                bool       // oauth2 / managed_vendor: Authorization: Bearer <token>
	oauth2                bool       // auth.kind == oauth2: the bearer is a person's own token
	managedBearerFallback bool       // sibling or standalone managed_vendor: Bearer maps to single secret part
	scopes                []string   // oauth2 scopes, named in the challenge
	parts                 []credPart // api_key: each part the caller must send
	consts                []credPart // api_key: non-secret constants from the manifest
	basic                 *basicSpec // api_key: the runtime assembles the vendor's Basic header
	host                  *hostSpec  // api_key: the connection names the vendor host
}

// basicSpec is a rest provider's Basic form that the runtime assembles: a
// literal user with one secret part as the password (user is set, pass names
// that part), or two secret parts (userPart and passPart) as user:password.
// The raw parts are read from the request under their own header names and
// never reach the vendor; the vendor gets Authorization: Basic <base64>.
type basicSpec struct {
	user               string // the literal user; empty when two parts are combined
	userPart, passPart string // header names of the raw parts; userPart is empty for a literal user
}

// hostSpec is the one host selector a rest provider declares: the header that
// carries the connection's vendor host (https://<host>[:port]), the vendor
// domains it must be on, and the ports it may name.
type hostSpec struct {
	name       string
	domains    []string
	ports      []int
	selfHosted bool
}

// reservedHeaders carry the MCP transport or the HTTP framing, on the
// request in or out, so no credential part may be one of them.
var reservedHeaders = map[string]bool{
	"Host": true, "Content-Length": true, "Content-Type": true, "Content-Encoding": true,
	"Transfer-Encoding": true, "Connection": true, "Accept": true, "Accept-Encoding": true,
	"User-Agent": true, "Mcp-Session-Id": true, "Mcp-Protocol-Version": true,
	"Mcp-Method": true, "Mcp-Name": true, "Origin": true,
}

// credPart is one credential part: a header or a query parameter.
type credPart struct {
	in, name, value, prefix string
	secret                  bool
	basic                   bool // an Authorization part the gateway composed as Basic
}

// credential is one request's credential, ready to place on the vendor
// request. It never prints its values.
type credential struct {
	header          http.Header
	query           url.Values
	secrets         []string // every value, for scrubbing vendor text
	managedFallback bool     // true when request authenticated via managedBearerFallback
	// host is the connection's vendor host when the provider declares a host
	// selector; its origin is where every call of the connection goes. It is
	// display and routing data only: nothing about a credential is decided
	// from it.
	host *selectedHost
}

func (c *credential) String() string   { return "credential{redacted}" }
func (c *credential) GoString() string { return c.String() }

// challenge is a 401: the WWW-Authenticate value and a message for the body.
type challenge struct {
	header, message string
	// status is the HTTP status; 0 means 401. A refused connection setting is
	// a 400: no credential would help, and there is nothing to challenge.
	status int
}

// compileCredential reads the provider's auth block. The runtime serves
// oauth2 (the bearer is the user's vendor token), managed_vendor (the bearer
// is the platform-managed vendor key fetched by the gateway), and api_key with
// header or query parts; every other kind, and a part in a URL variable (a
// rest provider's URL has none), is refused.
func compileCredential(app string, domains []string, auth manifest.Auth) (*credentialSpec, error) {
	spec := &credentialSpec{app: app}
	switch auth.Kind {
	case manifest.AuthNone:
		spec.noAuth = true
		return spec, nil
	case manifest.AuthOAuth2:
		spec.bearer, spec.oauth2 = true, true
		if auth.OAuth2 != nil {
			spec.scopes = auth.OAuth2.Scopes
		}
		return spec, nil
	case manifest.AuthManagedVendor:
		if len(auth.CredentialParts) == 0 {
			spec.bearer = true
			return spec, nil
		}
		spec.managedBearerFallback = true
		fallthrough
	case manifest.AuthAPIKey:
		if len(auth.CredentialParts) == 0 {
			return nil, fmt.Errorf("auth kind api_key declares no credentialParts")
		}
		var literalUsers, users, passwords, schemes int
		var basic basicSpec
		hasPart := false
		for _, p := range auth.CredentialParts {
			part := credPart{in: p.In, name: p.Name, value: p.Value, prefix: p.Prefix, secret: p.Secret}
			switch {
			case p.Kind == "host_selector":
				if spec.host != nil {
					return nil, fmt.Errorf("credential part %s is a second host selector: a rest provider declares one host selector", p.Name)
				}
				if p.In != "header" || !validHeaderName(p.Name) || reservedHeaders[http.CanonicalHeaderKey(p.Name)] {
					return nil, fmt.Errorf("credential part %s: a host selector is a header part with a header name the transport does not set itself", p.Name)
				}
				if p.Secret || p.Value != "" || p.Prefix != "" || p.Scheme != "" || p.BasicUser != "" || p.BasicRole != "" {
					return nil, fmt.Errorf("credential part %s: a host selector is a customer-set part that is not a secret and has no value, prefix or Basic field", p.Name)
				}
				if len(p.Hosts) == 0 {
					return nil, fmt.Errorf("credential part %s: a host selector names the vendor domains its host must be on", p.Name)
				}
				for _, h := range p.Hosts {
					if !slices.ContainsFunc(domains, func(d string) bool { d = strings.ToLower(d); return h == d || strings.HasSuffix(h, "."+d) }) {
						return nil, fmt.Errorf("credential part %s: host %s is not under the app's vendor.domains %v", p.Name, h, domains)
					}
				}
				spec.host = &hostSpec{
					name:       p.Name,
					domains:    p.Hosts,
					ports:      p.Ports,
					selfHosted: p.HostMatch == "self_hosted",
				}
				continue
			case p.In != "header" && p.In != "query":
				return nil, fmt.Errorf("credential part %s is in %s: the runtime places parts in a header or a query parameter only", p.Name, p.In)
			case p.In == "header" && !validHeaderName(p.Name):
				return nil, fmt.Errorf("credential part %s is not a valid header name", p.Name)
			case p.In == "header" && reservedHeaders[http.CanonicalHeaderKey(p.Name)]:
				return nil, fmt.Errorf("credential part %s is a header the transport sets itself", p.Name)
			}
			switch {
			case p.BasicUser != "" || p.BasicRole != "":
				switch {
				case p.In != "header" || !p.Secret || strings.EqualFold(p.Name, "Authorization") || p.Prefix != "" || p.Value != "" || p.Scheme != "" || p.BasicPassword != "":
					return nil, fmt.Errorf("credential part %s: a Basic part is a secret header part other than Authorization, with no prefix, value, scheme or password", p.Name)
				case p.BasicUser != "" && p.BasicRole != "":
					return nil, fmt.Errorf("credential part %s declares both a basicUser and a basicRole: a provider uses one Basic form", p.Name)
				case p.BasicUser != "":
					if !validBasicLiteral(p.BasicUser) {
						return nil, fmt.Errorf("credential part %s: the basicUser is not 1 to 16 printable characters without a space or a colon", p.Name)
					}
					literalUsers++
					basic.user, basic.passPart = p.BasicUser, p.Name
				case p.BasicRole == "user":
					users++
					basic.userPart = p.Name
				case p.BasicRole == "password":
					passwords++
					basic.passPart = p.Name
				default:
					return nil, fmt.Errorf("credential part %s: basicRole is user or password", p.Name)
				}
				hasPart = true
				continue
			case p.Scheme != "":
				// The gateway composes Authorization: Basic base64(<key>:<password>)
				// from the pushed key and the declared literal, and the runtime
				// sends that header as given, after checking its shape.
				if p.Scheme != "basic" || p.In != "header" || !strings.EqualFold(p.Name, "Authorization") || !p.Secret || p.BasicPassword == "" {
					return nil, fmt.Errorf("credential part %s declares scheme %s: the runtime sends a basic Authorization part the gateway composed, as given", p.Name, p.Scheme)
				}
				schemes++
				part.basic = true
				spec.parts = append(spec.parts, part)
				hasPart = true
				continue
			case !p.Secret && p.Value != "":
				spec.consts = append(spec.consts, part)
			default:
				spec.parts = append(spec.parts, part)
				hasPart = true
			}
		}
		switch {
		case users+passwords > 0 && (literalUsers > 0 || schemes > 0):
			return nil, fmt.Errorf("credential parts declare more than one Basic form: a provider uses one Basic form")
		case users+passwords > 0 && (users != 1 || passwords != 1):
			return nil, fmt.Errorf("Basic from two parts needs exactly one user and one password part, not %d and %d", users, passwords)
		case literalUsers > 1 || (literalUsers > 0 && schemes > 0) || schemes > 1:
			return nil, fmt.Errorf("credential parts declare more than one Basic form: a provider uses one Basic form")
		case literalUsers > 0 || users > 0:
			spec.basic = &basic
		}
		if !hasPart {
			return nil, fmt.Errorf("auth kind api_key declares no part the caller sends")
		}
		return spec, nil
	}
	return nil, fmt.Errorf("auth kind %s: the runtime serves oauth2 and api_key providers only", auth.Kind)
}

// validBasicLiteral is a Basic user the manifest may declare: 1 to 16 printable
// ASCII characters, no space and no colon.
func validBasicLiteral(s string) bool {
	if s == "" || len(s) > 16 {
		return false
	}
	for i := 0; i < len(s); i++ {
		if s[i] <= ' ' || s[i] > '~' || s[i] == ':' {
			return false
		}
	}
	return true
}

// queryClash names a query input of t that goes out under the name of a
// credential part (or constant) the provider places in the query, compared
// without case: the vendor would get a model-chosen value next to the
// user's key under the key's name, and one that reads the first would run
// the call as whatever account the model named.
func (s *credentialSpec) queryClash(t *Tool) string {
	taken := map[string]bool{}
	for _, p := range append(append([]credPart(nil), s.parts...), s.consts...) {
		if p.in == "query" {
			taken[strings.ToLower(p.name)] = true
		}
	}
	if len(taken) == 0 {
		return ""
	}
	for _, name := range t.schema.names() {
		in := t.schema.inputs[name]
		if name == bodyInput || contains(t.pathParams, name) || !taken[strings.ToLower(in.wireName)] {
			continue
		}
		return fmt.Sprintf("input %s is sent as query parameter %s, the name of a credential part", name, in.wireName)
	}
	return ""
}

// extract reads the request's credential, or says why it cannot.
func (s *credentialSpec) extract(r *http.Request) (*credential, *challenge) {
	c := &credential{header: http.Header{}, query: url.Values{}}
	if s.noAuth {
		return c, nil
	}
	if s.bearer {
		token, ok := bearerToken(r.Header.Get("Authorization"))
		if !ok {
			return nil, s.bearerChallenge(r.Header.Get("Authorization") != "")
		}
		c.header.Set("Authorization", "Bearer "+token)
		if s.app == "quickbooks" {
			if realm := r.Header.Get("X-Agentcc-QuickBooks-RealmId"); realm != "" {
				c.header.Set("X-Agentcc-QuickBooks-RealmId", realm)
			}
		}
		c.addSecret(token)
		return c, nil
	}
	query := r.URL.Query()
	if s.host != nil {
		v := r.Header.Get(s.host.name)
		if strings.TrimSpace(v) == "" {
			return nil, &challenge{
				header:  fmt.Sprintf(`APIKey realm=%s, in="header", name=%s`, strconv.Quote(s.app), strconv.Quote(s.host.name)),
				message: fmt.Sprintf("missing connection setting: send the %s vendor host in the %s header", s.app, s.host.name),
			}
		}
		h, reason := selectHostWithMode(v, s.host.domains, s.host.ports, s.host.selfHosted)
		if reason != "" {
			// The setting is the connection's own text: the rule is named,
			// the value is not.
			return nil, &challenge{status: http.StatusBadRequest,
				message: fmt.Sprintf("the %s connection setting %s is refused: it %s", s.app, s.host.name, reason)}
		}
		c.host = &h
	}
	for _, p := range s.parts {
		v := r.Header.Get(p.name)
		if p.in == "query" {
			v = query.Get(p.name)
		}
		if strings.TrimSpace(v) == "" && s.managedBearerFallback && len(s.parts) == 1 && p.secret && s.basic == nil {
			if token, ok := bearerToken(r.Header.Get("Authorization")); ok {
				v = p.prefix + token
				c.addSecret(token)
				c.managedFallback = true
			}
		}
		if strings.TrimSpace(v) == "" {
			return nil, &challenge{
				header:  fmt.Sprintf(`APIKey realm=%s, in=%s, name=%s`, strconv.Quote(s.app), strconv.Quote(p.in), strconv.Quote(p.name)),
				message: fmt.Sprintf("missing credential: send the %s %s %s", s.app, p.in, p.name),
			}
		}
		if p.basic {
			scheme, token, _ := strings.Cut(v, " ")
			if !strings.EqualFold(scheme, "Basic") || !basicTokenRE.MatchString(token) {
				return nil, &challenge{
					header:  fmt.Sprintf(`APIKey realm=%s, in=%s, name=%s`, strconv.Quote(s.app), strconv.Quote(p.in), strconv.Quote(p.name)),
					message: fmt.Sprintf("the %s %s %s is not a Basic credential", s.app, p.in, p.name),
				}
			}
			if raw, err := base64.StdEncoding.DecodeString(token); err == nil {
				c.addSecret(string(raw))
				if user, pass, ok := strings.Cut(string(raw), ":"); ok {
					c.addSecret(user)
					c.addSecret(pass)
				}
			}
		}
		c.place(p.in, p.name, v)
		c.addSecret(v)
		if _, rest, ok := strings.Cut(v, " "); ok && rest != "" {
			c.addSecret(rest) // a prefixed value: its bare part too
		}
	}
	if b := s.basic; b != nil {
		if ch := b.assemble(s.app, r, c, s.managedBearerFallback); ch != nil {
			return nil, ch
		}
	}
	for _, p := range s.consts {
		c.place(p.in, p.name, p.value)
	}
	return c, nil
}

// basicTokenRE is the credentials of an HTTP Basic header: base64 as RFC 7617
// writes it.
var basicTokenRE = regexp.MustCompile(`^[A-Za-z0-9+/]+=*$`)

// assemble reads the raw Basic parts and puts Authorization: Basic
// base64(user:password) on c. A missing part is a challenge; a user with a
// colon, or a part with a CR, LF or NUL, is refused. Neither the parts nor
// the header appear in the refusal: they reach c's secrets so any vendor text
// that repeats them is scrubbed.
func (b *basicSpec) assemble(app string, r *http.Request, c *credential, managedBearerFallback bool) *challenge {
	read := func(name string, allowBearer bool) (string, *challenge) {
		v := r.Header.Get(name)
		if strings.TrimSpace(v) == "" && allowBearer {
			if token, ok := bearerToken(r.Header.Get("Authorization")); ok {
				v = token
				c.managedFallback = true
			}
		}
		if strings.TrimSpace(v) == "" {
			return "", &challenge{
				header:  fmt.Sprintf(`APIKey realm=%s, in="header", name=%s`, strconv.Quote(app), strconv.Quote(name)),
				message: fmt.Sprintf("missing credential: send the %s header %s", app, name),
			}
		}
		if strings.ContainsAny(v, "\r\n\x00") {
			return "", &challenge{status: http.StatusBadRequest,
				message: fmt.Sprintf("the %s header %s has a line break or a NUL, which a Basic credential cannot carry", app, name)}
		}
		return v, nil
	}
	user := b.user
	if b.userPart != "" {
		var ch *challenge
		if user, ch = read(b.userPart, false); ch != nil {
			return ch
		}
		if strings.Contains(user, ":") {
			return &challenge{status: http.StatusBadRequest,
				message: fmt.Sprintf("the %s header %s is the Basic user and cannot contain a colon", app, b.userPart)}
		}
		c.addSecret(user)
	}
	pass, ch := read(b.passPart, managedBearerFallback && b.userPart == "" && b.user != "")
	if ch != nil {
		return ch
	}
	c.addSecret(pass)
	encoded := base64.StdEncoding.EncodeToString([]byte(user + ":" + pass))
	c.addSecret(encoded)
	header := "Basic " + encoded
	c.addSecret(header)
	c.header.Set("Authorization", header)
	return nil
}

func (c *credential) place(in, name, value string) {
	if in == "query" {
		c.query.Set(name, value)
		return
	}
	c.header.Set(name, value)
}

// bearerChallenge is RFC 6750's: no error code when no credential was sent,
// invalid_request when one was sent but is not a bearer token.
func (s *credentialSpec) bearerChallenge(malformed bool) *challenge {
	h := "Bearer realm=" + strconv.Quote(s.app)
	if len(s.scopes) > 0 {
		h += ", scope=" + strconv.Quote(strings.Join(s.scopes, " "))
	}
	msg := "missing credential: send the user's " + s.app + " access token as Authorization: Bearer <token>"
	if malformed {
		h += `, error="invalid_request"`
		msg = "the Authorization header is not a bearer token"
	}
	return &challenge{header: h, message: msg}
}

// bearerToken parses "Bearer <token>" (the scheme is case-insensitive).
// The token is RFC 6750's b64token: one or more of ALPHA DIGIT -._~+/
// followed by any number of =.
func bearerToken(h string) (string, bool) {
	scheme, token, ok := strings.Cut(h, " ")
	if !ok || !strings.EqualFold(scheme, "Bearer") {
		return "", false
	}
	token = strings.TrimLeft(token, " ")
	body := strings.TrimRight(token, "=")
	if body == "" {
		return "", false
	}
	for _, r := range body {
		switch {
		case r >= 'a' && r <= 'z', r >= 'A' && r <= 'Z', r >= '0' && r <= '9':
		case strings.ContainsRune("-._~+/", r):
		default:
			return "", false
		}
	}
	return token, true
}

// validHeaderName reports whether name is an HTTP token (RFC 9110).
func validHeaderName(name string) bool {
	if name == "" {
		return false
	}
	for _, r := range name {
		switch {
		case r >= 'a' && r <= 'z', r >= 'A' && r <= 'Z', r >= '0' && r <= '9':
		case strings.ContainsRune("!#$%&'*+-.^_`|~", r):
		default:
			return false
		}
	}
	return true
}

// redacted replaces a credential value in any text the caller or a log sees.
const redacted = "[redacted]"

// addSecret keeps v for scrubbing, with the forms a vendor's JSON may spell
// it in: JSON-escaped, with and without Go's escaping of <, > and &, each
// also with / escaped as \/ (PHP's json_encode does that by default). The
// longest forms come first, so a shorter one never splits a longer one.
func (c *credential) addSecret(v string) {
	forms := []string{v}
	for _, escapeHTML := range []bool{false, true} {
		var buf bytes.Buffer
		enc := json.NewEncoder(&buf)
		enc.SetEscapeHTML(escapeHTML)
		_ = enc.Encode(v)
		quoted := strings.TrimSuffix(buf.String(), "\n")
		inner := quoted[1 : len(quoted)-1]
		forms = append(forms, inner, strings.ReplaceAll(inner, "/", `\/`))
	}
	for _, f := range forms {
		if !slices.Contains(c.secrets, f) {
			c.secrets = append(c.secrets, f)
		}
	}
	sort.SliceStable(c.secrets, func(i, j int) bool { return len(c.secrets[i]) > len(c.secrets[j]) })
}

// scrub replaces every credential value in text.
func (c *credential) scrub(text string) string {
	if c == nil {
		return text
	}
	for _, s := range c.secrets {
		if len(s) >= 4 {
			text = strings.ReplaceAll(text, s, redacted)
		}
	}
	return text
}

// scrubBytes is scrub for a vendor's answer, before anything reads it: a
// text cut later (a result over response.maxBytes, a long vendor message)
// can then never keep part of a credential. It copies b only when b holds
// one.
func (c *credential) scrubBytes(b []byte) []byte {
	if c == nil {
		return b
	}
	for _, s := range c.secrets {
		if len(s) >= 4 && bytes.Contains(b, []byte(s)) {
			b = bytes.ReplaceAll(b, []byte(s), []byte(redacted))
		}
	}
	return b
}
