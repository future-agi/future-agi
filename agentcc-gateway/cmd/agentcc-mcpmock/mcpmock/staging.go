package mcpmock

import (
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"slices"
	"strings"
)

// Staging mode serves two mock connectors from one process under one public
// path, for a staging environment that has no host or certificate of its own
// to spare: the ingress sends <public base> (for example
// https://staging.example/_mock-connectors) and the two path-inserted
// well-known documents at the host root to this process over plain HTTP, and
// ends TLS itself.
//
//	<base>/healthz          200 once serving
//	<base>/mcp-key          the key mock: Streamable HTTP, takes only StagingKeyToken as a bearer
//	<base>/mcp              the OAuth mock: Streamable HTTP, takes only a token it issued
//	<base>/authorize, /token, /register, /revoke      its authorization server (consent page with Approve and Deny)
//	<base>/.well-known/oauth-authorization-server, /.well-known/openid-configuration,
//	<base>/.well-known/oauth-protected-resource[/mcp]  its metadata, under the base
//	/.well-known/oauth-authorization-server<path>     RFC 8414 path insertion at the host root
//	/.well-known/oauth-protected-resource<path>[/mcp] RFC 9728 path insertion at the host root
//
// Everything else is 404. In particular the control API and the journal of
// received requests (/__control/*, /__received, /__charges, /__health) are
// never served: they change the mock's state and keep credential hashes, and
// a public path is no place for either. Every URL the mock publishes (issuer,
// endpoints, resource, the 401's resource_metadata, the consent form's action)
// names the public base. It keeps no request or charge journal. Standard
// library only; no outbound request.

const (
	// StagingKeyToken is the bearer the key mock takes: a fixed synthetic
	// value, a secret of nothing. Any other value is refused 401.
	StagingKeyToken = "e2e-mcp-upstream-bearer-not-a-secret"
	// StagingKeyEndpoint and StagingOAuthEndpoint are the two MCP endpoints
	// under the public base.
	StagingKeyEndpoint   = "/mcp-key"
	StagingOAuthEndpoint = "/mcp"

	// EnvStagingPublicBase switches the staging image into staging mode and
	// names the public base URL, e.g. https://host/_mock-connectors.
	EnvStagingPublicBase = "MCPMOCK_PUBLIC_BASE"
	// EnvStagingListen is the plain-HTTP listen address (default :8080).
	EnvStagingListen = "MCPMOCK_LISTEN"
	// EnvStagingRedirectOrigins names, comma-separated, the origins a
	// client may register redirects on; when unset, staging mode allows only
	// its public base's own origin.
	EnvStagingRedirectOrigins = "MCPMOCK_REDIRECT_ORIGINS"
	stagingListen             = ":8080"
)

const (
	wkProtectedResource = "/.well-known/oauth-protected-resource"
	wkAuthServer        = "/.well-known/oauth-authorization-server"
	wkOpenID            = "/.well-known/openid-configuration"
)

// StagingConfig configures NewStaging.
type StagingConfig struct {
	// PublicBase is the URL clients reach the mock at, with the path the
	// ingress maps to it: https://host/_mock-connectors. Required.
	PublicBase string
	// Fixtures are the tool, resource and prompt fixtures both mocks serve.
	Fixtures *Fixtures
	// RedirectOrigins limits the OAuth app's registrable redirects; empty
	// means the public base's own origin.
	RedirectOrigins []string
}

// StagingEnv reads staging mode from the environment: on is false when
// EnvStagingPublicBase is unset or empty, in which case the binary is the
// e2e mock. It returns the config (without Fixtures) and the listen address.
func StagingEnv(lookup func(string) (string, bool)) (cfg StagingConfig, listen string, on bool, err error) {
	base, _ := lookup(EnvStagingPublicBase)
	if base == "" {
		return StagingConfig{}, "", false, nil
	}
	if _, err := stagingPrefix(base); err != nil {
		return StagingConfig{}, "", true, fmt.Errorf("%s: %w", EnvStagingPublicBase, err)
	}
	listen = stagingListen
	if v, _ := lookup(EnvStagingListen); v != "" {
		listen = v
	}
	origins, err := stagingRedirectOrigins(base, lookup)
	if err != nil {
		return StagingConfig{}, "", true, err
	}
	return StagingConfig{PublicBase: base, RedirectOrigins: origins}, listen, true, nil
}

// stagingRedirectOrigins is EnvStagingRedirectOrigins, or the public base's
// own origin when it is unset or empty, normalised.
func stagingRedirectOrigins(base string, lookup func(string) (string, bool)) ([]string, error) {
	var named []string
	if v, _ := lookup(EnvStagingRedirectOrigins); strings.TrimSpace(v) != "" {
		named = strings.Split(v, ",")
	} else {
		u, err := url.Parse(base)
		if err != nil {
			return nil, fmt.Errorf("%s: %w", EnvStagingPublicBase, err)
		}
		named = []string{u.Scheme + "://" + u.Host}
	}
	origins, err := redirectOrigins(named)
	if err != nil {
		return nil, fmt.Errorf("%s: %w", EnvStagingRedirectOrigins, err)
	}
	return origins, nil
}

