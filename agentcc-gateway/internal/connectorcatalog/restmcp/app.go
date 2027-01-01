package restmcp

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"regexp"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

// DefaultMaxBytes caps a tool's result when its response block names no
// maxBytes.
const DefaultMaxBytes = 100_000

// restURLPrefix starts every rest provider's transport.url (the L0 rule:
// exactly https://{connectorsHost}/<app-id>/mcp).
const restURLPrefix = "https://{connectorsHost}"

// bodyInput is the input that carries a request body (the generator's
// request contract).
const bodyInput = "body"

var placeholderRE = regexp.MustCompile(`\{([^{}/]+)\}`)

// hostNameRE is the manifest's hostname pattern (manifest/defs.go "hostname")
// with one label allowed: an x-origin's host must be an ASCII DNS name. The
// vendor.domains it must sit under are manifest hostnames (two labels or more),
// so the catalog bounds the rest; one label keeps the egress tests' localhost.
var hostNameRE = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?([.][a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$`)

// App is one rest provider, compiled for serving at Path.
type App struct {
	ID, Provider string
	Name         string // the app's display name
	VendorName   string // vendor.name, for attribution
	Path         string // /<app-id>/mcp

	cred   *credentialSpec
	tools  []*Tool
	byName map[string]*Tool
	listed []json.RawMessage // tools/list entries, in tool order
	hash   string            // binds list cursors to this tool list

	// When a platform-managed REST sibling (auth.kind == managed_vendor)
	// shares /<app-id>/mcp with a BYO api_key REST provider, managed calls
	// authenticated via managedBearerFallback are strictly scoped to the
	// managed provider's declared tool subset so account-scoped BYO tools
	// never leak onto a shared platform key.
	managedByName map[string]*Tool
	managedListed []json.RawMessage
	managedHash   string

	// oauth is the app's oauth2 REST sibling, which shares /<app-id>/mcp with
	// this api_key provider: it answers every request whose Authorization is
	// not under this provider's own scheme (forRequest), with its own
	// credential rule and tools.
	oauth *App
}

// Tool is one tool and the REST call it makes.
type Tool struct {
	Name        string
	annotations manifest.Annotations
	method      string
	origin      string // scheme://host[:port], under vendor.domains
	host        string // origin's host, for attribution
	path        string // operation.path, {name} placeholders included
	pathParams  []string
	reserved    map[string]*regexp.Regexp
	schema      *inputSchema
	unwrap      string
	fields      []string
	maxBytes    int
	structured  bool // the tool declares an outputSchema: results carry structuredContent
	retry       retryPolicy
}

// Refusal is a provider, or one of its tools, that Compile refuses, and why.
type Refusal struct {
	App, Provider string
	Tool          string // empty when the provider as a whole is refused
	Reason        string
}

func (r Refusal) String() string {
	if r.Tool == "" {
		return r.App + "/" + r.Provider + ": " + r.Reason
	}
	return r.App + "/" + r.Provider + ": tool " + r.Tool + ": " + r.Reason
}

// CompileError is everything Compile refused, one line per refusal, each
// naming its app, provider and tool.
type CompileError struct{ Refusals []Refusal }

func (e *CompileError) Error() string {
	lines := make([]string, len(e.Refusals))
	for i, r := range e.Refusals {
		lines[i] = r.String()
	}
	return strings.Join(lines, "\n")
}

// Compile turns every rest provider of cat into an App. Sunset providers
// are left out (CompileSunset). Anything the runtime cannot serve as declared
// is refused, naming the app, the provider and the tool: a tool whose request
// would go anywhere but an https vendor host under its app's vendor.domains
// above all (the catalog check does not read x-origin, so this is where it is
// enforced). A catalog with any refusal is served not at all: Compile then
// returns no App and a *CompileError listing every refusal.
func Compile(cat *manifest.Catalog) ([]*App, error) {
	apps, refused := compileProviders(cat, servedProvider)
	if len(refused) > 0 {
		return nil, &CompileError{Refusals: refused}
	}
	return apps, nil
}

// CompileSunset turns the sunset rest providers of cat into Apps, for the
// connections that an app had when it left the list of apps to add. A provider
// whose path one of served has, or that the runtime cannot serve as declared,
// is left out.
func CompileSunset(cat *manifest.Catalog, served []*App) []*App {
	taken := make(map[string]bool, len(served))
	for _, app := range served {
		taken[app.Path] = true
	}
	apps, _ := compileProviders(cat, func(p *manifest.Provider) bool {
		return p.Kind == manifest.KindREST && !servedProvider(p)
	})
	return slices.DeleteFunc(apps, func(app *App) bool { return taken[app.Path] })
}

// compileProviders turns the providers of cat that include takes into Apps, and
// lists what it refused of them.
func compileProviders(cat *manifest.Catalog, include func(*manifest.Provider) bool) ([]*App, []Refusal) {
	var apps []*App
	var refused []Refusal
	paths := map[string]*App{}
	for _, a := range cat.Apps {
		for _, p := range a.Providers {
			if !include(p) {
				continue
			}
			app, rs := compileApp(a, p)
			if len(rs) > 0 {
				refused = append(refused, rs...)
				continue
			}
			if other, dup := paths[app.Path]; dup {
				if primary, sibling, ok := oauthSiblings(other, app); ok {
					primary.oauth = sibling
					if primary != other {
						apps[slices.Index(apps, other)] = primary
						paths[app.Path] = primary
					}
					continue
				}
				// A platform-managed REST sibling (auth.kind == managed_vendor)
				// shares the app's /<app-id>/mcp route with the BYO api_key
				// REST provider so the gateway can authenticate managed calls
				// with Authorization: Bearer <platform_key> while BYO calls
				// keep sending the provider's declared API-key header/query.
				if other.ID == app.ID && other.oauth == nil && !other.cred.oauth2 && !app.cred.oauth2 && !other.cred.noAuth && !app.cred.noAuth && ((p.Auth.Kind == manifest.AuthManagedVendor && !other.cred.bearer) || (other.cred.bearer && p.Auth.Kind == manifest.AuthAPIKey)) {
					if other.cred.bearer && p.Auth.Kind == manifest.AuthAPIKey {
						if rs := app.setManagedScope(other); len(rs) > 0 {
							refused = append(refused, rs...)
							continue
						}
						app.cred.managedBearerFallback = true
						for i := range apps {
							if apps[i] == other {
								apps[i] = app
								break
							}
						}
						paths[app.Path] = app
					} else {
						if rs := other.setManagedScope(app); len(rs) > 0 {
							refused = append(refused, rs...)
							continue
						}
						other.cred.managedBearerFallback = true
					}
					continue
				}
				refused = append(refused, Refusal{App: a.ID, Provider: p.ID,
					Reason: fmt.Sprintf("%s is already served by %s", app.Path, other.ID+"/"+other.Provider)})
				continue
			}
			paths[app.Path] = app
			apps = append(apps, app)
		}
	}
	return apps, refused
}

// oauthSiblings pairs an app's api_key provider with its oauth2 provider on
// their one path: the api_key one is primary, the oauth2 one its sibling. ok is
// false when the pair cannot share the path, because a request would not say
// which of the two it is for. It says so only when the api_key provider takes
// its secret in Authorization under a declared scheme other than Bearer
// (Discord's "Bot "), and no managed sibling already claims Bearer.
func oauthSiblings(a, b *App) (primary, sibling *App, ok bool) {
	if a.cred.oauth2 {
		a, b = b, a
	}
	if a.ID != b.ID || a.cred.oauth2 || !b.cred.oauth2 || a.oauth != nil || a.cred.bearer || a.cred.managedBearerFallback {
		return nil, nil, false
	}
	return a, b, a.cred.ownScheme() != ""
}

// ownScheme is the declared scheme, other than Bearer, under which the
// credential's secret is sent in Authorization ("Bot"), or "" when there is none.
func (s *credentialSpec) ownScheme() string {
	for _, p := range s.parts {
		if p.in != "header" || !p.secret || !strings.EqualFold(p.name, "Authorization") {
			continue
		}
		scheme, _, spaced := strings.Cut(p.prefix, " ")
		if spaced && !strings.EqualFold(scheme, "Bearer") {
			return scheme
		}
		return ""
	}
	return ""
}

// forRequest is the provider that answers r. On a shared path the api_key
// provider, which sends its Authorization header on to the vendor as given,
// answers only its own scheme followed by a space, or a request with no
// credential. Everything else goes to the oauth2 sibling, whose parser takes
// a well-formed bearer token and refuses the rest. So no spelling of a
// person's token ("Bearer" and a tab, a colon, or nothing after it) can reach
// the vendor through the api_key provider.
func (a *App) forRequest(r *http.Request) *App {
	if a == nil || a.oauth == nil {
		return a
	}
	authorization := r.Header.Get("Authorization")
	scheme, _, spaced := strings.Cut(authorization, " ")
	if authorization == "" || (spaced && strings.EqualFold(scheme, a.cred.ownScheme())) {
		return a
	}
	return a.oauth
}

// sharesPath reports whether the app's path answers more than one tool list,
// chosen by the request's credential.
func (a *App) sharesPath() bool { return a.managedByName != nil || a.oauth != nil }

func sameToolSet(a, b *App) bool {
	if a == nil || b == nil || len(a.byName) != len(b.byName) {
		return false
	}
	for name := range a.byName {
		if b.byName[name] == nil {
			return false
		}
	}
	return true
}

func (s *credentialSpec) usesAuthorizationHeader() bool {
	if s == nil {
		return false
	}
	if s.bearer {
		return true
	}
	for _, p := range s.parts {
		if p.in == "header" && strings.EqualFold(p.name, "Authorization") {
			return true
		}
	}
	return false
}

func (a *App) setManagedScope(managed *App) []Refusal {
	if managed == nil {
		return nil
	}
	if a.cred.usesAuthorizationHeader() && !sameToolSet(a, managed) {
		return []Refusal{{
			App:      managed.ID,
			Provider: managed.Provider,
			Reason:   "managed provider tool subset cannot be isolated from api_key provider sharing the Authorization header",
		}}
	}
	var refused []Refusal
	credNames := a.cred.names()
	for _, t := range managed.tools {
		if clash := a.cred.queryClash(t); clash != "" {
			refused = append(refused, Refusal{App: managed.ID, Provider: managed.Provider, Tool: t.Name, Reason: clash})
			continue
		}
		t.schema.reserveCredentialNames(credNames)
	}
	if len(refused) > 0 {
		return refused
	}
	a.managedByName = managed.byName
	a.managedListed = managed.listed
	a.managedHash = managed.hash
	return nil
}

func (a *App) toolFor(name string, cred *credential) *Tool {
	if cred != nil && cred.managedFallback && a.managedByName != nil {
		return a.managedByName[name]
	}
	return a.byName[name]
}

func (a *App) listedFor(cred *credential) ([]json.RawMessage, string) {
	if cred != nil && cred.managedFallback && a.managedByName != nil {
		return a.managedListed, a.managedHash
	}
	return a.listed, a.hash
}

func servedProvider(p *manifest.Provider) bool {
	return p.Kind == manifest.KindREST && p.Lifecycle.Status != "sunset"
}

// ListedTools compiles one provider and returns exactly the entries the
// runtime's tools/list would use. Providers the runtime does not serve have
// no entries; a compilation refusal never returns a partial list.
func ListedTools(a *manifest.App, p *manifest.Provider) ([]json.RawMessage, error) {
	if !servedProvider(p) {
		return nil, nil
	}
	app, refused := compileApp(a, p)
	if len(refused) > 0 {
		return nil, &CompileError{Refusals: refused}
	}
	return app.listed, nil
}

func compileApp(a *manifest.App, p *manifest.Provider) (*App, []Refusal) {
	refuse := func(reason string) []Refusal { return []Refusal{{App: a.ID, Provider: p.ID, Reason: reason}} }
	rest, ok := strings.CutPrefix(p.Transport.URL, restURLPrefix)
	if !ok || rest != "/"+a.ID+"/mcp" {
		return nil, refuse(fmt.Sprintf("transport.url %s is not %s/%s/mcp", p.Transport.URL, restURLPrefix, a.ID))
	}
	cred, err := compileCredential(a.ID, a.Vendor.Domains, p.Auth)
	if err != nil {
		return nil, refuse(err.Error())
	}
	app := &App{ID: a.ID, Provider: p.ID, Name: a.Name, VendorName: a.Vendor.Name, Path: rest,
		cred: cred, byName: map[string]*Tool{}}
	var refused []Refusal
	toolRefused := func(name, reason string) {
		refused = append(refused, Refusal{App: a.ID, Provider: p.ID, Tool: name, Reason: reason})
	}
	sum := sha256.New()
	retry := compileRetry(p.Retry)
	for _, mt := range p.AllTools() {
		t, err := compileToolWithSelector(a, mt, retry, cred.host != nil)
		if err != nil {
			toolRefused(mt.Name, err.Error())
			continue
		}
		if app.byName[t.Name] != nil {
			toolRefused(t.Name, "is declared twice")
			continue
		}
		if clash := cred.queryClash(t); clash != "" {
			toolRefused(t.Name, clash)
			continue
		}
		t.schema.reserveCredentialNames(cred.names())
		entry, err := listEntry(mt, t)
		if err != nil {
			toolRefused(mt.Name, err.Error())
			continue
		}
		app.tools = append(app.tools, t)
		app.byName[t.Name] = t
		app.listed = append(app.listed, entry)
		sum.Write(entry)
	}
	if len(refused) > 0 {
		return nil, refused
	}
	if len(app.tools) == 0 {
		return nil, refuse("declares no tools")
	}
	app.hash = hex.EncodeToString(sum.Sum(nil))[:16]
	return app, nil
}

func compileTool(a *manifest.App, mt manifest.Tool, retry retryPolicy) (*Tool, error) {
	return compileToolWithSelector(a, mt, retry, false)
}

func compileToolWithSelector(a *manifest.App, mt manifest.Tool, retry retryPolicy, hasHostSelector bool) (*Tool, error) {
	if mt.Operation == nil {
		return nil, errors.New("has no operation (a rest tool makes one REST call)")
	}
	schema, err := parseInputSchema(mt.InputSchema)
	if err != nil {
		return nil, err
	}
	origin, host, err := vendorOrigin(schema.origin, a.Vendor.Domains)
	if err != nil {
		return nil, err
	}
	// Build-time demo/sandbox/placeholder admission check (OME-1686 / OME-1436):
	// never admit public demo/sandbox origins, and never admit placeholder
	// origins (your-*) unless the provider declares a customer host_selector.
	if isPublicDemoOrSandboxHost(host) {
		return nil, fmt.Errorf("%s host %s targets a public demo, sandbox, or example host and cannot be compiled", keyOrigin, host)
	}
	if !hasHostSelector && isBlockedDemoOrPlaceholderHost(host) {
		return nil, fmt.Errorf("%s host %s is a placeholder host and requires a host_selector credential part", keyOrigin, host)
	}
	t := &Tool{Name: mt.Name, annotations: mt.Annotations, method: mt.Operation.Method,
		origin: origin, host: host, path: mt.Operation.Path, schema: schema, maxBytes: DefaultMaxBytes, retry: retry}
	t.structured = len(mt.OutputSchema) > 0
	if r := mt.Response; r != nil {
		t.unwrap, t.fields = r.Unwrap, r.Fields
		if r.MaxBytes > 0 {
			t.maxBytes = r.MaxBytes
		}
	}
	// The annotations must not contradict the method: the
	// generator refuses these, and the runtime refuses them again at load, so
	// a hand-edited tools.generated.json is not served as read-only.
	switch m := t.method; {
	case mt.Annotations.ReadOnlyHint && (m == "PUT" || m == "PATCH" || m == "DELETE"):
		return nil, fmt.Errorf("annotations.readOnlyHint is true on a %s, which writes, so it is never read-only", m)
	case m == "DELETE" && !mt.Annotations.DestructiveHint:
		return nil, errors.New("annotations.destructiveHint is false on a DELETE, which is always destructive")
	}
	if !strings.HasPrefix(t.path, "/") {
		// The URL is the origin followed by the path: without the "/", the
		// path would name the host ("@attacker.example/x").
		return nil, fmt.Errorf("operation.path does not start with /, so it would move the request off %s", keyOrigin)
	}
	if strings.ContainsAny(placeholderRE.ReplaceAllString(t.path, ""), "{}?#") {
		return nil, fmt.Errorf("operation.path %s has an unbalanced placeholder, a query or a fragment", t.path)
	}
	if schema.graphql != "" {
		if t.method != "POST" || schema.inputs[bodyInput] == nil || !contains(schema.required, bodyInput) {
			return nil, fmt.Errorf("%s needs a POST with a required body input, which carries the GraphQL document", keyGraphQL)
		}
	}
	for _, m := range placeholderRE.FindAllStringSubmatch(t.path, -1) {
		name := strings.TrimPrefix(m[1], "+")
		in := schema.inputs[name]
		if in == nil {
			return nil, fmt.Errorf("operation.path names {%s}, which is not an input", name)
		}
		if !contains(schema.required, name) && in.constVal == nil && !(a.ID == "quickbooks" && name == "realmId") {
			return nil, fmt.Errorf("path input %s is not required", name)
		}
		if strings.HasPrefix(m[1], "+") {
			pattern, err := compileResourcePattern(in)
			if err != nil {
				return nil, fmt.Errorf("path input %s: %w", name, err)
			}
			if t.reserved == nil {
				t.reserved = map[string]*regexp.Regexp{}
			}
			t.reserved[name] = pattern
			if in.constVal != nil {
				if _, err := resourcePath(name, in.constVal, pattern); err != nil {
					return nil, err
				}
			}
		}
		t.pathParams = append(t.pathParams, name)
	}
	if schema.formSeen {
		switch {
		case schema.form == nil:
			return nil, fmt.Errorf("%s is form, but the tool has no %s input to carry the form", keyBodyEncoding, bodyInput)
		case schema.graphql != "":
			return nil, fmt.Errorf("%s is form, but %s sends a JSON document", keyBodyEncoding, keyGraphQL)
		}
	}
	if in := schema.inputs[bodyInput]; in != nil {
		switch {
		case contains(t.pathParams, bodyInput):
			return nil, errors.New("the body input cannot also be a path input")
		case t.method == "GET" || t.method == "DELETE":
			return nil, fmt.Errorf("a %s carries no body, so the body input could never be sent", t.method)
		}
	}
	return t, nil
}

// vendorOrigin checks a tool's x-origin: https, a host name (never an IP
// literal) under one of the app's vendor domains, no path, query, fragment
// or user info. A refused origin is described, never echoed: it may carry
// user info or a query from the server a spec declared.
func vendorOrigin(raw string, domains []string) (origin, host string, err error) {
	if raw == "" {
		return "", "", fmt.Errorf("inputSchema has no %s: the runtime sends a call only to the origin the generator named", keyOrigin)
	}
	u, err := url.Parse(raw)
	if err != nil {
		return "", "", fmt.Errorf("%s is not a URL", keyOrigin)
	}
	host = strings.ToLower(u.Hostname())
	switch {
	case u.Scheme != "https":
		return "", "", fmt.Errorf("%s for host %s is not https", keyOrigin, host)
	case u.User != nil:
		return "", "", fmt.Errorf("%s for host %s carries user info; it must be a scheme and host only", keyOrigin, host)
	case u.RawQuery != "" || u.Fragment != "" || (u.Path != "" && u.Path != "/") || u.Opaque != "":
		return "", "", fmt.Errorf("%s for host %s has a path, a query or a fragment; it must be a scheme and host only", keyOrigin, host)
	case net.ParseIP(host) != nil:
		return "", "", fmt.Errorf("%s host %s is an IP address; it must be a vendor host name", keyOrigin, host)
	case !hostNameRE.MatchString(host):
		// A zoned IPv6 literal is no IP to net.ParseIP and its zone can end in
		// a vendor domain; a non-ASCII name may map to another host when it is
		// dialled. Only an ASCII host name passes (the manifest's hostname
		// pattern), and the refused host is not echoed.
		return "", "", fmt.Errorf("%s host is not a host name (an ASCII DNS name); it must be a vendor host name", keyOrigin)
	}
	for _, d := range domains {
		d = strings.ToLower(d)
		if host == d || strings.HasSuffix(host, "."+d) {
			return "https://" + strings.ToLower(u.Host), host, nil
		}
	}
	return "", "", fmt.Errorf("%s host %s is not under the app's vendor.domains %v", keyOrigin, host, domains)
}

// listEntry is the tool as tools/list serves it: name, title, description,
// the inputSchema without the generator's annotations, the outputSchema and
// all four annotations as the manifest declares them.
func listEntry(mt manifest.Tool, t *Tool) (json.RawMessage, error) {
	entry := map[string]any{
		"name":        mt.Name,
		"inputSchema": json.RawMessage(t.schema.listed),
		"annotations": map[string]any{
			"readOnlyHint":    mt.Annotations.ReadOnlyHint,
			"destructiveHint": mt.Annotations.DestructiveHint,
			"idempotentHint":  mt.Annotations.IdempotentHint,
			"openWorldHint":   mt.Annotations.OpenWorldHint,
		},
	}
	if mt.Title != "" {
		entry["title"] = mt.Title
		entry["annotations"].(map[string]any)["title"] = mt.Title
	}
	if mt.Description != "" {
		entry["description"] = mt.Description
	}
	if len(mt.OutputSchema) > 0 {
		entry["outputSchema"] = stripAnnotations(decodeAny(mt.OutputSchema), false)
	}
	return json.Marshal(entry)
}

// Tool returns the app's tool with the name, or nil.
func (a *App) Tool(name string) *Tool { return a.byName[name] }

// ToolCount is the number of tools the app serves.
func (a *App) ToolCount() int { return len(a.tools) }

func contains(list []string, s string) bool {
	for _, v := range list {
		if v == s {
			return true
		}
	}
	return false
}
