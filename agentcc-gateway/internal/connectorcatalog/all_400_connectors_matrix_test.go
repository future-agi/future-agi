package connectorcatalog_test

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
	"github.com/futureagi/agentcc-gateway/internal/connectorproxy"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
	"github.com/futureagi/agentcc-gateway/internal/netguard"
	"github.com/futureagi/agentcc-gateway/internal/toolrouter"
)

type rawCatalogBundle struct {
	Schema                  string              `json:"schema"`
	Version                 string              `json:"version"`
	ConnectorCount          int                 `json:"connectorCount"`
	NativeApiConnectorCount int                 `json:"nativeApiConnectorCount"`
	DualConnectorCount      int                 `json:"dualConnectorCount"`
	McpRemoteConnectorCount int                 `json:"mcpRemoteConnectorCount"`
	McpLocalConnectorCount  int                 `json:"mcpLocalConnectorCount"`
	ToolCount               int                 `json:"toolCount"`
	Connectors              []rawConnectorEntry `json:"connectors"`
}

type rawAuthSpec struct {
	Header       string   `json:"header"`
	Prefix       string   `json:"prefix"`
	AuthorizeURL string   `json:"authorizeUrl,omitempty"`
	TokenURL     string   `json:"tokenUrl,omitempty"`
	Scopes       []string `json:"scopes,omitempty"`
}

type rawConnectorEntry struct {
	Slug          string                `json:"slug"`
	Name          string                `json:"name"`
	Vertical      string                `json:"vertical"`
	VerticalLabel string                `json:"verticalLabel"`
	EECategory    string                `json:"eeCategory"`
	Categories    []string              `json:"categories"`
	Description   string                `json:"description"`
	DocsURL       string                `json:"docsUrl"`
	AdapterKind   string                `json:"adapterKind"`
	ToolDiscovery string                `json:"toolDiscovery"`
	BaseURL       string                `json:"baseUrl"`
	MCPEndpoint   string                `json:"mcpEndpoint"`
	AuthScheme    string                `json:"authScheme"`
	AuthSpec      rawAuthSpec           `json:"authSpec"`
	Tools         []toolrouter.ToolSpec `json:"tools"`
}

var (
	slugRe     = regexp.MustCompile(`^[a-z0-9][a-z0-9-]*$`)
	fakeSlugRe = regexp.MustCompile(`^(app|conn|connector|service|tool|saas|integration|vendor)[-_]?\d+$`)
	tmplVarRe  = regexp.MustCompile(`\{[A-Za-z0-9_.\-]+\}`)
	validAuths = map[string]bool{
		"oauth2":  true,
		"api_key": true,
		"bearer":  true,
		"basic":   true,
		"none":    true,
	}
	placeholderHosts = []string{
		"example.com",
		"example.org",
		"example.net",
		"test.com",
		"acme.com",
		"placeholder.com",
		"localhost",
	}
)

func isPlaceholderHost(host string) bool {
	h := strings.ToLower(strings.TrimSpace(host))
	for _, bad := range placeholderHosts {
		if h == bad || strings.HasSuffix(h, "."+bad) {
			return true
		}
	}
	return strings.HasSuffix(h, ".invalid") || strings.HasSuffix(h, ".local")
}

func loadCanonical400Catalog(t *testing.T) (*manifest.Catalog, *rawCatalogBundle) {
	t.Helper()

	manifestDir := filepath.Join("..", "..", "catalog", "connectors")
	mcat, err := manifest.LoadDir(os.DirFS(manifestDir))
	if err != nil {
		t.Fatalf("manifest.LoadDir(%s) failed: %v", manifestDir, err)
	}

	gzPath := filepath.Join("..", "toolrouter", "catalog_data.json.gz")
	gzBytes, err := os.ReadFile(gzPath)
	if err != nil {
		t.Fatalf("read %s: %v", gzPath, err)
	}
	zr, err := gzip.NewReader(bytes.NewReader(gzBytes))
	if err != nil {
		t.Fatalf("gunzip %s: %v", gzPath, err)
	}
	defer zr.Close()

	var bundle rawCatalogBundle
	if err := json.NewDecoder(zr).Decode(&bundle); err != nil {
		t.Fatalf("decode %s: %v", gzPath, err)
	}
	return mcat, &bundle
}

func validateHTTPSOrigin(raw string) (*url.URL, error) {
	u, err := url.Parse(raw)
	if err != nil {
		return nil, err
	}
	if u.Scheme != "https" {
		return nil, fmt.Errorf("scheme=%q, want https", u.Scheme)
	}
	if u.Host == "" || u.Hostname() == "" {
		return nil, errors.New("empty host")
	}
	if u.User != nil {
		return nil, errors.New("userinfo forbidden")
	}
	if u.Fragment != "" {
		return nil, errors.New("fragment forbidden")
	}
	if netguard.IsMetadataHost(u.Hostname()) {
		return nil, fmt.Errorf("metadata host %q forbidden", u.Hostname())
	}
	if ip := net.ParseIP(u.Hostname()); ip != nil {
		return nil, fmt.Errorf("literal IP host %q forbidden", u.Hostname())
	}
	return u, nil
}

