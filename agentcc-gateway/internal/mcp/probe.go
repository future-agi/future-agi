package mcp

import (
	"bufio"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/url"
	"slices"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
	"github.com/futureagi/agentcc-gateway/internal/mcp/egress"
)

// Why a probe's ok is false (mcp-probe-v1's error).
const (
	ProbeErrInvalidURL         = "invalid_url"    // not an http(s) URL with a host, or one carrying credentials
	ProbeErrEgressRefused      = "egress_refused" // the SSRF guard refused an address or a redirect
	ProbeErrHTTPSRequired      = "https_required" // plaintext http to an address not in mcp.egress.private_allow
	ProbeErrUnreachable        = "unreachable"    // DNS, connect or TLS failure
	ProbeErrTimeout            = "timeout"
	ProbeErrAuthRequired       = "auth_required"  // the upstream answered 401 or 403
	ProbeErrNotMCP             = "not_mcp"        // no era's handshake succeeded
	ProbeErrUpstream           = "upstream_error" // an MCP server whose tool listing failed
	ProbeErrUnsupportedVersion = "unsupported_protocol_version"
)

const (
	probeTimeout   = 15 * time.Second
	probeMaxBody   = 64 << 10 // the request body
	probeMaxReply  = 8 << 20  // one upstream reply, and a listing's pages together
	probeMaxPages  = 100
	probeEra2026   = "2026-07-28"
	probeEraHTTPSE = "2024-11-05"
)

// probeClientInfo is the client the probe introduces itself as.
var probeClientInfo = map[string]string{"name": "agentcc-gateway-probe", "version": "1.0.0"}

// ProbeRequest is POST /-/mcp/probe's body (mcp-probe-v1). credential_id is
// refused: only the credential vault resolves it, and its Django view sends the
// credential inline as auth.
type ProbeRequest struct {
	OrgID     string     `json:"org_id"`
	URL       string     `json:"url"`
	Transport string     `json:"transport,omitempty"` // "", http (Streamable HTTP) or sse (2024-11-05)
	Auth      *ProbeAuth `json:"auth,omitempty"`
	// CatalogRef names the connector catalog provider being added
	// (<app>/<provider>@<version>). The probe then also sends the fixed
	// header constants that provider's record declares, read from the
	// gateway's own catalog: a request has no field to set, change or drop
	// one.
	CatalogRef string `json:"catalog_ref,omitempty"`
	// PartValues are the values of the customer-set header parts that
	// provider's record declares (an organization ID), keyed by the part's
	// declared name: the add request's own values, which the probe sends
	// beside the key and checks against the record, so a name the record
	// does not declare as a customer-set part, a missing one or a malformed
	// value is refused. Customer text: never logged or echoed.
	PartValues map[string]string `json:"part_values,omitempty"`

	// constants are those headers, resolved by HandleProbe from CatalogRef.
	constants http.Header
	// verifyTool is the tool the provider declares for checking a key
	// (auth.verify.tool), resolved by HandleProbe from CatalogRef; "" for none.
	verifyTool string
	// parts is the credential template of an auth with parts, compiled by
	// HandleProbe with the provider's record as the pool compiles a pushed
	// credential; nil for an auth of one part.
	parts *credtemplate.Template
	// verifyArgs are the fixed arguments the verify tool is called with
	// (auth.verify.arguments), resolved by HandleProbe; nil for none.
	verifyArgs json.RawMessage
}

// ProbeAuth is a credential used for one probe only, never stored or logged.
// It never prints or marshals its value. In "query" sends an api_key as the
// query parameter Name of every request to the URL's origin, as the pool
// sends a key the catalog puts there; otherwise the key goes in Header: a
// bearer after "Bearer ", an api_key as given, so the listing taken when a
// catalog provider is added sends a key whose record declares another
// prefix in Authorization (PagerDuty's "Token token=") with that prefix, as
// the pool sends it. A value with a control character is refused.
//
// Parts are the credential's other secret parts, as the push carries them
// (MCPCredentialSecret.parts): a credential of two keys, such as Mailjet's
// API key and secret key, which the connectors runtime combines as HTTP
// Basic. They are checked by the rules the pool places a pushed credential
// by (credtemplate), against the provider's record when the probe names one,
// and the probe then places every part on each request to the URL's origin
// as the pool does.
type ProbeAuth struct {
	Type   string          `json:"type"`             // bearer or api_key
	Header string          `json:"header,omitempty"` // default Authorization for bearer; required for an api_key header
	In     string          `json:"in,omitempty"`     // "query", or empty for a header
	Name   string          `json:"name,omitempty"`   // the query parameter, with In "query"
	Value  string          `json:"value"`
	Parts  []ProbeAuthPart `json:"parts,omitempty"`
}

// ProbeAuthPart is one more secret part of a probe's auth
// (MCPCredentialSecretPart). It never prints or marshals its value.
type ProbeAuthPart struct {
	In    string `json:"in"`
	Name  string `json:"name"`
	Value string `json:"value"`
}

func (p ProbeAuthPart) String() string   { return "ProbeAuthPart{" + p.In + " " + p.Name + "}" }
func (p ProbeAuthPart) GoString() string { return p.String() }

// MarshalJSON leaves the value out.
func (p ProbeAuthPart) MarshalJSON() ([]byte, error) {
	return json.Marshal(map[string]string{"in": p.In, "name": p.Name})
}

func (a ProbeAuth) String() string   { return "ProbeAuth{" + a.Type + " " + a.placement() + "}" }
func (a ProbeAuth) GoString() string { return a.String() }

// MarshalJSON leaves the values out.
func (a ProbeAuth) MarshalJSON() ([]byte, error) {
	m := map[string]any{"type": a.Type, "header": a.headerName()}
	if a.query() {
		m = map[string]any{"type": a.Type, "in": a.In, "name": a.Name}
	}
	if len(a.Parts) > 0 {
		m["parts"] = a.Parts
	}
	return json.Marshal(m)
}

// secret is the auth as the pushed credential it stands for.
func (a ProbeAuth) secret() credtemplate.Secret {
	sec := credtemplate.Secret{Type: a.Type, Header: a.Header, In: a.In, Name: a.Name, Value: a.Value}
	for _, p := range a.Parts {
		sec.Parts = append(sec.Parts, credtemplate.SecretPart{In: p.In, Name: p.Name, Value: p.Value})
	}
	return sec
}

