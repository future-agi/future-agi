// Package liveness verifies that connector catalog upstream hosts resolve in DNS,
// that vendor MCP HTTP endpoints do not answer 404/410, and that REST upstream
// OpenAPI/Discovery specs serve machine-readable documents matching their pinned SHA-256.
//
// It also provides FilterReachable to prune dead-host providers from a catalog
// deterministically rather than hiding them with hand-kept host lists.
package liveness

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
	"gopkg.in/yaml.v3"
)

// Failure reason codes reported by Check and VerifySpecDocument.
const (
	ReasonNXDOMAIN     = "HOST_NXDOMAIN"
	ReasonNoAddress    = "HOST_NO_ADDRESS"
	ReasonDNSError     = "HOST_DNS_ERROR"
	ReasonHTTPNotFound = "ENDPOINT_HTTP_404"
	ReasonHTTPError    = "ENDPOINT_HTTP_ERROR"
)

// Default probing parameters and committed dead-hosts schema.
const (
	DefaultTimeout     = 5 * time.Second
	DefaultConcurrency = 16
	DefaultRetries     = 1
	DeadHostsSchema    = "connector-dead-hosts/v1"
	maxSpecBodyBytes   = 32 << 20 // 32 MiB cap when verifying upstream spec docs
)

// DefaultResolverAddresses are the two public resolvers used for deterministic
// two-resolver consensus during audit --record.
var DefaultResolverAddresses = []string{"8.8.8.8:53", "1.1.1.1:53"}

// DNSResolver resolves a hostname to IP address strings. net.DefaultResolver
// satisfies this interface.
type DNSResolver interface {
	LookupHost(ctx context.Context, host string) ([]string, error)
}

// NewStaticDNSResolver constructs a Go DNS resolver pinned to a single UDP/TCP
// nameserver address (such as "8.8.8.8:53" or "1.1.1.1:53").
func NewStaticDNSResolver(serverAddr string) DNSResolver {
	return &net.Resolver{
		PreferGo: true,
		Dial: func(ctx context.Context, network, _ string) (net.Conn, error) {
			d := net.Dialer{Timeout: DefaultTimeout}
			return d.DialContext(ctx, network, serverAddr)
		},
	}
}

// DefaultPublicResolvers returns resolvers pinned to 8.8.8.8:53 and 1.1.1.1:53
// for two-resolver DNS dead-host agreement.
func DefaultPublicResolvers() []DNSResolver {
	out := make([]DNSResolver, len(DefaultResolverAddresses))
	for i, addr := range DefaultResolverAddresses {
		out[i] = NewStaticDNSResolver(addr)
	}
	return out
}

// HTTPDoer executes an HTTP request. *http.Client satisfies this interface.
type HTTPDoer interface {
	Do(req *http.Request) (*http.Response, error)
}

// Options configures Check. Zero values use safe defaults.
type Options struct {
	Resolver         DNSResolver
	Resolvers        []DNSResolver
	ResolverNames    []string
	HTTPClient       HTTPDoer
	Timeout          time.Duration
	Concurrency      int
	Retries          int
	ProbeHTTP        bool
	FailOnDNSError   bool
	FailOnHTTPError  bool
	SkipExampleHosts bool
	IncludeSunset    bool
}

// Target is one upstream host (and optional MCP HTTP URL) extracted from an
// active catalog provider.
type Target struct {
	AppID      string
	ProviderID string
	Kind       string
	Source     string // e.g. "transport.url", "tools.x-origin", "auth.credentialParts.hosts", "auth.verify.http.url"
	Host       string
	ProbeURL   string // set for static vendor_mcp HTTP transport.url endpoints
}

// ProviderKey returns "<appId>/<providerId>".
func (t Target) ProviderKey() string {
	return t.AppID + "/" + t.ProviderID
}

// Finding records a dead host or 404/410 endpoint for a provider target.
type Finding struct {
	AppID      string `json:"appId"`
	ProviderID string `json:"providerId"`
	Source     string `json:"source"`
	Host       string `json:"host"`
	URL        string `json:"url,omitempty"`
	Reason     string `json:"reason"`
	StatusCode int    `json:"statusCode,omitempty"`
	Detail     string `json:"detail"`
}

// ProviderKey returns "<appId>/<providerId>".
func (f Finding) ProviderKey() string {
	return f.AppID + "/" + f.ProviderID
}

func (f Finding) String() string {
	if f.URL != "" {
		return fmt.Sprintf("%s/%s (%s %s): %s: %s", f.AppID, f.ProviderID, f.Source, f.URL, f.Reason, f.Detail)
	}
	return fmt.Sprintf("%s/%s (%s %s): %s: %s", f.AppID, f.ProviderID, f.Source, f.Host, f.Reason, f.Detail)
}