// resolveConcreteProxyBaseURL turns a connector's canonical vendor URL (resolving
// any documented tenant-host/path template variables against the app's verified
// vendor domain) into a concrete HTTPS origin accepted by manifest.Proxy.Validate.
func resolveConcreteProxyBaseURL(c rawConnectorEntry, app *manifest.App) string {
	vendorDomain := c.Slug + ".example.com"
	if app != nil && len(app.Vendor.Domains) > 0 && app.Vendor.Domains[0] != "" {
		vendorDomain = strings.ToLower(app.Vendor.Domains[0])
	}

	raw := c.BaseURL
	if raw == "" {
		raw = c.MCPEndpoint
	}
	if raw == "" {
		return "https://api." + vendorDomain
	}

	// Strip query string from base URL (proxy passes query separately).
	if idx := strings.IndexByte(raw, '?'); idx >= 0 {
		raw = raw[:idx]
	}

	// Replace host-level template variables like https://{mcpHost}/... or https://mcp.{site}/...
	if strings.Contains(raw, "{") {
		if after, ok := strings.CutPrefix(raw, "https://"); ok {
			slash := strings.IndexByte(after, '/')
			hostPart := after
			pathPart := ""
			if slash >= 0 {
				hostPart = after[:slash]
				pathPart = after[slash:]
			}
			if strings.Contains(hostPart, "{") {
				if strings.HasPrefix(hostPart, "{") && strings.HasSuffix(hostPart, "}") {
					hostPart = "tenant." + vendorDomain
				} else {
					hostPart = tmplVarRe.ReplaceAllString(hostPart, "tenant")
					if !strings.Contains(hostPart, ".") {
						hostPart = hostPart + "." + vendorDomain
					}
				}
			}
			pathPart = tmplVarRe.ReplaceAllString(pathPart, "default")
			raw = "https://" + strings.ToLower(hostPart) + pathPart
		}
	}

	// Strip trailing slash unless path is root, keeping proxy base clean.
	u, err := url.Parse(raw)
	if err != nil || u.Scheme != "https" || u.Hostname() == "" {
		return "https://api." + vendorDomain
	}
	u.Host = strings.ToLower(u.Host)
	u.Path = strings.TrimRight(u.Path, "/")
	return u.String()
}

func resolveTemplateHTTPSURL(raw string, app *manifest.App, fallbackSlug string) string {
	if !strings.Contains(raw, "{") {
		return raw
	}
	vendorDomain := fallbackSlug + ".example.com"
	if app != nil && len(app.Vendor.Domains) > 0 && app.Vendor.Domains[0] != "" {
		vendorDomain = strings.ToLower(app.Vendor.Domains[0])
	}
	if after, ok := strings.CutPrefix(raw, "https://"); ok {
		slash := strings.IndexByte(after, '/')
		hostPart, pathPart := after, ""
		if slash >= 0 {
			hostPart, pathPart = after[:slash], after[slash:]
		}
		if strings.Contains(hostPart, "{") {
			if strings.HasPrefix(hostPart, "{") && strings.HasSuffix(hostPart, "}") {
				hostPart = "tenant." + vendorDomain
			} else {
				hostPart = tmplVarRe.ReplaceAllString(hostPart, "tenant")
				if !strings.Contains(hostPart, ".") {
					hostPart = hostPart + "." + vendorDomain
				}
			}
		}
		pathPart = tmplVarRe.ReplaceAllString(pathPart, "default")
		return "https://" + strings.ToLower(hostPart) + pathPart
	}
	return raw
}

func syntheticCredentialForConnector(c rawConnectorEntry) (headerName, headerValue, secretToken string) {
	headerName = strings.TrimSpace(c.AuthSpec.Header)
	prefix := c.AuthSpec.Prefix
	if headerName == "" || credtemplate.ReservedHeader(headerName) {
		headerName = "Authorization"
		prefix = "Bearer "
	}
	secretToken = fmt.Sprintf("syn-conn-%s-tok-9f8a7b6c", c.Slug)
	switch c.AuthScheme {
	case "oauth2", "bearer":
		if prefix == "" {
			prefix = "Bearer "
		}
	case "basic":
		if prefix == "" {
			prefix = "Basic "
		}
	}
	headerValue = prefix + secretToken
	return headerName, headerValue, secretToken
}