// stagingPrefix is the path of a public base, without a trailing slash.
func stagingPrefix(base string) (string, error) {
	u, err := url.Parse(base)
	switch {
	case err != nil || !u.IsAbs() || u.Host == "" || (u.Scheme != "http" && u.Scheme != "https"):
		return "", fmt.Errorf("public base %q is not an http or https URL", base)
	case u.RawQuery != "" || u.Fragment != "" || u.User != nil || strings.Contains(base, "?") || strings.Contains(base, "#"):
		return "", fmt.Errorf("public base %q must have no query, fragment or user", base)
	}
	prefix := strings.TrimRight(u.EscapedPath(), "/")
	switch {
	case prefix == "":
		return "", fmt.Errorf("public base %q has no path: staging mode serves under a path of the host", base)
	case slices.ContainsFunc(strings.Split(prefix, "/"), func(seg string) bool { return seg == "." || seg == ".." }):
		return "", fmt.Errorf("public base path %q must not hold . or .. segments", prefix)
	case strings.Contains(prefix, "//") || strings.HasPrefix(prefix, "/__") || strings.Trim(prefix, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~/") != "":
		return "", fmt.Errorf("public base path %q must be plain path segments, and not start with /__", prefix)
	}
	return prefix, nil
}

// NewStaging builds the staging handler (see the package comment above).
func NewStaging(cfg StagingConfig) (http.Handler, error) {
	prefix, err := stagingPrefix(cfg.PublicBase)
	if err != nil {
		return nil, err
	}
	if cfg.Fixtures == nil {
		return nil, errors.New("staging mode needs fixtures")
	}
	base := strings.TrimRight(cfg.PublicBase, "/")
	era, err := ParseEra("dual")
	if err != nil {
		return nil, err
	}
	key, err := New(Config{Era: era, Auth: "bearer:" + StagingKeyToken, Path: StagingKeyEndpoint, PublicURL: base}, cfg.Fixtures)
	if err != nil {
		return nil, err
	}
	origins := cfg.RedirectOrigins
	if len(origins) == 0 {
		if origins, err = stagingRedirectOrigins(base, func(string) (string, bool) { return "", false }); err != nil {
			return nil, err
		}
	}
	oauth, err := New(Config{Era: era, Auth: "oauth", Path: StagingOAuthEndpoint, PublicURL: base, RedirectOrigins: origins}, cfg.Fixtures)
	if err != nil {
		return nil, err
	}
	key.DisableJournal()
	oauth.DisableJournal()
	return &staging{prefix: prefix, key: key.Handler(), oauth: oauth.Handler()}, nil
}

type staging struct {
	prefix     string
	key, oauth http.Handler
}

func (s *staging) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	// An encoded slash would decode into a path separator the ingress never
	// saw; nothing here is reached that way.
	if strings.Contains(strings.ToLower(r.URL.RawPath), "%2f") {
		http.NotFound(w, r)
		return
	}
	p := r.URL.Path
	// RFC 8414 and RFC 9728 insert the issuer's or resource's path after the
	// well-known name, at the host root.
	if rest, ok := strings.CutPrefix(p, wkAuthServer+s.prefix); ok && rest == "" {
		s.forward(s.oauth, w, r, wkAuthServer)
		return
	}
	if rest, ok := strings.CutPrefix(p, wkProtectedResource+s.prefix); ok && (rest == "" || rest == StagingOAuthEndpoint) {
		s.forward(s.oauth, w, r, wkProtectedResource+rest)
		return
	}
	local, ok := strings.CutPrefix(p, s.prefix)
	if !ok || !strings.HasPrefix(local, "/") {
		http.NotFound(w, r)
		return
	}
	switch local {
	case "/healthz":
		if r.Method != http.MethodGet && r.Method != http.MethodHead {
			w.Header().Set("Allow", "GET, HEAD")
			w.WriteHeader(http.StatusMethodNotAllowed)
			return
		}
		w.Header().Set("Content-Type", "text/plain; charset=utf-8")
		_, _ = w.Write([]byte("ok\n"))
	case StagingKeyEndpoint:
		s.forward(s.key, w, r, local)
	case StagingOAuthEndpoint, "/authorize", "/token", "/register", "/revoke",
		wkAuthServer, wkProtectedResource, wkProtectedResource + StagingOAuthEndpoint:
		s.forward(s.oauth, w, r, local)
	case wkOpenID:
		// OIDC discovery appended to an issuer that has a path: the same
		// authorization server document.
		s.forward(s.oauth, w, r, wkAuthServer)
	default:
		http.NotFound(w, r)
	}
}

// forward serves r as path on h, which is mounted at the host root.
func (s *staging) forward(h http.Handler, w http.ResponseWriter, r *http.Request, path string) {
	r2 := r.Clone(r.Context())
	r2.URL.Path, r2.URL.RawPath = path, ""
	h.ServeHTTP(w, r2)
}