// Report summarizes a liveness check across a catalog.
type Report struct {
	CheckedHosts     int                  `json:"checkedHosts"`
	CheckedEndpoints int                  `json:"checkedEndpoints"`
	Findings         []Finding            `json:"findings"`
	DeadProviders    map[string][]Finding `json:"-"`
}

// Err returns a joined error describing every finding, or nil when clean.
func (r *Report) Err() error {
	if r == nil || len(r.Findings) == 0 {
		return nil
	}
	errs := make([]error, len(r.Findings))
	for i, f := range r.Findings {
		errs[i] = errors.New(f.String())
	}
	return errors.Join(errs...)
}

// ExtractTargets collects every static, probeable upstream host from active
// (non-sunset, non-test) providers in cat. Templated authorities (e.g.
// {connectorsHost}, {subdomain}.vendor.com) and local/reserved test domains
// (.localhost, .test, .invalid) are skipped.
func ExtractTargets(cat *manifest.Catalog, skipExampleHosts bool) []Target {
	return ExtractTargetsForAudit(cat, skipExampleHosts, false)
}

// ExtractTargetsForAudit collects static, probeable upstream targets from cat.
// Test-only records are always skipped; sunset records are included only when
// includeSunset is true.
func ExtractTargetsForAudit(cat *manifest.Catalog, skipExampleHosts, includeSunset bool) []Target {
	if cat == nil {
		return nil
	}
	var out []Target
	for _, app := range cat.Apps {
		if app.Lifecycle.Status == manifest.StatusTest || (!includeSunset && app.Lifecycle.Status == "sunset") {
			continue
		}
		for _, p := range app.Providers {
			if p.Lifecycle.Status == manifest.StatusTest || (!includeSunset && p.Lifecycle.Status == "sunset") {
				continue
			}
			out = append(out, extractProviderTargets(app.ID, p, skipExampleHosts)...)
		}
	}
	slices.SortFunc(out, func(a, b Target) int {
		if c := strings.Compare(a.AppID, b.AppID); c != 0 {
			return c
		}
		if c := strings.Compare(a.ProviderID, b.ProviderID); c != 0 {
			return c
		}
		if c := strings.Compare(a.Host, b.Host); c != 0 {
			return c
		}
		if c := strings.Compare(a.Source, b.Source); c != 0 {
			return c
		}
		return strings.Compare(a.ProbeURL, b.ProbeURL)
	})
	return out
}

func extractProviderTargets(appID string, p *manifest.Provider, skipExampleHosts bool) []Target {
	type dedupKey struct {
		host     string
		source   string
		probeURL string
	}
	seen := map[dedupKey]bool{}
	var out []Target
	add := func(host, source, probeURL string) {
		host = normalizeHost(host)
		if host == "" || isReservedLocalHost(host, skipExampleHosts) {
			return
		}
		k := dedupKey{host: host, source: source, probeURL: probeURL}
		if seen[k] {
			return
		}
		seen[k] = true
		out = append(out, Target{
			AppID:      appID,
			ProviderID: p.ID,
			Kind:       p.Kind,
			Source:     source,
			Host:       host,
			ProbeURL:   probeURL,
		})
	}

	// 1. vendor_mcp static HTTP transport.url (also eligible for HTTP liveness probe).
	if p.Transport.Kind == "http" && p.Transport.URL != "" {
		if host, staticURL := parseStaticHTTPTarget(p.Transport.URL); host != "" {
			probeURL := ""
			if p.Kind == manifest.KindVendorMCP && staticURL != "" {
				probeURL = staticURL
			}
			add(host, "transport.url", probeURL)
		}
	}

	// 2. REST provider tool x-origin hosts and exact host_selector hosts.
	if p.Kind == manifest.KindREST {
		hasHostSelector := false
		for _, part := range p.Auth.CredentialParts {
			if part.Kind != "host_selector" {
				continue
			}
			hasHostSelector = true
			if part.HostMatch == "exact" {
				for _, h := range part.Hosts {
					add(h, "auth.credentialParts.hosts", "")
				}
			}
		}
		if !hasHostSelector {
			for _, tool := range p.AllTools() {
				if len(tool.InputSchema) == 0 {
					continue
				}
				var root struct {
					Origin string `json:"x-origin"`
				}
				if json.Unmarshal(tool.InputSchema, &root) == nil && root.Origin != "" {
					if host, _ := parseStaticHTTPTarget(root.Origin); host != "" {
						add(host, "tools.x-origin", "")
					}
				}
			}
		}
	}

	// 3. Static auth.verify.http.url host.
	if p.Auth.Verify != nil && p.Auth.Verify.HTTP != nil && p.Auth.Verify.HTTP.URL != "" {
		if host, _ := parseStaticHTTPTarget(p.Auth.Verify.HTTP.URL); host != "" {
			add(host, "auth.verify.http.url", "")
		}
	}

	return out
}