// partsTemplate compiles an auth with parts for rawURL exactly as the pool
// compiles a pushed credential (credtemplate.ForCatalogServer: with no
// catalogRef, the pushed parts alone). Errors name the field under auth, or
// url, catalog_ref or part_values, never a value.
func (a ProbeAuth) partsTemplate(rawURL string, cat credtemplate.Catalog, catalogRef string, partValues map[string]string) (*credtemplate.Template, error) {
	tpl, err := credtemplate.ForCatalogServer(rawURL, a.secret(), cat, catalogRef, partValues)
	var ce *credtemplate.Error
	if errors.As(err, &ce) {
		field := "auth." + ce.Field
		if ce.Field == "url" || ce.Field == "catalog_ref" || ce.Field == "part_values" {
			field = ce.Field
		}
		return nil, errors.New(field + ": " + ce.Reason)
	}
	return tpl, err
}

// partHeaders names the headers an auth with parts sends, never a value.
func (a ProbeAuth) partHeaders() []string {
	var names []string
	if !a.query() {
		names = append(names, a.headerName())
	}
	for _, p := range a.Parts {
		if p.In == string(credtemplate.InHeader) {
			names = append(names, p.Name)
		}
	}
	return names
}

// query reports whether the key goes in a query parameter.
func (a ProbeAuth) query() bool { return a.In == string(credtemplate.InQuery) }

// placement names where the key goes, never the key.
func (a ProbeAuth) placement() string {
	if a.query() {
		return "query " + a.Name
	}
	return a.headerName()
}

// template places a query key on every request to rawURL's origin, by the
// rules the pool places a pushed one: a parameter name a query takes, a
// value with no control character or surrounding space, and a URL that
// does not set the parameter already. Errors name the field, never the
// value.
func (a ProbeAuth) template(rawURL string) (*credtemplate.Template, error) {
	tpl, err := credtemplate.Compile(rawURL, credtemplate.Part{In: credtemplate.InQuery, Name: a.Name, Value: a.Value})
	var ce *credtemplate.Error
	if errors.As(err, &ce) {
		field := "auth." + strings.TrimPrefix(ce.Field, "parts[0].")
		if ce.Field == "url" {
			field = "url"
		}
		return nil, errors.New(field + ": " + ce.Reason)
	}
	return tpl, err
}

func (a ProbeAuth) headerName() string {
	if a.Header == "" {
		return "Authorization"
	}
	return a.Header
}

func (a ProbeAuth) header() http.Header {
	v := a.Value
	if a.Type == "bearer" {
		v = "Bearer " + v
	}
	h := http.Header{}
	h.Set(a.headerName(), v)
	return h
}

// ProbeServerInfo is the upstream's serverInfo.
type ProbeServerInfo struct {
	Name    string `json:"name"`
	Title   string `json:"title,omitempty"`
	Version string `json:"version,omitempty"`
}

// ProbeResult is mcp-probe-v1's result. Error is null when OK. Tools is the
// listing ToolsHash covers, one entry per tool in the order listed: an empty
// array when OK with no tools, absent when not OK.
type ProbeResult struct {
	OK         bool             `json:"ok"`
	Era        string           `json:"era,omitempty"`
	ServerInfo *ProbeServerInfo `json:"server_info,omitempty"`
	ToolCount  *int             `json:"tool_count,omitempty"`
	ToolsHash  string           `json:"tools_hash,omitempty"`
	Tools      []ProbeTool      `json:"tools,omitzero"`
	LatencyMS  int64            `json:"latency_ms"`
	Error      *string          `json:"error"`
}

// ProbeTool is one listed tool as the probe reports it (MCPProbeTool):
// name, title and description as the upstream sent them ("" when one is
// not a JSON string), and each of the four MCP behaviour hints the upstream
// sent as a JSON boolean (nil when it left one out or sent anything else).
// Never the input or output schema. Django's add from the catalog (CN-ADD)
// sets a connector's tool posture from the hints; the name is reported as
// sent, and the caller checks it.
type ProbeTool struct {
	Name            string `json:"name"`
	Title           string `json:"title,omitempty"`
	Description     string `json:"description,omitempty"`
	ReadOnlyHint    *bool  `json:"read_only_hint,omitempty"`
	DestructiveHint *bool  `json:"destructive_hint,omitempty"`
	IdempotentHint  *bool  `json:"idempotent_hint,omitempty"`
	OpenWorldHint   *bool  `json:"open_world_hint,omitempty"`
	// Revision is the tool's revision (ToolRevision), set on a probe's
	// listing: an add from the catalog pins each tool to it.
	Revision string `json:"revision,omitempty"`
}

func probeFailed(code string) ProbeResult { return ProbeResult{Error: &code} }

// headers no inline credential may set: the gateway's own on this hop.
var probeReservedHeaders = []string{"accept", "connection", "content-length", "content-type", "host",
	"last-event-id", "mcp-method", "mcp-name", "mcp-protocol-version", "mcp-session-id", "transfer-encoding"}