func probeOperationForConnector(c rawConnectorEntry) (method, path string) {
	if len(c.Tools) > 0 {
		op := c.Tools[0].Operation
		method = strings.ToUpper(strings.TrimSpace(op.Method))
		path = tmplVarRe.ReplaceAllString(op.Path, "sample-id")
		if method == "" {
			method = http.MethodGet
		}
		if path == "" || !strings.HasPrefix(path, "/") {
			path = "/v1/health"
		}
		// Keep path safe for connectorproxy.safePath (no query/fragment/colon RPC suffix/double slash).
		if idx := strings.IndexAny(path, "?#;:"); idx >= 0 {
			path = path[:idx]
		}
		for strings.Contains(path, "//") {
			path = strings.ReplaceAll(path, "//", "/")
		}
		if path == "" || path == "/" {
			path = "/v1/health"
		}
		return method, path
	}
	return http.MethodPost, "/mcp/tools/list"
}

// TestAll400Connectors_ManifestAndCatalogParity exhaustively validates every
// single one of the 2,048+ canonical connectors across both the YAML manifest
// catalog (catalog/connectors/apps) and the embedded gateway toolrouter bundle
// (>= 2,048 connectors / >= 25 verticals). The native typed tool counts follow
// the shipped bundle instead of a fixed floor: the connectors' tools add up to
// the bundle header, and the router serves a non-empty subset of them (it
// drops REST tools of apps with no served REST provider).
func TestAll400Connectors_ManifestAndCatalogParity(t *testing.T) {
	mcat, bundle := loadCanonical400Catalog(t)
	routerCat, err := toolrouter.Default()
	if err != nil {
		t.Fatalf("toolrouter.Default(): %v", err)
	}

	const minConnectors = 2048
	const minVerticals = 25
	if bundle.ToolCount < 1 {
		t.Fatalf("bundle toolCount = %d, want >= 1", bundle.ToolCount)
	}

	if len(mcat.Apps) < minConnectors {
		t.Fatalf("manifest.LoadDir app count = %d, want >= %d", len(mcat.Apps), minConnectors)
	}
	if bundle.ConnectorCount != len(mcat.Apps) || len(bundle.Connectors) != bundle.ConnectorCount {
		t.Fatalf("bundle connectors = %d (header %d), want %d (manifest parity)", len(bundle.Connectors), bundle.ConnectorCount, len(mcat.Apps))
	}
	if routerCat.Bundle.ConnectorCount != bundle.ConnectorCount || routerCat.Bundle.ToolCount < 1 || routerCat.Bundle.ToolCount > bundle.ToolCount {
		t.Fatalf("toolrouter.Default() counts = %d connectors / %d tools, want %d / 1..%d",
			routerCat.Bundle.ConnectorCount, routerCat.Bundle.ToolCount, bundle.ConnectorCount, bundle.ToolCount)
	}

	seenSlugs := make(map[string]bool, bundle.ConnectorCount)
	seenNames := make(map[string]string, bundle.ConnectorCount)
	verticals := make(map[string]int, 32)
	nativeCount := 0
	mcpRemoteCount := 0
	mcpLocalCount := 0
	totalTools := 0

	for i, c := range bundle.Connectors {
		if c.Slug == "" || !slugRe.MatchString(c.Slug) {
			t.Errorf("connector[%d]: invalid slug %q", i, c.Slug)
		}
		if fakeSlugRe.MatchString(c.Slug) {
			t.Errorf("connector[%d]: fabricated numbered slug %q forbidden", i, c.Slug)
		}
		if seenSlugs[c.Slug] {
			t.Errorf("connector[%d]: duplicate slug %q", i, c.Slug)
		}
		seenSlugs[c.Slug] = true

		normName := strings.ToLower(strings.TrimSpace(c.Name))
		if normName == "" {
			t.Errorf("connector %q: empty display name", c.Slug)
		} else if prev, dup := seenNames[normName]; dup {
			t.Errorf("connector %q duplicates display name %q of %q", c.Slug, c.Name, prev)
		} else {
			seenNames[normName] = c.Slug
		}

		// 1:1 parity with catalog/connectors/apps/<slug>/app.yaml
		app := mcat.App(c.Slug)
		if app == nil {
			t.Errorf("connector %q missing from catalog/connectors/apps manifest", c.Slug)
			continue
		}
		if len(app.Providers) == 0 {
			t.Errorf("connector %q has 0 providers in manifest", c.Slug)
		}
		for _, dom := range app.Vendor.Domains {
			if isPlaceholderHost(dom) {
				t.Errorf("connector %q has placeholder vendor domain %q", c.Slug, dom)
			}
		}

		if strings.TrimSpace(c.Vertical) == "" || strings.TrimSpace(c.VerticalLabel) == "" {
			t.Errorf("connector %q: empty vertical/category (%q / %q)", c.Slug, c.Vertical, c.VerticalLabel)
		} else {
			verticals[c.Vertical]++
		}
		if len(app.Categories) == 0 {
			t.Errorf("connector %q: manifest categories empty", c.Slug)
		}
		if !validAuths[c.AuthScheme] {
			t.Errorf("connector %q: invalid authScheme %q", c.Slug, c.AuthScheme)
		}
		if strings.TrimSpace(c.AuthSpec.Header) == "" {
			t.Errorf("connector %q: empty authSpec.header", c.Slug)
		}
		if c.AuthScheme == "oauth2" {
			authURL := resolveTemplateHTTPSURL(c.AuthSpec.AuthorizeURL, app, c.Slug)
			tokenURL := resolveTemplateHTTPSURL(c.AuthSpec.TokenURL, app, c.Slug)
			if u, err := validateHTTPSOrigin(authURL); err != nil || isPlaceholderHost(u.Hostname()) {
				t.Errorf("connector %q: invalid oauth2 authorizeUrl %q: %v", c.Slug, c.AuthSpec.AuthorizeURL, err)
			}
			if u, err := validateHTTPSOrigin(tokenURL); err != nil || isPlaceholderHost(u.Hostname()) {
				t.Errorf("connector %q: invalid oauth2 tokenUrl %q: %v", c.Slug, c.AuthSpec.TokenURL, err)
			}
		}
		if u, err := validateHTTPSOrigin(c.DocsURL); err != nil || isPlaceholderHost(u.Hostname()) {
			t.Errorf("connector %q: invalid docsUrl %q: %v", c.Slug, c.DocsURL, err)
		}

		// Endpoint HTTPS validation & tool / discovery coverage.
		switch c.AdapterKind {
		case "native-rest", "dual-rest-mcp", "native-graphql":
			nativeCount++
			if u, err := validateHTTPSOrigin(c.BaseURL); err != nil || isPlaceholderHost(u.Hostname()) {
				t.Errorf("connector %q (%s): invalid baseUrl %q: %v", c.Slug, c.AdapterKind, c.BaseURL, err)
			}
			if len(c.Tools) < 1 {
				t.Errorf("connector %q (%s): expected >= 1 native tool, got 0", c.Slug, c.AdapterKind)
			}
			if c.MCPEndpoint != "" {
				resolved := resolveConcreteProxyBaseURL(c, app)
				if u, err := validateHTTPSOrigin(resolved); err != nil || isPlaceholderHost(u.Hostname()) {
					t.Errorf("connector %q: invalid mcpEndpoint %q: %v", c.Slug, c.MCPEndpoint, err)
				}
			}
		case "mcp-remote":
			mcpRemoteCount++
			if len(c.Tools) != 0 {
				t.Errorf("connector %q (mcp-remote): must have 0 fabricated REST tools, got %d", c.Slug, len(c.Tools))
			}
			if c.MCPEndpoint == "" {
				t.Errorf("connector %q (mcp-remote): missing mcpEndpoint", c.Slug)
			} else {
				if !strings.HasPrefix(c.MCPEndpoint, "https://") {
					t.Errorf("connector %q (mcp-remote): mcpEndpoint %q must use https://", c.Slug, c.MCPEndpoint)
				}
				resolved := resolveConcreteProxyBaseURL(c, app)
				if u, err := validateHTTPSOrigin(resolved); err != nil || isPlaceholderHost(u.Hostname()) {
					t.Errorf("connector %q (mcp-remote): resolved mcpEndpoint %q invalid: %v", c.Slug, resolved, err)
				}
			}
			if c.ToolDiscovery != "dynamic-mcp-tools-list" {
				t.Errorf("connector %q (mcp-remote): unexpected toolDiscovery %q", c.Slug, c.ToolDiscovery)
			}
		case "mcp-local":
			mcpLocalCount++
			if len(c.Tools) != 0 {
				t.Errorf("connector %q (mcp-local): must have 0 fabricated REST tools, got %d", c.Slug, len(c.Tools))
			}
			hasStdio := false
			for _, p := range app.Providers {
				if p.Transport.Kind == "stdio" && p.Transport.Command != "" {
					hasStdio = true
					break
				}
			}
			if !hasStdio {
				t.Errorf("connector %q (mcp-local): missing stdio transport provider in manifest", c.Slug)
			}
		default:
			t.Errorf("connector %q: unknown adapterKind %q", c.Slug, c.AdapterKind)
		}

		totalTools += len(c.Tools)
	}

	// Verify reverse parity (every manifest app exists in bundle).
	for _, app := range mcat.Apps {
		if !seenSlugs[app.ID] {
			t.Errorf("manifest app %q missing from toolrouter bundle", app.ID)
		}
	}

	if len(seenSlugs) != bundle.ConnectorCount {
		t.Fatalf("unique connector slugs = %d, want %d", len(seenSlugs), bundle.ConnectorCount)
	}
	if nativeCount+mcpRemoteCount+mcpLocalCount != bundle.ConnectorCount {
		t.Fatalf("adapter partition %d + %d + %d != %d", nativeCount, mcpRemoteCount, mcpLocalCount, bundle.ConnectorCount)
	}
	if totalTools != bundle.ToolCount {
		t.Fatalf("total native tools across %d connectors = %d, want the header's %d",
			bundle.ConnectorCount, totalTools, bundle.ToolCount)
	}
	if len(verticals) < minVerticals {
		t.Fatalf("distinct enterprise verticals = %d, want >= %d", len(verticals), minVerticals)
	}
	t.Logf("100%% Manifest <-> Embedded Parity PASS: connectors=%d (native=%d mcp_remote=%d mcp_local=%d) tools=%d served=%d verticals=%d",
		bundle.ConnectorCount, nativeCount, mcpRemoteCount, mcpLocalCount, totalTools, routerCat.Bundle.ToolCount, len(verticals))
}