// parseStaticHTTPTarget extracts a static hostname from an HTTP(S) URL or URL template.
// It returns ("", "") when the host portion contains template braces ({var}).
// staticURL is non-empty only when the entire URL has no template braces.
func parseStaticHTTPTarget(raw string) (host string, staticURL string) {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return "", ""
	}
	// Strip scheme and inspect raw authority before url.Parse so braces in authority are caught reliably.
	lower := strings.ToLower(raw)
	var rest string
	switch {
	case strings.HasPrefix(lower, "https://"):
		rest = raw[len("https://"):]
	case strings.HasPrefix(lower, "http://"):
		rest = raw[len("http://"):]
	default:
		return "", ""
	}
	authority := rest
	if idx := strings.IndexAny(rest, "/?#"); idx >= 0 {
		authority = rest[:idx]
	}
	if strings.ContainsAny(authority, "{}") {
		return "", ""
	}
	if at := strings.LastIndex(authority, "@"); at >= 0 {
		authority = authority[at+1:]
	}
	// Strip port if present (ignoring IPv6 brackets cleanly).
	h := authority
	if parsedHost, _, err := net.SplitHostPort(authority); err == nil {
		h = parsedHost
	}
	h = normalizeHost(h)
	if h == "" {
		return "", ""
	}
	if !strings.ContainsAny(raw, "{}") {
		if u, err := url.Parse(raw); err == nil && u.Hostname() != "" {
			staticURL = u.String()
		}
	}
	return h, staticURL
}

func normalizeHost(h string) string {
	h = strings.ToLower(strings.TrimSpace(strings.TrimSuffix(h, ".")))
	if h == "" || strings.ContainsAny(h, "{} /\\") {
		return ""
	}
	return h
}

func isReservedLocalHost(host string, skipExample bool) bool {
	if host == "localhost" || strings.HasSuffix(host, ".localhost") ||
		strings.HasSuffix(host, ".test") || strings.HasSuffix(host, ".invalid") {
		return true
	}
	if skipExample {
		if host == "example" || host == "example.com" || host == "example.org" || host == "example.net" ||
			strings.HasSuffix(host, ".example") || strings.HasSuffix(host, ".example.com") ||
			strings.HasSuffix(host, ".example.org") || strings.HasSuffix(host, ".example.net") {
			return true
		}
	}
	return false
}

type dnsOutcome struct {
	reason string
	detail string
}

type httpOutcome struct {
	reason     string
	statusCode int
	detail     string
}