// DecodeProbeRequest reads and checks one probe body. Unknown keys are
// refused, so no body can carry an egress exception.
func DecodeProbeRequest(r io.Reader) (ProbeRequest, error) {
	var body struct {
		ProbeRequest
		CredentialID json.RawMessage `json:"credential_id"` // refused when the key is present, null included
	}
	dec := json.NewDecoder(io.LimitReader(r, probeMaxBody+1))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&body); err != nil {
		return ProbeRequest{}, fmt.Errorf("the body is not one probe object: %w", err)
	}
	if _, err := dec.Token(); err != io.EOF {
		return ProbeRequest{}, errors.New("the body must hold one JSON object only")
	}
	req := body.ProbeRequest
	switch {
	case len(body.CredentialID) > 0:
		return req, errors.New("credential_id is not accepted: send the credential inline as auth")
	case strings.TrimSpace(req.OrgID) == "" || strings.TrimSpace(req.URL) == "":
		return req, errors.New("org_id and url are required")
	case req.Transport != "" && req.Transport != "http" && req.Transport != "sse":
		return req, errors.New("transport must be http or sse")
	}
	if a := req.Auth; a != nil {
		name := strings.ToLower(a.headerName())
		switch {
		case a.Type != "bearer" && a.Type != "api_key":
			return req, errors.New("auth.type must be bearer or api_key")
		case a.Value == "":
			return req, errors.New("auth.value is required")
		case hasControlChar(a.Value):
			return req, errors.New("auth.value has a control character (CR, LF, NUL, a tab or DEL), which no header or query value carries")
		case a.In != "" && !a.query():
			return req, errors.New("auth.in must be query, or absent for a key in a header")
		case a.query():
			if a.Type != "api_key" || a.Header != "" || a.Name == "" {
				return req, errors.New("a query auth is an api_key that names its parameter as auth.name, and no auth.header")
			}
			if _, err := a.template(req.URL); err != nil {
				return req, err
			}
		case a.Name != "":
			return req, errors.New("auth.name names a query parameter, with auth.in query")
		case a.Type == "api_key" && a.Header == "":
			return req, errors.New("an api_key auth needs auth.header")
		case !validHeaderName(name) || slices.Contains(probeReservedHeaders, name):
			return req, errors.New("auth.header is not a header an upstream credential may use")
		}
		if len(a.Parts) > 0 {
			// The push's own rules for a credential's parts; the provider's
			// record is applied once HandleProbe has the catalog.
			if _, err := a.partsTemplate(req.URL, nil, "", nil); err != nil {
				return req, err
			}
		}
	}
	return req, nil
}

// hasControlChar reports whether s holds a byte below 0x20 or DEL.
func hasControlChar(s string) bool {
	for i := 0; i < len(s); i++ {
		if c := s[i]; c < 0x20 || c == 0x7f {
			return true
		}
	}
	return false
}

// customerPartValue reports whether v is 1 to 253 printable ASCII characters
// with no space, the rule of a customer-set part's value.
func customerPartValue(v string) bool {
	if v == "" || len(v) > credtemplate.MaxCustomerValueChars {
		return false
	}
	for i := 0; i < len(v); i++ {
		if v[i] < '!' || v[i] > '~' {
			return false
		}
	}
	return true
}

func validHeaderName(name string) bool {
	for _, c := range []byte(name) {
		if !(c >= 'a' && c <= 'z' || c >= '0' && c <= '9' || strings.IndexByte("!#$%&'*+-.^_`|~", c) >= 0) {
			return false
		}
	}
	return name != ""
}

// SetProbeCatalog gives the probe the connector catalog its catalog_ref reads
// (nil: every catalog_ref is refused, as with no catalog loaded).
func (s *Server) SetProbeCatalog(cat credtemplate.Catalog) {
	if cat == nil {
		s.probeCatalog.Store(nil)
		return
	}
	s.probeCatalog.Store(&cat)
}

// probeConstants is the fixed headers the provider req.CatalogRef declares,
// or an error naming why the probe cannot carry its parts: the catalog is
// not loaded, the ref is malformed, unknown or of another major version, or
// the provider declares a part the probe cannot send as the listing's own
// (a customer-set part with no value in req.PartValues or not in a header, a second secret, a constant outside a header, or a
// constant header the gateway sets itself or the credential names). A
// customer-set header part takes its value from req.PartValues. Nothing here
// ever holds a secret.
func (s *Server) probeConstants(req ProbeRequest) (http.Header, error) {
	if req.CatalogRef == "" {
		if len(req.PartValues) > 0 {
			return nil, errors.New("part_values need a catalog_ref, which names the provider that declares the customer-set parts")
		}
		return nil, nil
	}
	ref, err := credtemplate.ParseRef(req.CatalogRef)
	if err != nil {
		return nil, err
	}
	var cat credtemplate.Catalog
	if p := s.probeCatalog.Load(); p != nil {
		cat = *p
	}
	if cat == nil {
		return nil, errors.New("catalog_ref names a catalog provider, but no connector catalog is loaded")
	}
	version, declared, ok := cat.CredentialParts(ref.App, ref.Provider)
	if !ok {
		return nil, fmt.Errorf("catalog_ref names %s/%s, which the loaded connector catalog does not have", ref.App, ref.Provider)
	}
	if strings.SplitN(version, ".", 2)[0] != strings.SplitN(ref.Version, ".", 2)[0] {
		return nil, fmt.Errorf("catalog_ref is version %s, and the loaded catalog has %s, another major version", ref.Version, version)
	}
	where := ref.App + "/" + ref.Provider
	names := make([]string, 0, len(req.PartValues))
	for name := range req.PartValues {
		names = append(names, name)
	}
	slices.Sort(names)
	for _, name := range names {
		if !slices.ContainsFunc(declared, func(d credtemplate.Declared) bool { return d.Customer && d.Name == name }) {
			if !validHeaderName(strings.ToLower(name)) || len(name) > 64 {
				name = "a name that is not a part name" // tenant-chosen text is never echoed
			}
			return nil, fmt.Errorf("part_values names %s, which %s does not declare as a customer-set part", name, where)
		}
	}
	secrets := 0
	var headers http.Header
	for _, d := range declared {
		switch {
		case d.Customer:
			if d.Secret || d.Value != "" || d.Prefix != "" || d.Scheme != "" {
				return nil, fmt.Errorf("%s declares the customer-set part %s %s as a secret, or with a value or a prefix", where, d.In, d.Name)
			}
			if d.In != credtemplate.InHeader {
				return nil, fmt.Errorf("%s declares a customer-set %s part %s, which a probe cannot carry", where, d.In, d.Name)
			}
			v, ok := req.PartValues[d.Name]
			if !ok {
				return nil, fmt.Errorf("part_values has no value for %s, which %s has each customer set", d.Name, where)
			}
			if !customerPartValue(v) {
				return nil, fmt.Errorf("part_values: the value of %s is not 1 to 253 printable ASCII characters without a space", d.Name)
			}
			if d.Host != nil {
				if !d.Host.SelfHosted && len(d.Host.Hosts) == 0 {
					return nil, fmt.Errorf("%s declares the host selector %s with no vendor domain", where, d.Name)
				}
				if reason := credtemplate.CheckHostSelectorRule(v, *d.Host); reason != "" {
					return nil, fmt.Errorf("part_values: the value of %s %s", d.Name, reason)
				}
			}
			name := strings.ToLower(d.Name)
			if !validHeaderName(name) || slices.Contains(probeReservedHeaders, name) ||
				name == "authorization" || name == "proxy-authorization" || strings.HasPrefix(name, "mcp-") {
				return nil, fmt.Errorf("%s declares the customer-set header %s, which a probe cannot send", where, d.Name)
			}
			if headers == nil {
				headers = http.Header{}
			}
			if headers.Get(d.Name) != "" {
				return nil, fmt.Errorf("%s declares the header %s twice", where, d.Name)
			}
			headers.Set(d.Name, v)
		case d.Secret:
			// A credential of several secret parts rides in auth.parts,
			// which probePartsTemplate holds to this record.
			if secrets++; secrets > 1 && (req.Auth == nil || len(req.Auth.Parts) == 0) {
				return nil, fmt.Errorf("%s declares more than one secret part, and the probe's auth carries one: send the others in auth.parts", where)
			}
		case d.Value == "":
			return nil, fmt.Errorf("%s declares the part %s %s with no value, which a customer would set and a probe cannot carry", where, d.In, d.Name)
		case d.In != credtemplate.InHeader:
			return nil, fmt.Errorf("%s declares a constant %s part %s, which a probe cannot carry", where, d.In, d.Name)
		default:
			name := strings.ToLower(d.Name)
			value := d.Prefix + d.Value
			if !validHeaderName(name) || slices.Contains(probeReservedHeaders, name) ||
				name == "authorization" || name == "proxy-authorization" ||
				hasControlChar(value) || d.Scheme != "" {
				return nil, fmt.Errorf("%s declares the constant header %s, which a probe cannot send", where, d.Name)
			}
			if headers == nil {
				headers = http.Header{}
			}
			if headers.Get(d.Name) != "" {
				return nil, fmt.Errorf("%s declares the header %s twice", where, d.Name)
			}
			headers.Set(d.Name, value)
		}
	}
	if a := req.Auth; a != nil && !a.query() && headers.Get(a.headerName()) != "" {
		return nil, errors.New("auth.header names a header the catalog record fixes")
	}
	return headers, nil
}