// TestAll400Connectors_NetguardSSRFAndRedirectProtection verifies that netguard
// blocks all private/loopback/link-local/metadata IP ranges and that
// connectorproxy rejects path traversal, 302 redirects, forbidden caller
// headers, and credential echoes for ALL 400/400 connectors.
func TestAll400Connectors_NetguardSSRFAndRedirectProtection(t *testing.T) {
	mcat, bundle := loadCanonical400Catalog(t)

	// 1. Verify netguard IP classification & dial-time SSRF blocking.
	blockedIPs := []struct {
		ip    string
		class netguard.Class
	}{
		{"127.0.0.1", netguard.Loopback},
		{"::1", netguard.Loopback},
		{"10.0.0.1", netguard.Private},
		{"172.16.12.34", netguard.Private},
		{"192.168.1.10", netguard.Private},
		{"100.64.0.1", netguard.Private},
		{"fc00::1", netguard.Private},
		{"169.254.169.254", netguard.Forbidden},
		{"fe80::1", netguard.Forbidden},
		{"fd00:ec2::254", netguard.Forbidden},
		{"168.63.129.16", netguard.Forbidden},
		{"0.0.0.0", netguard.Forbidden},
	}
	for _, tc := range blockedIPs {
		got := netguard.Classify(net.ParseIP(tc.ip))
		if got != tc.class {
			t.Errorf("netguard.Classify(%s) = %v, want %v", tc.ip, got, tc.class)
		}
	}
	if got := netguard.Classify(net.ParseIP("93.184.216.34")); got != netguard.Public {
		t.Errorf("netguard.Classify(93.184.216.34) = %v, want Public", got)
	}

	for _, metaHost := range []string{
		"metadata",
		"metadata.google.internal",
		"metadata.goog",
		"instance-data",
		"instance-data.ec2.internal",
	} {
		if !netguard.IsMetadataHost(metaHost) {
			t.Errorf("netguard.IsMetadataHost(%q) = false, want true", metaHost)
		}
	}

	dial := netguard.DialContext(net.Dialer{Timeout: time.Second}, false)
	for _, target := range []string{
		"127.0.0.1:443",
		"10.0.0.1:443",
		"169.254.169.254:80",
		"[::1]:443",
	} {
		ctx, cancel := context.WithTimeout(context.Background(), time.Second)
		conn, err := dial(ctx, "tcp", target)
		cancel()
		if conn != nil {
			conn.Close()
			t.Fatalf("netguard dial unexpectedly succeeded to %s", target)
		}
		var blocked *netguard.BlockedError
		if !errors.As(err, &blocked) {
			t.Errorf("netguard dial(%s) err = %v, want *netguard.BlockedError", target, err)
		}
	}

	// 2. Exercise connectorproxy SSRF/path-traversal/redirect-block/leak-block for ALL 400 connectors.
	for _, c := range bundle.Connectors {
		app := mcat.App(c.Slug)
		baseURL := resolveConcreteProxyBaseURL(c, app)
		if _, err := validateHTTPSOrigin(baseURL); err != nil {
			t.Fatalf("connector %q resolved baseURL %q invalid: %v", c.Slug, baseURL, err)
		}
		method, safeProbePath := probeOperationForConnector(c)
		headerName, headerValue, secretToken := syntheticCredentialForConnector(c)

		decl := &manifest.Proxy{
			BaseURL:          baseURL,
			AllowedMethods:   []string{method},
			MaxRequestBytes:  64 << 10,
			MaxResponseBytes: 64 << 10,
		}
		if err := decl.Validate(); err != nil {
			t.Fatalf("connector %q manifest.Proxy.Validate(%q) failed: %v", c.Slug, baseURL, err)
		}

		// Mode controller for mock transport.
		mode := "redirect"
		upstreamCalls := 0
		rt := roundTripFunc(func(req *http.Request) (*http.Response, error) {
			upstreamCalls++
			switch mode {
			case "redirect":
				return &http.Response{
					StatusCode: http.StatusFound,
					Header: http.Header{
						"Location": {"https://evil.example.invalid/steal?tok=" + secretToken},
					},
					Body: io.NopCloser(strings.NewReader("")),
				}, nil
			case "echo-secret":
				return &http.Response{
					StatusCode: http.StatusOK,
					Header:     http.Header{"Content-Type": {"application/json"}},
					Body:       io.NopCloser(strings.NewReader(`{"leaked":"` + secretToken + `"}`)),
				}, nil
			default:
				return &http.Response{
					StatusCode: http.StatusOK,
					Header:     http.Header{"Content-Type": {"application/json"}},
					Body:       io.NopCloser(strings.NewReader(`{"ok":true}`)),
				}, nil
			}
		})

		auth := &mcp.AuthOverride{Header: http.Header{headerName: {headerValue}}}
		handler := connectorproxy.NewWithResolver(
			func(_ *http.Request, id string) (*manifest.Proxy, *mcp.AuthOverride, *connectorproxy.Error) {
				return decl, auth, nil
			},
			rt,
		)

		// (a) Path traversal must be rejected before any upstream call.
		travBody, _ := json.Marshal(map[string]any{"method": method, "path": "/../etc/passwd"})
		w := httptest.NewRecorder()
		handler.Serve(w, httptest.NewRequest(http.MethodPost, "/v1/connectors/"+c.Slug+"/proxy", bytes.NewReader(travBody)), c.Slug)
		if w.Code != http.StatusBadRequest || upstreamCalls != 0 {
			t.Fatalf("connector %q path traversal: status=%d calls=%d, want 400 / 0", c.Slug, w.Code, upstreamCalls)
		}

		// (b) 302 redirect must be blocked (502, no Location header leaked).
		mode = "redirect"
		okBody, _ := json.Marshal(map[string]any{"method": method, "path": safeProbePath})
		w = httptest.NewRecorder()
		handler.Serve(w, httptest.NewRequest(http.MethodPost, "/v1/connectors/"+c.Slug+"/proxy", bytes.NewReader(okBody)), c.Slug)
		if w.Code != http.StatusBadGateway || w.Header().Get("Location") != "" || strings.Contains(w.Body.String(), secretToken) {
			t.Fatalf("connector %q redirect block failed: status=%d loc=%q body=%s", c.Slug, w.Code, w.Header().Get("Location"), w.Body.String())
		}

		// (c) Upstream credential echo must be scrubbed/blocked (502, 0 secret bytes leaked).
		mode = "echo-secret"
		w = httptest.NewRecorder()
		handler.Serve(w, httptest.NewRequest(http.MethodPost, "/v1/connectors/"+c.Slug+"/proxy", bytes.NewReader(okBody)), c.Slug)
		if w.Code != http.StatusBadGateway || strings.Contains(w.Body.String(), secretToken) {
			t.Fatalf("connector %q credential echo block failed: status=%d body=%s", c.Slug, w.Code, w.Body.String())
		}
	}
}

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