// Check runs DNS resolution (and optional HTTP MCP endpoint probing) against
// every unique upstream host in cat using bounded concurrency.
func Check(ctx context.Context, cat *manifest.Catalog, opts Options) (*Report, error) {
	resolvers := opts.Resolvers
	if len(resolvers) == 0 {
		r := opts.Resolver
		if r == nil {
			r = net.DefaultResolver
		}
		resolvers = []DNSResolver{r}
	}
	if opts.Timeout <= 0 {
		opts.Timeout = DefaultTimeout
	}
	if opts.Concurrency <= 0 {
		opts.Concurrency = DefaultConcurrency
	}
	if opts.Retries < 0 {
		opts.Retries = 0
	}
	if opts.ProbeHTTP && opts.HTTPClient == nil {
		opts.HTTPClient = &http.Client{
			Timeout: opts.Timeout,
			CheckRedirect: func(req *http.Request, via []*http.Request) error {
				if len(via) >= 5 {
					return errors.New("too many redirects")
				}
				return nil
			},
		}
	}

	targets := ExtractTargetsForAudit(cat, opts.SkipExampleHosts, opts.IncludeSunset)
	uniqueHosts := make([]string, 0, len(targets))
	seenHosts := map[string]bool{}
	for _, t := range targets {
		if !seenHosts[t.Host] {
			seenHosts[t.Host] = true
			uniqueHosts = append(uniqueHosts, t.Host)
		}
	}

	// Phase 1: resolve every unique host concurrently.
	dnsResults := make(map[string]dnsOutcome, len(uniqueHosts))
	var dnsMu sync.Mutex
	sem := make(chan struct{}, opts.Concurrency)
	var wg sync.WaitGroup
	for _, host := range uniqueHosts {
		wg.Add(1)
		sem <- struct{}{}
		go func(h string) {
			defer wg.Done()
			defer func() { <-sem }()
			outcome := lookupConsensus(ctx, resolvers, opts.ResolverNames, h, opts.Timeout, opts.Retries)
			dnsMu.Lock()
			dnsResults[h] = outcome
			dnsMu.Unlock()
		}(host)
	}
	wg.Wait()

	// Phase 2: optionally probe unique resolvable vendor_mcp HTTP URLs.
	httpResults := map[string]httpOutcome{}
	checkedEndpoints := 0
	if opts.ProbeHTTP {
		var probeURLs []string
		seenURLs := map[string]bool{}
		for _, t := range targets {
			if t.ProbeURL == "" || seenURLs[t.ProbeURL] {
				continue
			}
			// Do not HTTP-probe hosts that already failed DNS.
			if dnsResults[t.Host].reason != "" {
				continue
			}
			seenURLs[t.ProbeURL] = true
			probeURLs = append(probeURLs, t.ProbeURL)
		}
		checkedEndpoints = len(probeURLs)
		var httpMu sync.Mutex
		for _, rawURL := range probeURLs {
			wg.Add(1)
			sem <- struct{}{}
			go func(u string) {
				defer wg.Done()
				defer func() { <-sem }()
				outcome := probeMCPEndpoint(ctx, opts.HTTPClient, u, opts.Timeout)
				httpMu.Lock()
				httpResults[u] = outcome
				httpMu.Unlock()
			}(rawURL)
		}
		wg.Wait()
	}

	report := &Report{
		CheckedHosts:     len(uniqueHosts),
		CheckedEndpoints: checkedEndpoints,
		DeadProviders:    map[string][]Finding{},
	}

	for _, t := range targets {
		dnsRes := dnsResults[t.Host]
		if dnsRes.reason != "" {
			if dnsRes.reason == ReasonDNSError && !opts.FailOnDNSError {
				continue
			}
			f := Finding{
				AppID:      t.AppID,
				ProviderID: t.ProviderID,
				Source:     t.Source,
				Host:       t.Host,
				URL:        t.ProbeURL,
				Reason:     dnsRes.reason,
				Detail:     dnsRes.detail,
			}
			report.Findings = append(report.Findings, f)
			report.DeadProviders[t.ProviderKey()] = append(report.DeadProviders[t.ProviderKey()], f)
			continue
		}
		if opts.ProbeHTTP && t.ProbeURL != "" {
			httpRes := httpResults[t.ProbeURL]
			if httpRes.reason != "" {
				if httpRes.reason == ReasonHTTPError && !opts.FailOnHTTPError {
					continue
				}
				f := Finding{
					AppID:      t.AppID,
					ProviderID: t.ProviderID,
					Source:     t.Source,
					Host:       t.Host,
					URL:        t.ProbeURL,
					Reason:     httpRes.reason,
					StatusCode: httpRes.statusCode,
					Detail:     httpRes.detail,
				}
				report.Findings = append(report.Findings, f)
				report.DeadProviders[t.ProviderKey()] = append(report.DeadProviders[t.ProviderKey()], f)
			}
		}
	}

	return report, nil
}

func lookupConsensus(ctx context.Context, resolvers []DNSResolver, names []string, host string, timeout time.Duration, retries int) dnsOutcome {
	if len(resolvers) == 1 {
		return lookupWithRetry(ctx, resolvers[0], host, timeout, retries)
	}
	outcomes := make([]dnsOutcome, len(resolvers))
	var wg sync.WaitGroup
	for i, r := range resolvers {
		wg.Add(1)
		go func(idx int, res DNSResolver) {
			defer wg.Done()
			outcomes[idx] = lookupWithRetry(ctx, res, host, timeout, retries)
		}(i, r)
	}
	wg.Wait()

	definitive := 0
	hasNX := false
	var parts []string
	for i, o := range outcomes {
		if o.reason == "" {
			return dnsOutcome{}
		}
		label := fmt.Sprintf("resolver[%d]", i)
		if i < len(names) && names[i] != "" {
			label = names[i]
		}
		parts = append(parts, label+"="+o.reason)
		if o.reason == ReasonNXDOMAIN || o.reason == ReasonNoAddress {
			definitive++
			if o.reason == ReasonNXDOMAIN {
				hasNX = true
			}
		}
	}
	if definitive == len(resolvers) {
		reason := ReasonNoAddress
		if hasNX {
			reason = ReasonNXDOMAIN
		}
		return dnsOutcome{
			reason: reason,
			detail: fmt.Sprintf("%s agreed by %s", reason, strings.Join(parts, ", ")),
		}
	}
	return dnsOutcome{
		reason: ReasonDNSError,
		detail: fmt.Sprintf("resolvers did not agree on dead status (%s)", strings.Join(parts, ", ")),
	}
}