// probePartsTemplate compiles an auth with parts as the pool compiles the
// pushed credential of a server added as req.CatalogRef: every part the
// record declares as a secret carried, no part it does not declare, and its
// constant and customer-set parts placed with them (credtemplate
// ForCatalogServer). nil for an auth of one part. probeConstants has already
// accepted the ref.
func (s *Server) probePartsTemplate(req ProbeRequest) (*credtemplate.Template, error) {
	if req.Auth == nil || len(req.Auth.Parts) == 0 {
		return nil, nil
	}
	var cat credtemplate.Catalog
	if p := s.probeCatalog.Load(); p != nil {
		cat = *p
	}
	return req.Auth.partsTemplate(req.URL, cat, req.CatalogRef, req.PartValues)
}

// VerifyToolCatalog is a catalog that names, for a REST provider, the tool
// its record declares for checking a key (auth.verify.tool). A catalog
// without it gives the probe no tool to run.
type VerifyToolCatalog interface {
	VerifyTool(app, provider string) string
}

// probeVerifyTool is the verify tool of the provider req.CatalogRef names, or
// "" when there is none. probeConstants has already accepted the ref.
func (s *Server) probeVerifyTool(req ProbeRequest) string {
	if req.CatalogRef == "" {
		return ""
	}
	ref, err := credtemplate.ParseRef(req.CatalogRef)
	if err != nil {
		return ""
	}
	p := s.probeCatalog.Load()
	if p == nil {
		return ""
	}
	if v, ok := (*p).(VerifyToolCatalog); ok {
		return v.VerifyTool(ref.App, ref.Provider)
	}
	return ""
}

// HandleProbe serves POST /-/mcp/probe after the route's admin check: 400
// invalid_probe_request for a body it refuses, else 200 with the result. It
// logs the org, the host and the outcome, never the URL's path or query or
// the inline credential.
func (s *Server) HandleProbe(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	req, err := DecodeProbeRequest(http.MaxBytesReader(w, r.Body, probeMaxBody))
	if err != nil {
		w.WriteHeader(http.StatusBadRequest)
		_ = json.NewEncoder(w).Encode(map[string]string{"error": "invalid_probe_request", "message": err.Error()})
		return
	}
	constants, err := s.probeConstants(req)
	if err != nil {
		w.WriteHeader(http.StatusBadRequest)
		_ = json.NewEncoder(w).Encode(map[string]string{"error": "invalid_probe_request", "message": err.Error()})
		return
	}
	req.constants = constants
	if req.parts, err = s.probePartsTemplate(req); err != nil {
		w.WriteHeader(http.StatusBadRequest)
		_ = json.NewEncoder(w).Encode(map[string]string{"error": "invalid_probe_request", "message": err.Error()})
		return
	}
	req.verifyTool = s.probeVerifyTool(req)
	req.verifyArgs = s.probeVerifyArguments(req)
	res := s.Probe(r.Context(), req)
	host := ""
	if u, err := url.Parse(req.URL); err == nil {
		host = u.Host
	}
	errCode := ""
	if res.Error != nil {
		errCode = *res.Error
	}
	slog.Info("mcp probe", "org_id", req.OrgID, "host", host, "transport", req.Transport,
		"ok", res.OK, "era", res.Era, "error", errCode, "latency_ms", res.LatencyMS)
	_ = json.NewEncoder(w).Encode(res)
}

// Probe connects to req.URL through the egress guard, detects the era,
// lists the tools and reports them. It stores nothing. A catalog REST server
// at exactly the configured connectors runtime's URL for its app is dialled by
// the same runtime decision as its calls (Deps.RuntimeClientFor); every other
// URL gets the guard alone.
func (s *Server) Probe(ctx context.Context, req ProbeRequest) ProbeResult {
	start := time.Now()
	res := s.probe(ctx, req)
	res.LatencyMS = time.Since(start).Milliseconds()
	return res
}