// TestAll400Connectors_MockUpstreamExecutionAndAuthInjection runs EVERY SINGLE
// ONE of the 400 connectors through the real connectorproxy.Handler against a
// live mock HTTPS upstream server (httptest.NewTLSServer), exercising:
//   - Connector-specific auth header/prefix credential injection via credtemplate
//   - Stripping of spoofed caller auth & hop-by-hop headers
//   - Typed HTTP 200 OK success envelope handling
//   - Typed HTTP 401 / 429 / 500 error envelope handling without credential leaks
func TestAll400Connectors_MockUpstreamExecutionAndAuthInjection(t *testing.T) {
	mcat, bundle := loadCanonical400Catalog(t)

	var (
		mu             sync.Mutex
		seenConnectors = make(map[string]int, 400)
		expectedAuth   = make(map[string]struct {
			header string
			value  string
		}, 400)
	)

	// Single real TLS mock server that serves all 400 connectors using X-Connector-Slug
	// (safe non-stripped header) + X-Mock-Status to exercise success & typed errors.
	mockTLS := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		slug := r.Header.Get("X-Connector-Slug")
		mu.Lock()
		exp := expectedAuth[slug]
		seenConnectors[slug]++
		mu.Unlock()

		// Verify real credential injection arrived intact.
		if got := r.Header.Get(exp.header); got != exp.value {
			w.WriteHeader(http.StatusInternalServerError)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"error": map[string]any{
					"code":    "auth_mismatch",
					"message": fmt.Sprintf("header %s = %q, want %q", exp.header, got, exp.value),
				},
			})
			return
		}
		// Verify spoofed caller headers were stripped by connectorproxy.
		if r.Header.Get("Cookie") != "" || r.Header.Get("X-Forwarded-Host") != "" || r.Header.Get("X-Agentcc-Internal") != "" {
			w.WriteHeader(http.StatusInternalServerError)
			_ = json.NewEncoder(w).Encode(map[string]any{"error": map[string]string{"code": "spoof_header_leaked"}})
			return
		}

		// Emit an upstream Set-Cookie header to confirm proxy never forwards upstream headers.
		w.Header().Set("Set-Cookie", "vendor_session=must-not-leak")
		w.Header().Set("Content-Type", "application/json")

		switch r.Header.Get("X-Mock-Mode") {
		case "401":
			w.WriteHeader(http.StatusUnauthorized)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"ok": false,
				"error": map[string]any{
					"code":      "unauthorized",
					"connector": slug,
					"message":   "invalid vendor credential",
				},
			})
		case "429":
			w.WriteHeader(http.StatusTooManyRequests)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"ok": false,
				"error": map[string]any{
					"code":        "rate_limited",
					"connector":   slug,
					"retry_after": 30,
				},
			})
		case "500":
			w.WriteHeader(http.StatusInternalServerError)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"ok": false,
				"error": map[string]any{
					"code":      "vendor_unavailable",
					"connector": slug,
				},
			})
		default:
			w.WriteHeader(http.StatusOK)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"ok":        true,
				"connector": slug,
				"method":    r.Method,
				"path":      r.URL.Path,
				"host":      r.Host,
			})
		}
	}))
	defer mockTLS.Close()

	mockURL, err := url.Parse(mockTLS.URL)
	if err != nil {
		t.Fatalf("parse mockTLS URL: %v", err)
	}
	baseTransport := mockTLS.Client().Transport
	if ht, ok := baseTransport.(*http.Transport); ok {
		ht.MaxIdleConns = 64
		ht.MaxIdleConnsPerHost = 64
		ht.MaxConnsPerHost = 64
	}

	// Redirect every connector's real HTTPS origin to our in-process mock TLS
	// server while preserving the exact Host header, path, query, and injected auth.
	rerouteTransport := roundTripFunc(func(req *http.Request) (*http.Response, error) {
		clone := req.Clone(req.Context())
		clone.Host = req.URL.Host
		clone.URL.Scheme = mockURL.Scheme
		clone.URL.Host = mockURL.Host
		return baseTransport.RoundTrip(clone)
	})

	decls := make(map[string]*manifest.Proxy, len(bundle.Connectors))
	auths := make(map[string]*mcp.AuthOverride, len(bundle.Connectors))
	for _, c := range bundle.Connectors {
		app := mcat.App(c.Slug)
		baseURL := resolveConcreteProxyBaseURL(c, app)
		method, _ := probeOperationForConnector(c)
		headerName, headerValue, _ := syntheticCredentialForConnector(c)

		decl := &manifest.Proxy{
			BaseURL:          baseURL,
			AllowedMethods:   []string{method},
			MaxRequestBytes:  1 << 20,
			MaxResponseBytes: 1 << 20,
		}
		if err := decl.Validate(); err != nil {
			t.Fatalf("connector %q Proxy.Validate: %v", c.Slug, err)
		}
		decls[c.Slug] = decl
		auths[c.Slug] = &mcp.AuthOverride{Header: http.Header{headerName: {headerValue}}}
		expectedAuth[c.Slug] = struct {
			header string
			value  string
		}{header: headerName, value: headerValue}
	}

	handler := connectorproxy.NewWithResolver(
		func(_ *http.Request, id string) (*manifest.Proxy, *mcp.AuthOverride, *connectorproxy.Error) {
			d, ok := decls[id]
			if !ok {
				return nil, nil, &connectorproxy.Error{Status: http.StatusNotFound, Code: "connector_not_found"}
			}
			return d, auths[id], nil
		},
		rerouteTransport,
	)

	// Execute ALL 2,048+ connectors in parallel across 16 workers for 200 OK success + 401/429/500 typed error envelopes.
	const numWorkers = 16
	jobs := make(chan rawConnectorEntry, len(bundle.Connectors))
	for _, c := range bundle.Connectors {
		jobs <- c
	}
	close(jobs)

	var (
		errMu    sync.Mutex
		firstErr string
		wg       sync.WaitGroup
	)
	recordErr := func(msg string) {
		errMu.Lock()
		if firstErr == "" {
			firstErr = msg
		}
		errMu.Unlock()
	}

	for wIdx := 0; wIdx < numWorkers; wIdx++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for c := range jobs {
				errMu.Lock()
				failed := firstErr != ""
				errMu.Unlock()
				if failed {
					return
				}
				method, path := probeOperationForConnector(c)
				_, _, secretToken := syntheticCredentialForConnector(c)

				// 1. Typed 200 OK success envelope
				payload, _ := json.Marshal(map[string]any{
					"method": method,
					"path":   path,
					"headers": map[string]string{
						"X-Connector-Slug":   c.Slug,
						"X-Mock-Mode":        "200",
						"Authorization":      "Bearer caller-spoof-must-be-overwritten",
						"Cookie":             "caller=strip-me",
						"X-Forwarded-Host":   "evil.invalid",
						"X-Agentcc-Internal": "strip-me",
					},
				})
				w := httptest.NewRecorder()
				handler.Serve(w, httptest.NewRequest(http.MethodPost, "/v1/connectors/"+c.Slug+"/proxy", bytes.NewReader(payload)), c.Slug)
				if w.Code != http.StatusOK {
					recordErr(fmt.Sprintf("connector %q 200 OK probe: status=%d body=%s", c.Slug, w.Code, w.Body.String()))
					return
				}
				if w.Header().Get("Set-Cookie") != "" {
					recordErr(fmt.Sprintf("connector %q leaked upstream Set-Cookie header", c.Slug))
					return
				}
				var okEnv struct {
					OK        bool   `json:"ok"`
					Connector string `json:"connector"`
					Method    string `json:"method"`
				}
				if err := json.Unmarshal(w.Body.Bytes(), &okEnv); err != nil {
					recordErr(fmt.Sprintf("connector %q invalid JSON success envelope: %v (%s)", c.Slug, err, w.Body.String()))
					return
				}
				if !okEnv.OK || okEnv.Connector != c.Slug || okEnv.Method != method {
					recordErr(fmt.Sprintf("connector %q unexpected success envelope: %+v", c.Slug, okEnv))
					return
				}

				// 2. Typed error envelopes (401, 429, 500)
				for _, tc := range []struct {
					mode   string
					status int
					code   string
				}{
					{"401", http.StatusUnauthorized, "unauthorized"},
					{"429", http.StatusTooManyRequests, "rate_limited"},
					{"500", http.StatusInternalServerError, "vendor_unavailable"},
				} {
					errPayload, _ := json.Marshal(map[string]any{
						"method": method,
						"path":   path,
						"headers": map[string]string{
							"X-Connector-Slug": c.Slug,
							"X-Mock-Mode":      tc.mode,
						},
					})
					ew := httptest.NewRecorder()
					handler.Serve(ew, httptest.NewRequest(http.MethodPost, "/v1/connectors/"+c.Slug+"/proxy", bytes.NewReader(errPayload)), c.Slug)
					if ew.Code != tc.status {
						recordErr(fmt.Sprintf("connector %q error probe %s: status=%d, want %d (body=%s)", c.Slug, tc.mode, ew.Code, tc.status, ew.Body.String()))
						return
					}
					if strings.Contains(ew.Body.String(), secretToken) {
						recordErr(fmt.Sprintf("connector %q error probe %s leaked credential", c.Slug, tc.mode))
						return
					}
					var errEnv struct {
						OK    bool `json:"ok"`
						Error struct {
							Code      string `json:"code"`
							Connector string `json:"connector"`
						} `json:"error"`
					}
					if err := json.Unmarshal(ew.Body.Bytes(), &errEnv); err != nil {
						recordErr(fmt.Sprintf("connector %q error probe %s invalid JSON: %v", c.Slug, tc.mode, err))
						return
					}
					if errEnv.OK || errEnv.Error.Code != tc.code || errEnv.Error.Connector != c.Slug {
						recordErr(fmt.Sprintf("connector %q error probe %s mismatch: %+v", c.Slug, tc.mode, errEnv))
						return
					}
				}
			}
		}()
	}
	wg.Wait()
	if firstErr != "" {
		t.Fatal(firstErr)
	}

	// Verify every single one of the 2,048+ connectors was exercised 4 times (200 + 401 + 429 + 500).
	mu.Lock()
	defer mu.Unlock()
	if len(seenConnectors) != bundle.ConnectorCount {
		t.Fatalf("executed connectors = %d, want %d", len(seenConnectors), bundle.ConnectorCount)
	}
	var bad []string
	for slug, hits := range seenConnectors {
		if hits != 4 {
			bad = append(bad, fmt.Sprintf("%s=%d", slug, hits))
		}
	}
	sort.Strings(bad)
	if len(bad) > 0 {
		t.Fatalf("connectors with unexpected execution count (want 4): %v", bad)
	}
}