func lookupWithRetry(ctx context.Context, resolver DNSResolver, host string, timeout time.Duration, retries int) dnsOutcome {
	var lastErr error
	for attempt := 0; attempt <= retries; attempt++ {
		cctx, cancel := context.WithTimeout(ctx, timeout)
		addrs, err := resolver.LookupHost(cctx, host)
		cancel()
		if err == nil {
			if len(addrs) == 0 {
				return dnsOutcome{reason: ReasonNoAddress, detail: "DNS lookup returned no A/AAAA records"}
			}
			return dnsOutcome{}
		}
		lastErr = err
		if isDefinitiveDNSNotFound(err) {
			return classifyDNSError(err)
		}
		if ctx.Err() != nil {
			break
		}
	}
	return classifyDNSError(lastErr)
}

func isDefinitiveDNSNotFound(err error) bool {
	var dnsErr *net.DNSError
	if errors.As(err, &dnsErr) {
		return dnsErr.IsNotFound
	}
	return false
}

func classifyDNSError(err error) dnsOutcome {
	if err == nil {
		return dnsOutcome{}
	}
	var dnsErr *net.DNSError
	if errors.As(err, &dnsErr) {
		msg := strings.ToLower(dnsErr.Err)
		if dnsErr.IsNotFound {
			if strings.Contains(msg, "no answer") || strings.Contains(msg, "no address") || strings.Contains(msg, "nodata") {
				return dnsOutcome{reason: ReasonNoAddress, detail: dnsErr.Error()}
			}
			return dnsOutcome{reason: ReasonNXDOMAIN, detail: dnsErr.Error()}
		}
		return dnsOutcome{reason: ReasonDNSError, detail: dnsErr.Error()}
	}
	return dnsOutcome{reason: ReasonDNSError, detail: err.Error()}
}

// probeMCPEndpoint checks whether a vendor MCP HTTP endpoint answers 404/410.
// Live MCP endpoints commonly return 401/403 (auth required), 405 (POST required),
// 400/406/415 (JSON-RPC / Accept header required), or 2xx — all of which prove
// the endpoint exists. 404 and 410 indicate a dead/stale MCP route.
func probeMCPEndpoint(ctx context.Context, client HTTPDoer, rawURL string, timeout time.Duration) httpOutcome {
	// Try a minimal MCP POST probe first (Streamable HTTP MCP uses POST), falling back
	// to HEAD if needed; 404/410 on POST is cross-checked with GET so servers that only
	// serve SSE GET (returning 404 on POST) are not false-positived.
	code, err := doProbeRequest(ctx, client, http.MethodPost, rawURL, timeout)
	if err != nil {
		return httpOutcome{reason: ReasonHTTPError, detail: err.Error()}
	}
	if code == http.StatusNotFound || code == http.StatusGone {
		getCode, getErr := doProbeRequest(ctx, client, http.MethodGet, rawURL, timeout)
		if getErr == nil && getCode != http.StatusNotFound && getCode != http.StatusGone {
			return httpOutcome{}
		}
		return httpOutcome{
			reason:     ReasonHTTPNotFound,
			statusCode: code,
			detail:     fmt.Sprintf("HTTP %d %s on MCP endpoint", code, http.StatusText(code)),
		}
	}
	return httpOutcome{}
}