// guardedDialer is the egress guard's HTTP side.
type guardedDialer interface {
	HTTPClient(timeout time.Duration, sensitive ...string) *http.Client
}

// runtimeGuarded makes the probe's clients with the connectors-runtime
// decision the server's calls are dialled by (Deps.RuntimeClientFor): a
// catalog REST server at exactly its runtime URL gets the runtime's client for
// that URL, which dials the runtime for that one endpoint and goes through the
// guard for anything else; any other server gets the guard's own client.
type runtimeGuarded struct {
	guardedDialer
	endpoint string
	make     func(timeout time.Duration, endpoint string, sensitive ...string) *http.Client
}

func (g runtimeGuarded) HTTPClient(timeout time.Duration, sensitive ...string) *http.Client {
	return g.make(timeout, g.endpoint, sensitive...)
}

func (s *Server) probe(ctx context.Context, req ProbeRequest) ProbeResult {
	u, err := url.Parse(req.URL)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Hostname() == "" || u.User != nil {
		return probeFailed(ProbeErrInvalidURL)
	}
	// The probe never dials unguarded: without the wiring's guard (a server
	// built without it) it uses one with no operator exceptions. A server the
	// catalog declares as the connectors runtime's own call is probed through
	// the same runtime client its calls use, and nothing else is.
	deps := s.Deps()
	guard, ok := deps.Dialer.(guardedDialer)
	if !ok {
		guard, _ = egress.New(egress.Options{})
	}
	if ok && deps.RuntimeClientFor != nil {
		if runtime := deps.RuntimeClientFor(req.CatalogRef, req.URL); runtime != nil {
			guard = runtimeGuarded{guardedDialer: guard, endpoint: req.URL, make: runtime}
		}
	}
	p := &prober{base: u, verify: req.verifyTool, verifyArgs: req.verifyArgs}
	var fixed []string // the constants' names, which the guard treats as sensitive too
	for name := range req.constants {
		fixed = append(fixed, name)
	}
	switch {
	case req.Auth != nil && len(req.Auth.Parts) > 0:
		tpl := req.parts
		if tpl == nil {
			if tpl, err = req.Auth.partsTemplate(req.URL, nil, "", nil); err != nil {
				return probeFailed(ProbeErrInvalidURL)
			}
		}
		// As the pool places a pushed credential of several parts
		// (sharedAuth): outermost, over the guard's transport, every part on
		// each request to the URL's origin and none on a request elsewhere.
		// The connectors runtime combines a Basic pair from its parts.
		p.client = guard.HTTPClient(0, append(req.Auth.partHeaders(), fixed...)...)
		p.client.Transport = tpl.RoundTripper(p.client.Transport)
	case req.Auth != nil && req.Auth.query():
		tpl, err := req.Auth.template(req.URL)
		if err != nil {
			return probeFailed(ProbeErrInvalidURL)
		}
		// Outermost, over the guard's transport, as the pool places a
		// catalog key (upstreamHTTPClient): each request to the URL's
		// origin goes out with the key in its query, a request to another
		// origin without it, and an error, a Location or an HTTP+SSE
		// endpoint never holds it. No header carries it.
		p.client = guard.HTTPClient(0, fixed...)
		p.client.Transport = tpl.RoundTripper(p.client.Transport)
	case req.Auth != nil:
		p.auth = req.Auth.header()
		p.client = guard.HTTPClient(0, append([]string{req.Auth.headerName()}, fixed...)...)
	default:
		p.client = guard.HTTPClient(0, fixed...)
	}
	if len(req.constants) > 0 {
		if p.auth == nil {
			p.auth = http.Header{}
		}
		for k, v := range req.constants {
			p.auth[k] = v
		}
	}
	defer p.client.CloseIdleConnections() // nothing outlives the probe
	ctx, cancel := context.WithTimeout(ctx, probeTimeout)
	defer cancel()
	if req.Transport != "sse" {
		if res, decided := p.streamable(ctx); decided || req.Transport == "http" {
			return res
		}
	}
	return p.httpSSE(ctx)
}

// probeErrorCode names a failed HTTP exchange.
func probeErrorCode(err error) string {
	var refused *egress.RefusedError
	var ne net.Error
	switch {
	case errors.As(err, &refused) && refused.Reason == egress.ReasonHTTPSRequired:
		return ProbeErrHTTPSRequired
	case errors.As(err, &refused), errors.Is(err, egress.ErrRedirectScheme):
		return ProbeErrEgressRefused
	case errors.Is(err, egress.ErrTooManyRedirects):
		return ProbeErrUpstream
	case errors.Is(err, context.DeadlineExceeded), errors.As(err, &ne) && ne.Timeout():
		return ProbeErrTimeout
	}
	return ProbeErrUnreachable
}

// prober runs one probe's requests.
type prober struct {
	client *http.Client
	base   *url.URL
	auth   http.Header // the inline credential, or nil
	nextID int
	verify string // the tool that checks the key after the listing, or ""
	// verifyArgs are the verify tool's fixed arguments, or nil for none.
	verifyArgs json.RawMessage
}

// rpcCall sends one request of an era's transport and returns its result,
// or the probe error code.
type rpcCall func(ctx context.Context, method string, params map[string]any) (json.RawMessage, string)

// reply is one HTTP answer to a request: its status and headers, and the
// JSON-RPC response it carried (nil when it carried none).
type reply struct {
	status int
	header http.Header
	msg    *Message
}

// send POSTs one JSON-RPC message to target; id 0 sends a notification.
// params is typed as a map so that a nil one is left out: JSON-RPC 2.0
// (section 4.2) allows an object or an array, or no member, never null, and
// the gateway's own client sends tools/list with no params.
func (p *prober) send(ctx context.Context, target, method string, id int, params map[string]any, extra http.Header) (*http.Response, error) {
	msg := map[string]any{"jsonrpc": "2.0", "method": method}
	if id != 0 {
		msg["id"] = id
	}
	if params != nil {
		msg["params"] = params
	}
	body, err := json.Marshal(msg)
	if err != nil {
		return nil, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, target, bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json, text/event-stream")
	for _, h := range []http.Header{extra, p.auth} {
		for k, v := range h {
			req.Header[k] = v
		}
	}
	return p.client.Do(req)
}

// post sends a request and reads its answer, a JSON body or an SSE stream.
func (p *prober) post(ctx context.Context, method string, params map[string]any, extra http.Header) (reply, error) {
	p.nextID++
	id := p.nextID
	resp, err := p.send(ctx, p.base.String(), method, id, params, extra)
	if err != nil {
		return reply{}, err
	}
	defer resp.Body.Close()
	r := reply{status: resp.StatusCode, header: resp.Header}
	body := io.LimitReader(resp.Body, probeMaxReply)
	if strings.HasPrefix(resp.Header.Get("Content-Type"), "text/event-stream") {
		events := newSSEReader(body)
		for {
			ev, err := events.next()
			if err != nil {
				return r, nil
			}
			if m := responseTo(ev.data, id); m != nil {
				r.msg = m
				return r, nil
			}
		}
	}
	data, _ := io.ReadAll(body)
	r.msg = responseTo(data, id)
	return r, nil
}

// notify sends a notification and ignores the answer.
func (p *prober) notify(ctx context.Context, target, method string, extra http.Header) {
	if resp, err := p.send(ctx, target, method, 0, nil, extra); err == nil {
		resp.Body.Close()
	}
}

// responseTo decodes data as the JSON-RPC response to request id.
func responseTo(data []byte, id int) *Message {
	var m Message
	if json.Unmarshal(data, &m) != nil || m.JSONRPC != "2.0" || string(bytes.TrimSpace(m.ID)) != strconv.Itoa(id) {
		return nil
	}
	if m.Result == nil && m.Error == nil {
		return nil
	}
	return &m
}

// resultOf is a reply's result, or why there is none.
func resultOf(r reply, err error) (json.RawMessage, string) {
	switch {
	case err != nil:
		return nil, probeErrorCode(err)
	case r.status == http.StatusUnauthorized || r.status == http.StatusForbidden:
		return nil, ProbeErrAuthRequired
	case r.status != http.StatusOK || r.msg == nil || r.msg.Error != nil:
		return nil, ProbeErrNotMCP
	}
	return r.msg.Result, ""
}

// streamable tries the Streamable HTTP eras: 2026-07-28's stateless
// server/discover, then a legacy initialize. decided is false when neither
// answered as MCP, so the caller may try 2024-11-05.
func (p *prober) streamable(ctx context.Context) (ProbeResult, bool) {
	meta := map[string]any{
		"io.modelcontextprotocol/protocolVersion":    probeEra2026,
		"io.modelcontextprotocol/clientCapabilities": map[string]any{},
		"io.modelcontextprotocol/clientInfo":         probeClientInfo,
	}
	call2026 := func(ctx context.Context, method string, params map[string]any) (json.RawMessage, string) {
		if params == nil {
			params = map[string]any{}
		}
		params["_meta"] = meta
		h := http.Header{"Mcp-Protocol-Version": {probeEra2026}, "Mcp-Method": {method}}
		if method == "tools/call" {
			// The era requires the tool's name in Mcp-Name, and a server that
			// checks it refuses the call without it.
			if name, ok := params["name"].(string); ok {
				h.Set("Mcp-Name", name)
			}
		}
		return resultOf(p.post(ctx, method, params, h))
	}
	result, code := call2026(ctx, "server/discover", nil)
	var discover struct {
		SupportedVersions []string         `json:"supportedVersions"`
		ServerInfo        *ProbeServerInfo `json:"serverInfo"`
	}
	if code == "" && json.Unmarshal(result, &discover) == nil && slices.Contains(discover.SupportedVersions, probeEra2026) {
		return p.listResult(ctx, call2026, probeEra2026, discover.ServerInfo), true
	}
	if code != ProbeErrNotMCP && code != "" {
		return probeFailed(code), true
	}

	init := map[string]any{"protocolVersion": ProtocolVersion, "capabilities": map[string]any{}, "clientInfo": probeClientInfo}
	r, err := p.post(ctx, "initialize", init, nil)
	era, info, code := initialized(resultOf(r, err))
	if code == ProbeErrNotMCP {
		return probeFailed(code), false
	}
	if code != "" {
		return probeFailed(code), true
	}
	session := http.Header{"Mcp-Protocol-Version": {era}}
	if sid := r.header.Get("Mcp-Session-Id"); sid != "" {
		session.Set("Mcp-Session-Id", sid)
		defer p.endSession(ctx, session)
	}
	p.notify(ctx, p.base.String(), "notifications/initialized", session)
	callLegacy := func(ctx context.Context, method string, params map[string]any) (json.RawMessage, string) {
		return resultOf(p.post(ctx, method, params, session))
	}
	return p.listResult(ctx, callLegacy, era, info), true
}

// initialized reads an initialize result: the negotiated era and the server.
func initialized(result json.RawMessage, code string) (string, *ProbeServerInfo, string) {
	if code != "" {
		return "", nil, code
	}
	var init struct {
		ProtocolVersion string           `json:"protocolVersion"`
		ServerInfo      *ProbeServerInfo `json:"serverInfo"`
	}
	if json.Unmarshal(result, &init) != nil || init.ProtocolVersion == "" {
		return "", nil, ProbeErrNotMCP
	}
	if !slices.Contains(config.MCPProtocolVersions(), init.ProtocolVersion) {
		return "", nil, ProbeErrUnsupportedVersion
	}
	return init.ProtocolVersion, init.ServerInfo, ""
}

// endSession ends a legacy session the probe opened, past the probe's own
// deadline if need be.
func (p *prober) endSession(ctx context.Context, session http.Header) {
	ctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 2*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodDelete, p.base.String(), nil)
	if err != nil {
		return
	}
	for _, h := range []http.Header{session, p.auth} {
		for k, v := range h {
			req.Header[k] = v
		}
	}
	if resp, err := p.client.Do(req); err == nil {
		resp.Body.Close()
	}
}