func doProbeRequest(ctx context.Context, client HTTPDoer, method, rawURL string, timeout time.Duration) (int, error) {
	cctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	var body io.Reader
	if method == http.MethodPost {
		body = strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"agentcc-catalog-liveness","version":"1.0"}}}`)
	}
	req, err := http.NewRequestWithContext(cctx, method, rawURL, body)
	if err != nil {
		return 0, err
	}
	req.Header.Set("User-Agent", "agentcc-catalog-liveness/1")
	if method == http.MethodPost {
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Accept", "application/json, text/event-stream")
	} else {
		req.Header.Set("Accept", "text/event-stream, application/json")
	}
	resp, err := client.Do(req)
	if err != nil {
		return 0, err
	}
	_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 4096))
	_ = resp.Body.Close()
	return resp.StatusCode, nil
}

// PruneSummary describes what FilterReachable removed from a catalog.
type PruneSummary struct {
	RemovedProviders []string // "<appId>/<providerId>"
	RemovedApps      []string // "<appId>"
	ComingSoonApps   []string // "<appId>" with zero surviving reachable providers
	UpdatedDefaults  map[string]string
}

// DeadHostsFile is the committed deterministic record of verified dead DNS
// hosts and dead HTTP 404/410 vendor MCP endpoints written by `audit --record`.
type DeadHostsFile struct {
	Schema    string    `json:"schema"`
	Resolvers []string  `json:"resolvers"`
	ProbeHTTP bool      `json:"probeHttp"`
	Hosts     []string  `json:"hosts"`
	Endpoints []string  `json:"endpoints"`
	Findings  []Finding `json:"findings"`
}

func isDefinitiveDeadFinding(f Finding) bool {
	switch f.Reason {
	case ReasonNXDOMAIN, ReasonNoAddress, ReasonHTTPNotFound:
		return true
	default:
		return false
	}
}

func canonicalDeadDetail(f Finding) string {
	if f.Reason == ReasonHTTPNotFound && f.StatusCode > 0 {
		return fmt.Sprintf("HTTP %d %s on MCP endpoint", f.StatusCode, http.StatusText(f.StatusCode))
	}
	if strings.Contains(f.Detail, "agreed by ") {
		return f.Detail
	}
	return f.Reason
}

// BuildDeadHostsFile converts a live liveness Report into a sorted,
// deterministic DeadHostsFile containing only definitive dead DNS and HTTP
// 404/410 findings.
func BuildDeadHostsFile(report *Report, resolvers []string, probeHTTP bool) *DeadHostsFile {
	df := &DeadHostsFile{
		Schema:    DeadHostsSchema,
		Resolvers: slices.Clone(resolvers),
		ProbeHTTP: probeHTTP,
		Hosts:     []string{},
		Endpoints: []string{},
		Findings:  []Finding{},
	}
	if df.Resolvers == nil {
		df.Resolvers = []string{}
	}
	if report == nil {
		return df
	}
	hostSet := map[string]bool{}
	endpointSet := map[string]bool{}
	seenFinding := map[string]bool{}
	for _, f := range report.Findings {
		if !isDefinitiveDeadFinding(f) {
			continue
		}
		f.Host = normalizeHost(f.Host)
		f.Detail = canonicalDeadDetail(f)
		key := strings.Join([]string{f.AppID, f.ProviderID, f.Source, f.Host, f.URL, f.Reason}, "|")
		if !seenFinding[key] {
			seenFinding[key] = true
			df.Findings = append(df.Findings, f)
		}
		if (f.Reason == ReasonNXDOMAIN || f.Reason == ReasonNoAddress) && f.Host != "" {
			hostSet[f.Host] = true
		}
		if f.Reason == ReasonHTTPNotFound && f.URL != "" {
			endpointSet[f.URL] = true
		}
	}
	for h := range hostSet {
		df.Hosts = append(df.Hosts, h)
	}
	for u := range endpointSet {
		df.Endpoints = append(df.Endpoints, u)
	}
	slices.Sort(df.Hosts)
	slices.Sort(df.Endpoints)
	sortFindings(df.Findings)
	return df
}

func sortFindings(findings []Finding) {
	slices.SortFunc(findings, func(a, b Finding) int {
		if c := strings.Compare(a.AppID, b.AppID); c != 0 {
			return c
		}
		if c := strings.Compare(a.ProviderID, b.ProviderID); c != 0 {
			return c
		}
		if c := strings.Compare(a.Source, b.Source); c != 0 {
			return c
		}
		if c := strings.Compare(a.Host, b.Host); c != 0 {
			return c
		}
		if c := strings.Compare(a.URL, b.URL); c != 0 {
			return c
		}
		return strings.Compare(a.Reason, b.Reason)
	})
}

// EncodeDeadHostsFile serializes df as deterministic formatted JSON with a trailing newline.
func EncodeDeadHostsFile(df *DeadHostsFile) ([]byte, error) {
	if df == nil {
		df = BuildDeadHostsFile(nil, nil, false)
	}
	data, err := json.MarshalIndent(df, "", "  ")
	if err != nil {
		return nil, err
	}
	return append(data, '\n'), nil
}

// ParseDeadHostsFile decodes and validates a committed dead-hosts.json document.
func ParseDeadHostsFile(data []byte) (*DeadHostsFile, error) {
	var df DeadHostsFile
	if err := json.Unmarshal(data, &df); err != nil {
		return nil, fmt.Errorf("parse dead-hosts: %w", err)
	}
	if df.Schema != DeadHostsSchema {
		return nil, fmt.Errorf("dead-hosts schema is %q, want %q", df.Schema, DeadHostsSchema)
	}
	if df.Resolvers == nil {
		df.Resolvers = []string{}
	}
	if df.Hosts == nil {
		df.Hosts = []string{}
	}
	if df.Endpoints == nil {
		df.Endpoints = []string{}
	}
	if df.Findings == nil {
		df.Findings = []Finding{}
	}
	for i, h := range df.Hosts {
		df.Hosts[i] = normalizeHost(h)
	}
	for i := range df.Findings {
		df.Findings[i].Host = normalizeHost(df.Findings[i].Host)
	}
	return &df, nil
}

// ReportFromDeadHosts builds an offline liveness Report matching providers in
// cat against the hosts, endpoints, and provider findings recorded in df.
func ReportFromDeadHosts(cat *manifest.Catalog, df *DeadHostsFile, includeSunset bool) *Report {
	rep := &Report{
		DeadProviders: map[string][]Finding{},
	}
	if cat == nil || df == nil {
		return rep
	}
	rep.CheckedHosts = len(df.Hosts)
	rep.CheckedEndpoints = len(df.Endpoints)

	deadHosts := make(map[string]bool, len(df.Hosts))
	for _, h := range df.Hosts {
		if nh := normalizeHost(h); nh != "" {
			deadHosts[nh] = true
		}
	}
	deadEndpoints := make(map[string]bool, len(df.Endpoints))
	for _, u := range df.Endpoints {
		if u != "" {
			deadEndpoints[u] = true
		}
	}

	seenFinding := map[string]bool{}
	addFinding := func(f Finding) {
		f.Host = normalizeHost(f.Host)
		key := strings.Join([]string{f.AppID, f.ProviderID, f.Source, f.Host, f.URL, f.Reason}, "|")
		if seenFinding[key] {
			return
		}
		seenFinding[key] = true
		rep.Findings = append(rep.Findings, f)
		rep.DeadProviders[f.ProviderKey()] = append(rep.DeadProviders[f.ProviderKey()], f)
	}

	for _, t := range ExtractTargetsForAudit(cat, false, includeSunset) {
		if deadHosts[t.Host] {
			addFinding(Finding{
				AppID:      t.AppID,
				ProviderID: t.ProviderID,
				Source:     t.Source,
				Host:       t.Host,
				URL:        t.ProbeURL,
				Reason:     ReasonNXDOMAIN,
				Detail:     fmt.Sprintf("host %s recorded in dead-hosts.json", t.Host),
			})
			continue
		}
		if t.ProbeURL != "" && deadEndpoints[t.ProbeURL] {
			addFinding(Finding{
				AppID:      t.AppID,
				ProviderID: t.ProviderID,
				Source:     t.Source,
				Host:       t.Host,
				URL:        t.ProbeURL,
				Reason:     ReasonHTTPNotFound,
				StatusCode: http.StatusNotFound,
				Detail:     fmt.Sprintf("endpoint %s recorded in dead-hosts.json", t.ProbeURL),
			})
		}
	}

	for _, f := range df.Findings {
		app := cat.App(f.AppID)
		if app == nil || app.Provider(f.ProviderID) == nil {
			continue
		}
		if !includeSunset && (app.Lifecycle.Status == "sunset" || app.Provider(f.ProviderID).Lifecycle.Status == "sunset") {
			continue
		}
		addFinding(f)
	}
	sortFindings(rep.Findings)
	return rep
}

// FilterReachable returns a shallow-cloned catalog with every provider named in
// report.DeadProviders removed. If an app's defaultProvider is removed, the
// highest-priority surviving provider is selected deterministically. Apps with
// zero surviving providers are removed from the served catalog and recorded as
// coming soon in PruneSummary.
func FilterReachable(cat *manifest.Catalog, report *Report) (*manifest.Catalog, PruneSummary) {
	summary := PruneSummary{UpdatedDefaults: map[string]string{}}
	if cat == nil {
		return &manifest.Catalog{}, summary
	}
	dead := map[string][]Finding{}
	if report != nil && report.DeadProviders != nil {
		dead = report.DeadProviders
	}
	out := &manifest.Catalog{
		Platforms: slices.Clone(cat.Platforms),
	}
	for _, app := range cat.Apps {
		var surviving []*manifest.Provider
		for _, p := range app.Providers {
			key := app.ID + "/" + p.ID
			if len(dead[key]) > 0 {
				summary.RemovedProviders = append(summary.RemovedProviders, key)
				continue
			}
			surviving = append(surviving, p)
		}
		if len(surviving) == 0 {
			summary.RemovedApps = append(summary.RemovedApps, app.ID)
			summary.ComingSoonApps = append(summary.ComingSoonApps, app.ID)
			continue
		}
		cloned := *app
		cloned.Providers = surviving
		if cloned.Provider(cloned.DefaultProvider) == nil {
			cloned.DefaultProvider = pickBestDefaultProvider(surviving)
			summary.UpdatedDefaults[cloned.ID] = cloned.DefaultProvider
		}
		out.Apps = append(out.Apps, &cloned)
	}
	slices.Sort(summary.RemovedProviders)
	slices.Sort(summary.RemovedApps)
	slices.Sort(summary.ComingSoonApps)
	return out, summary
}

func pickBestDefaultProvider(providers []*manifest.Provider) string {
	best := providers[0]
	for _, p := range providers[1:] {
		if providerRank(p) < providerRank(best) {
			best = p
		}
	}
	return best.ID
}

func providerRank(p *manifest.Provider) string {
	tierRank := "2"
	switch p.Quality.Tier {
	case "optimized":
		tierRank = "0"
	case "verified":
		tierRank = "1"
	}
	authRank := "2"
	switch p.Auth.Kind {
	case manifest.AuthOAuth2, manifest.AuthMCPOAuth:
		authRank = "0"
	case manifest.AuthManagedVendor, manifest.AuthNone:
		authRank = "1"
	}
	return tierRank + ":" + authRank + ":" + p.ID
}

// VerifySpecDocument fetches a REST provider's upstream.spec URL, verifies it
// returns a machine-readable JSON or YAML spec document (not an HTML docs page),
// and checks that its SHA-256 matches spec.SHA256.
func VerifySpecDocument(ctx context.Context, client HTTPDoer, spec *manifest.Spec, timeout time.Duration) error {
	if spec == nil {
		return errors.New("upstream.spec is nil")
	}
	if client == nil {
		client = &http.Client{Timeout: DefaultTimeout}
	}
	if timeout <= 0 {
		timeout = DefaultTimeout
	}
	cctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	req, err := http.NewRequestWithContext(cctx, http.MethodGet, spec.URL, nil)
	if err != nil {
		return fmt.Errorf("spec %s: %w", spec.URL, err)
	}
	req.Header.Set("User-Agent", "agentcc-catalog-spec-verifier/1")
	req.Header.Set("Accept", "application/json, application/yaml, application/x-yaml, text/yaml, */*;q=0.1")
	resp, err := client.Do(req)
	if err != nil {
		return fmt.Errorf("spec %s: fetch failed: %w", spec.URL, err)
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return fmt.Errorf("spec %s: HTTP %d %s", spec.URL, resp.StatusCode, http.StatusText(resp.StatusCode))
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, maxSpecBodyBytes+1))
	if err != nil {
		return fmt.Errorf("spec %s: read failed: %w", spec.URL, err)
	}
	if len(body) > maxSpecBodyBytes {
		return fmt.Errorf("spec %s: exceeds %d bytes", spec.URL, maxSpecBodyBytes)
	}
	ct := strings.ToLower(resp.Header.Get("Content-Type"))
	trimmed := bytes.TrimSpace(body)
	if strings.Contains(ct, "text/html") || looksLikeHTML(trimmed) {
		return fmt.Errorf("spec %s: returned HTML page instead of a machine-readable %s document", spec.URL, spec.Format)
	}
	var doc map[string]any
	if err := json.Unmarshal(trimmed, &doc); err != nil {
		if yamlErr := yaml.Unmarshal(trimmed, &doc); yamlErr != nil || len(doc) == 0 {
			return fmt.Errorf("spec %s: body is neither valid JSON nor YAML object", spec.URL)
		}
	}
	if !matchesSpecFormatKeys(spec.Format, doc) {
		return fmt.Errorf("spec %s: document does not declare expected %s top-level keys", spec.URL, spec.Format)
	}
	sum := sha256.Sum256(body)
	got := hex.EncodeToString(sum[:])
	if spec.SHA256 != "" && got != spec.SHA256 {
		return fmt.Errorf("spec %s: sha256 %s does not match pinned %s", spec.URL, got, spec.SHA256)
	}
	return nil
}

func looksLikeHTML(trimmed []byte) bool {
	if len(trimmed) == 0 {
		return false
	}
	prefix := strings.ToLower(string(trimmed[:min(len(trimmed), 64)]))
	return strings.HasPrefix(prefix, "<!doctype html") || strings.HasPrefix(prefix, "<html")
}

func matchesSpecFormatKeys(format string, doc map[string]any) bool {
	switch format {
	case "openapi-3":
		_, ok := doc["openapi"]
		return ok
	case "swagger-2":
		_, ok := doc["swagger"]
		return ok
	case "google-discovery":
		_, hasKind := doc["kind"]
		_, hasDiscovery := doc["discoveryVersion"]
		return hasKind || hasDiscovery
	case "postman-2.1":
		_, hasInfo := doc["info"]
		_, hasItem := doc["item"]
		return hasInfo && hasItem
	default:
		return len(doc) > 0
	}
}