// listResult lists every tool page through call and builds the result.
func (p *prober) listResult(ctx context.Context, call rpcCall, era string, info *ProbeServerInfo) ProbeResult {
	var tools []json.RawMessage
	seen := map[string]bool{}
	cursor, size := "", 0
	for page := 0; ; page++ {
		if page == probeMaxPages {
			return probeFailed(ProbeErrUpstream)
		}
		var params map[string]any
		if cursor != "" {
			params = map[string]any{"cursor": cursor}
		}
		result, code := call(ctx, "tools/list", params)
		if code == ProbeErrNotMCP {
			code = ProbeErrUpstream // the server spoke MCP; its listing failed
		}
		if size += len(result); code == "" && size > probeMaxReply {
			code = ProbeErrUpstream // a listing too large to hold
		}
		if code != "" {
			return probeFailed(code)
		}
		var list struct {
			Tools      []json.RawMessage `json:"tools"`
			NextCursor string            `json:"nextCursor"`
		}
		if json.Unmarshal(result, &list) != nil {
			return probeFailed(ProbeErrUpstream)
		}
		tools = append(tools, list.Tools...)
		if list.NextCursor == "" {
			break
		}
		if seen[list.NextCursor] {
			return probeFailed(ProbeErrUpstream)
		}
		seen[list.NextCursor], cursor = true, list.NextCursor
	}
	hash, err := ToolsHash(tools)
	if err != nil {
		return probeFailed(ProbeErrUpstream)
	}
	if info != nil && info.Name == "" {
		info = nil
	}
	n := len(tools)
	listed := ProbeTools(tools)
	for i := range listed {
		// Each tool's revision, the one pinning compares, so an add
		// can pin the tools exactly as this listing saw them (CN-ADD).
		listed[i].Revision, _ = ToolRevision(tools[i])
	}
	if code := p.verifyKey(ctx, call, tools); code != "" {
		return probeFailed(code)
	}
	return ProbeResult{OK: true, Era: era, ServerInfo: info, ToolCount: &n, ToolsHash: hash, Tools: listed}
}

// vendorMetaKey is the _meta key under which the connectors runtime attributes
// a tool result to the vendor and the HTTP status the vendor answered.
const vendorMetaKey = "com.futureagi/vendor"

// verifyKey runs the provider's declared verify tool once and reports
// ProbeErrAuthRequired when the vendor answered it 401 or 403. A REST
// connector lists its tools from its own table, so the listing alone says
// nothing about the key. The tool must be listed, read-only and take no
// required argument the catalog's fixed arguments leave out; it is called
// with those, or none. Any other outcome (a vendor
// error that is not an auth refusal, a transport failure) is not the key's
// verdict and leaves the listing to stand.
func (p *prober) verifyKey(ctx context.Context, call rpcCall, tools []json.RawMessage) string {
	if p.verify == "" {
		return ""
	}
	callable := false
	var args map[string]any
	for _, raw := range tools {
		var t struct {
			Name        string `json:"name"`
			Annotations struct {
				ReadOnlyHint *bool `json:"readOnlyHint"`
			} `json:"annotations"`
			InputSchema struct {
				Required []string `json:"required"`
			} `json:"inputSchema"`
		}
		if json.Unmarshal(raw, &t) != nil || t.Name != p.verify {
			continue
		}
		var fits bool
		args, fits = verifyArguments(p.verifyArgs, t.InputSchema.Required)
		callable = t.Annotations.ReadOnlyHint != nil && *t.Annotations.ReadOnlyHint && fits
		break
	}
	if !callable {
		return ""
	}
	result, code := call(ctx, "tools/call", map[string]any{"name": p.verify, "arguments": args})
	if code == ProbeErrAuthRequired {
		return code
	}
	if code != "" {
		return ""
	}
	var res struct {
		IsError bool                       `json:"isError"`
		Meta    map[string]json.RawMessage `json:"_meta"`
	}
	if json.Unmarshal(result, &res) != nil || !res.IsError {
		return ""
	}
	var vendor struct {
		Status int `json:"status"`
	}
	if json.Unmarshal(res.Meta[vendorMetaKey], &vendor) == nil &&
		(vendor.Status == http.StatusUnauthorized || vendor.Status == http.StatusForbidden) {
		return ProbeErrAuthRequired
	}
	return ""
}

// ProbeTools projects a listing onto ProbeTool, in the order listed. Keys are
// matched exactly, a duplicated key keeping its last value (as ToolsHash
// reads them); a tool that is not a JSON object (which ToolsHash refuses
// first) reports an empty name.
func ProbeTools(tools []json.RawMessage) []ProbeTool {
	out := make([]ProbeTool, 0, len(tools))
	for _, raw := range tools {
		var fields map[string]json.RawMessage
		_ = json.Unmarshal(raw, &fields)
		t := ProbeTool{
			Name:        probeString(fields["name"]),
			Title:       probeString(fields["title"]),
			Description: probeString(fields["description"]),
		}
		var hints map[string]json.RawMessage
		if json.Unmarshal(fields["annotations"], &hints) == nil {
			t.ReadOnlyHint = probeBool(hints["readOnlyHint"])
			t.DestructiveHint = probeBool(hints["destructiveHint"])
			t.IdempotentHint = probeBool(hints["idempotentHint"])
			t.OpenWorldHint = probeBool(hints["openWorldHint"])
		}
		out = append(out, t)
	}
	return out
}

// probeString is raw as a string when it is a JSON string, else "" (null
// included).
func probeString(raw json.RawMessage) string {
	var s string
	if len(bytes.TrimSpace(raw)) == 0 || bytes.TrimSpace(raw)[0] != '"' || json.Unmarshal(raw, &s) != nil {
		return ""
	}
	return s
}

// probeBool is raw as a bool when it is the JSON literal true or false, else
// nil (json.Unmarshal would read null as false).
func probeBool(raw json.RawMessage) *bool {
	switch string(bytes.TrimSpace(raw)) {
	case "true":
		v := true
		return &v
	case "false":
		v := false
		return &v
	}
	return nil
}

// httpSSE tries 2024-11-05's HTTP+SSE transport: GET the URL for an event
// stream whose first event names the message endpoint (same origin), POST
// each request there, and read each answer from the stream.
func (p *prober) httpSSE(ctx context.Context) ProbeResult {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, p.base.String(), nil)
	if err != nil {
		return probeFailed(ProbeErrInvalidURL)
	}
	req.Header.Set("Accept", "text/event-stream")
	for k, v := range p.auth {
		req.Header[k] = v
	}
	resp, err := p.client.Do(req)
	if err != nil {
		return probeFailed(probeErrorCode(err))
	}
	defer resp.Body.Close()
	if resp.StatusCode == http.StatusUnauthorized || resp.StatusCode == http.StatusForbidden {
		return probeFailed(ProbeErrAuthRequired)
	}
	if resp.StatusCode != http.StatusOK || !strings.HasPrefix(resp.Header.Get("Content-Type"), "text/event-stream") {
		return probeFailed(ProbeErrNotMCP)
	}
	events := newSSEReader(resp.Body)
	first, err := events.next()
	if err != nil || first.event != "endpoint" {
		return probeFailed(ProbeErrNotMCP)
	}
	endpoint, err := p.base.Parse(strings.TrimSpace(string(first.data)))
	if err != nil || endpoint.Scheme != p.base.Scheme || endpoint.Host != p.base.Host {
		return probeFailed(ProbeErrNotMCP)
	}
	stream := make(chan []byte)
	go func() {
		defer close(stream)
		for {
			ev, err := events.next()
			if err != nil {
				return
			}
			if ev.event != "" && ev.event != "message" {
				continue
			}
			select {
			case stream <- ev.data:
			case <-ctx.Done():
				return
			}
		}
	}()
	call := func(ctx context.Context, method string, params map[string]any) (json.RawMessage, string) {
		p.nextID++
		id := p.nextID
		resp, err := p.send(ctx, endpoint.String(), method, id, params, nil)
		if err != nil {
			return nil, probeErrorCode(err)
		}
		resp.Body.Close()
		if resp.StatusCode == http.StatusUnauthorized || resp.StatusCode == http.StatusForbidden {
			return nil, ProbeErrAuthRequired
		}
		if resp.StatusCode/100 != 2 {
			return nil, ProbeErrNotMCP
		}
		for {
			select {
			case data, open := <-stream:
				if !open {
					return nil, ProbeErrNotMCP
				}
				if m := responseTo(data, id); m != nil {
					return resultOf(reply{status: http.StatusOK, msg: m}, nil)
				}
			case <-ctx.Done():
				return nil, ProbeErrTimeout
			}
		}
	}
	init := map[string]any{"protocolVersion": probeEraHTTPSE, "capabilities": map[string]any{}, "clientInfo": probeClientInfo}
	era, info, code := initialized(call(ctx, "initialize", init))
	if code != "" {
		return probeFailed(code)
	}
	p.notify(ctx, endpoint.String(), "notifications/initialized", nil)
	return p.listResult(ctx, call, era, info)
}

// sseEvent is one server-sent event.
type sseEvent struct {
	event string
	data  []byte
}

// sseReader reads server-sent events (event and data fields; id, retry and
// comments are skipped).
type sseReader struct{ sc *bufio.Scanner }

func newSSEReader(r io.Reader) *sseReader {
	sc := bufio.NewScanner(r)
	sc.Buffer(make([]byte, 0, 64<<10), probeMaxReply)
	return &sseReader{sc: sc}
}

func (s *sseReader) next() (sseEvent, error) {
	var ev sseEvent
	var data [][]byte
	for s.sc.Scan() {
		line := bytes.TrimSuffix(s.sc.Bytes(), []byte("\r"))
		if len(line) == 0 {
			if data != nil || ev.event != "" {
				ev.data = bytes.Join(data, []byte("\n"))
				return ev, nil
			}
			continue
		}
		field, value, _ := bytes.Cut(line, []byte(":"))
		value = bytes.TrimPrefix(value, []byte(" "))
		switch string(field) {
		case "event":
			ev.event = string(value)
		case "data":
			data = append(data, append([]byte(nil), value...))
		}
	}
	if err := s.sc.Err(); err != nil {
		return ev, err
	}
	return ev, io.EOF
}

// probeToolFields are the definition fields ToolsHash covers.
var probeToolFields = []string{"name", "title", "description", "inputSchema", "outputSchema", "annotations"}

// ToolsHash is the hex sha256 of a tool list's canonical form (tool pins
// reuse it for revisions). The form, exactly:
//   - each tool is projected onto those of name, title, description,
//     inputSchema, outputSchema and annotations it carries, values as the
//     upstream sent them;
//   - each projection is JSON with no insignificant whitespace and object
//     keys sorted bytewise at every depth (UTF-8 byte order, which is code
//     point order);
//   - number literals are kept byte for byte as written (1.50 stays 1.50,
//     1e3 stays 1e3), so they are compared as text, not as values;
//   - strings use encoding/json's escaping with HTML escaping off: \" \\ \b
//     \f \n \r \t, other C0 controls as \u00xx (lowercase), U+2028 and U+2029
//     as \u2028 and \u2029, and invalid UTF-8 (or an escaped lone surrogate)
//     as U+FFFD; every other character is written as itself;
//   - the projections are sorted by name (then by their bytes) and joined
//     with "," inside "[" and "]".
//
// This is not Python's json.dumps(sort_keys=True, separators=(",", ":"),
// ensure_ascii=False): that rewrites number literals as values (1.50 as 1.5,
// 1e3 as 1000.0) and writes U+2028 and U+2029 unescaped. Nor is it RFC 8785
// (JCS): that also normalizes numbers and sorts keys by UTF-16 code units.
// A recompute outside Go must follow the rules above.
func ToolsHash(tools []json.RawMessage) (string, error) {
	type entry struct {
		name  string
		canon []byte
	}
	entries := make([]entry, 0, len(tools))
	for i, raw := range tools {
		name, canon, err := canonicalTool(raw)
		if err != nil {
			return "", fmt.Errorf("tool %d: %w", i, err)
		}
		entries = append(entries, entry{name: name, canon: canon})
	}
	sort.SliceStable(entries, func(i, j int) bool {
		if entries[i].name != entries[j].name {
			return entries[i].name < entries[j].name
		}
		return bytes.Compare(entries[i].canon, entries[j].canon) < 0
	})
	h := sha256.New()
	h.Write([]byte("["))
	for i, e := range entries {
		if i > 0 {
			h.Write([]byte(","))
		}
		h.Write(e.canon)
	}
	h.Write([]byte("]"))
	return hex.EncodeToString(h.Sum(nil)), nil
}
