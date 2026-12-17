package liveness

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

type fakeResolver struct {
	results map[string]func(attempt int) ([]string, error)
	calls   map[string]*atomic.Int32
}

func (f *fakeResolver) LookupHost(_ context.Context, host string) ([]string, error) {
	c := f.calls[host]
	n := 1
	if c != nil {
		n = int(c.Add(1))
	}
	if fn, ok := f.results[host]; ok {
		return fn(n)
	}
	return []string{"203.0.113.10"}, nil
}

func newSampleCatalog() *manifest.Catalog {
	return &manifest.Catalog{
		Apps: []*manifest.App{
			{
				ID:              "dead-mcp",
				Name:            "Dead MCP",
				DefaultProvider: "vendor-mcp",
				Lifecycle:       manifest.Lifecycle{Status: "active"},
				Providers: []*manifest.Provider{
					{
						App:       "dead-mcp",
						ID:        "vendor-mcp",
						Kind:      manifest.KindVendorMCP,
						Lifecycle: manifest.ProviderLifecycle{Status: "active"},
						Transport: manifest.Transport{Kind: "http", URL: "https://mcp.dead-vendor.invalid-tld/mcp"},
						Auth:      manifest.Auth{Kind: manifest.AuthMCPOAuth},
						Quality:   manifest.Quality{Tier: "listed"},
					},
				},
			},
			{
				ID:              "nodata-rest",
				Name:            "NoData REST",
				DefaultProvider: "rest-primary",
				Lifecycle:       manifest.Lifecycle{Status: "active"},
				Providers: []*manifest.Provider{
					{
						App:       "nodata-rest",
						ID:        "rest-primary",
						Kind:      manifest.KindREST,
						Lifecycle: manifest.ProviderLifecycle{Status: "active"},
						Transport: manifest.Transport{Kind: "http", URL: "https://{connectorsHost}/nodata-rest/mcp"},
						Auth:      manifest.Auth{Kind: manifest.AuthAPIKey},
						Quality:   manifest.Quality{Tier: "listed"},
						Tools: manifest.Tools{
							Source: manifest.ToolsOperations,
							Items: []manifest.Tool{
								{
									Name:        "list_items",
									InputSchema: json.RawMessage(`{"type":"object","x-origin":"https://api.nodata-vendor.co"}`),
								},
							},
						},
					},
					{
						App:       "nodata-rest",
						ID:        "vendor-oauth",
						Kind:      manifest.KindVendorMCP,
						Lifecycle: manifest.ProviderLifecycle{Status: "active"},
						Transport: manifest.Transport{Kind: "http", URL: "https://mcp.live-vendor.com/mcp"},
						Auth:      manifest.Auth{Kind: manifest.AuthOAuth2},
						Quality:   manifest.Quality{Tier: "verified"},
					},
				},
			},
			{
				ID:              "templated-and-sunset",
				Name:            "Templated",
				DefaultProvider: "templated",
				Lifecycle:       manifest.Lifecycle{Status: "active"},
				Providers: []*manifest.Provider{
					{
						App:       "templated-and-sunset",
						ID:        "templated",
						Kind:      manifest.KindVendorMCP,
						Lifecycle: manifest.ProviderLifecycle{Status: "active"},
						Transport: manifest.Transport{Kind: "http", URL: "https://{account}.snowflakecomputing.com/mcp"},
					},
					{
						App:       "templated-and-sunset",
						ID:        "old-sunset",
						Kind:      manifest.KindVendorMCP,
						Lifecycle: manifest.ProviderLifecycle{Status: "sunset", SunsetAt: "2026-01-01"},
						Transport: manifest.Transport{Kind: "http", URL: "https://dead-sunset.vendor.com/mcp"},
					},
				},
			},
			{
				ID:              "exact-selector",
				Name:            "Exact Selector",
				DefaultProvider: "rest",
				Lifecycle:       manifest.Lifecycle{Status: "active"},
				Providers: []*manifest.Provider{
					{
						App:       "exact-selector",
						ID:        "rest",
						Kind:      manifest.KindREST,
						Lifecycle: manifest.ProviderLifecycle{Status: "active"},
						Transport: manifest.Transport{Kind: "http", URL: "https://{connectorsHost}/exact-selector/mcp"},
						Auth: manifest.Auth{
							Kind: manifest.AuthAPIKey,
							CredentialParts: []manifest.CredentialPart{
								{
									In:        "header",
									Name:      "X-Region-Host",
									Source:    "customer",
									Kind:      "host_selector",
									HostMatch: "exact",
									Hosts:     []string{"api.us.vendor.io", "api.eu.vendor.io"},
								},
							},
						},
					},
				},
			},
		},
	}
}

func TestCheckDNSAndFilterReachable(t *testing.T) {
	cat := newSampleCatalog()
	var liveCalls, transientCalls atomic.Int32
	resolver := &fakeResolver{
		calls: map[string]*atomic.Int32{
			"mcp.live-vendor.com": &liveCalls,
			"api.eu.vendor.io":    &transientCalls,
		},
		results: map[string]func(int) ([]string, error){
			"mcp.dead-vendor.invalid-tld": func(int) ([]string, error) {
				return nil, &net.DNSError{Err: "no such host", Name: "mcp.dead-vendor.invalid-tld", IsNotFound: true}
			},
			"api.nodata-vendor.co": func(int) ([]string, error) {
				return []string{}, nil
			},
			"api.eu.vendor.io": func(attempt int) ([]string, error) {
				if attempt == 1 {
					return nil, &net.DNSError{Err: "i/o timeout", Name: "api.eu.vendor.io", IsTimeout: true}
				}
				return []string{"198.51.100.2"}, nil
			},
		},
	}

	report, err := Check(context.Background(), cat, Options{
		Resolver:       resolver,
		Retries:        1,
		Concurrency:    4,
		Timeout:        time.Second,
		FailOnDNSError: true,
	})
	if err != nil {
		t.Fatalf("Check returned unexpected error: %v", err)
	}
	// Checked hosts: mcp.dead-vendor.invalid-tld, api.nodata-vendor.co, mcp.live-vendor.com, api.us.vendor.io, api.eu.vendor.io (5 total).
	// Templated {account}.snowflakecomputing.com and sunset dead-sunset.vendor.com must be skipped.
	if report.CheckedHosts != 5 {
		t.Fatalf("CheckedHosts = %d, want 5", report.CheckedHosts)
	}
	if transientCalls.Load() != 2 {
		t.Fatalf("transient host attempts = %d, want 2 (1 initial + 1 retry)", transientCalls.Load())
	}
	if len(report.Findings) != 2 {
		t.Fatalf("got %d findings, want 2: %+v", len(report.Findings), report.Findings)
	}
	if report.Findings[0].Reason != ReasonNXDOMAIN || report.Findings[0].ProviderKey() != "dead-mcp/vendor-mcp" {
		t.Errorf("finding[0] = %+v, want HOST_NXDOMAIN for dead-mcp/vendor-mcp", report.Findings[0])
	}
	if report.Findings[1].Reason != ReasonNoAddress || report.Findings[1].ProviderKey() != "nodata-rest/rest-primary" {
		t.Errorf("finding[1] = %+v, want HOST_NO_ADDRESS for nodata-rest/rest-primary", report.Findings[1])
	}
	if report.Err() == nil {
		t.Fatal("expected report.Err() != nil")
	}

	cleaned, summary := FilterReachable(cat, report)
	if len(summary.RemovedApps) != 1 || summary.RemovedApps[0] != "dead-mcp" {
		t.Fatalf("RemovedApps = %v, want [dead-mcp]", summary.RemovedApps)
	}
	if len(summary.RemovedProviders) != 2 {
		t.Fatalf("RemovedProviders = %v, want 2 entries", summary.RemovedProviders)
	}
	if cleaned.App("dead-mcp") != nil {
		t.Error("dead-mcp should have been removed from cleaned catalog")
	}
	nodataApp := cleaned.App("nodata-rest")
	if nodataApp == nil {
		t.Fatal("nodata-rest should survive via its live vendor-oauth provider")
	}
	if nodataApp.DefaultProvider != "vendor-oauth" {
		t.Errorf("nodata-rest.DefaultProvider = %q, want vendor-oauth", nodataApp.DefaultProvider)
	}
	if summary.UpdatedDefaults["nodata-rest"] != "vendor-oauth" {
		t.Errorf("UpdatedDefaults = %v, want nodata-rest->vendor-oauth", summary.UpdatedDefaults)
	}
}

func TestProbeMCPEndpoints(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/alive-auth":
			w.WriteHeader(http.StatusUnauthorized)
		case "/alive-sse":
			if r.Method == http.MethodPost {
				w.WriteHeader(http.StatusNotFound)
				return
			}
			w.WriteHeader(http.StatusOK)
		case "/dead-404":
			w.WriteHeader(http.StatusNotFound)
		case "/dead-410":
			w.WriteHeader(http.StatusGone)
		default:
			w.WriteHeader(http.StatusOK)
		}
	}))
	defer srv.Close()

	// Rewrite localhost to a fake hostname handled by our fakeResolver + transport wrapper
	// because ExtractTargets skips localhost.
	client := &http.Client{
		Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
			cloned := req.Clone(req.Context())
			cloned.URL.Scheme = "http"
			cloned.URL.Host = strings.TrimPrefix(srv.URL, "http://")
			return srv.Client().Transport.RoundTrip(cloned)
		}),
	}
	resolver := &fakeResolver{results: map[string]func(int) ([]string, error){}}

	cat := &manifest.Catalog{
		Apps: []*manifest.App{
			{
				ID: "app-auth", DefaultProvider: "p", Lifecycle: manifest.Lifecycle{Status: "active"},
				Providers: []*manifest.Provider{{
					App: "app-auth", ID: "p", Kind: manifest.KindVendorMCP, Lifecycle: manifest.ProviderLifecycle{Status: "active"},
					Transport: manifest.Transport{Kind: "http", URL: "https://mcp.live-auth.com/alive-auth"},
				}},
			},
			{
				ID: "app-sse", DefaultProvider: "p", Lifecycle: manifest.Lifecycle{Status: "active"},
				Providers: []*manifest.Provider{{
					App: "app-sse", ID: "p", Kind: manifest.KindVendorMCP, Lifecycle: manifest.ProviderLifecycle{Status: "active"},
					Transport: manifest.Transport{Kind: "http", URL: "https://mcp.live-sse.com/alive-sse"},
				}},
			},
			{
				ID: "app-dead-404", DefaultProvider: "p", Lifecycle: manifest.Lifecycle{Status: "active"},
				Providers: []*manifest.Provider{{
					App: "app-dead-404", ID: "p", Kind: manifest.KindVendorMCP, Lifecycle: manifest.ProviderLifecycle{Status: "active"},
					Transport: manifest.Transport{Kind: "http", URL: "https://mcp.dead-route.com/dead-404"},
				}},
			},
			{
				ID: "app-dead-410", DefaultProvider: "p", Lifecycle: manifest.Lifecycle{Status: "active"},
				Providers: []*manifest.Provider{{
					App: "app-dead-410", ID: "p", Kind: manifest.KindVendorMCP, Lifecycle: manifest.ProviderLifecycle{Status: "active"},
					Transport: manifest.Transport{Kind: "http", URL: "https://mcp.gone-route.com/dead-410"},
				}},
			},
		},
	}

	report, err := Check(context.Background(), cat, Options{
		Resolver:   resolver,
		HTTPClient: client,
		ProbeHTTP:  true,
		Timeout:    2 * time.Second,
	})
	if err != nil {
		t.Fatalf("Check failed: %v", err)
	}
	if report.CheckedEndpoints != 4 {
		t.Fatalf("CheckedEndpoints = %d, want 4", report.CheckedEndpoints)
	}
	if len(report.Findings) != 2 {
		t.Fatalf("got %d findings, want 2: %+v", len(report.Findings), report.Findings)
	}
	for _, f := range report.Findings {
		if f.Reason != ReasonHTTPNotFound {
			t.Errorf("unexpected reason %q for %s", f.Reason, f.ProviderKey())
		}
	}
}

func TestVerifySpecDocument(t *testing.T) {
	validJSON := []byte(`{"openapi":"3.1.0","info":{"title":"Vendor API","version":"1.0"},"paths":{}}`)
	validSum := sha256.Sum256(validJSON)
	validHex := hex.EncodeToString(validSum[:])

	validYAML := []byte("openapi: '3.0.3'\ninfo:\n  title: YAML API\n  version: '1.0'\npaths: {}\n")
	yamlSum := sha256.Sum256(validYAML)
	yamlHex := hex.EncodeToString(yamlSum[:])

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/openapi.json":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write(validJSON)
		case "/openapi.yaml":
			w.Header().Set("Content-Type", "application/yaml")
			_, _ = w.Write(validYAML)
		case "/docs":
			w.Header().Set("Content-Type", "text/html; charset=utf-8")
			_, _ = w.Write([]byte("<!DOCTYPE html><html><body>Docs</body></html>"))
		case "/wrong-schema.json":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"hello":"world"}`))
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	if err := VerifySpecDocument(context.Background(), srv.Client(), &manifest.Spec{
		URL: srv.URL + "/openapi.json", Format: "openapi-3", SHA256: validHex,
	}, time.Second); err != nil {
		t.Fatalf("valid JSON openapi-3 failed: %v", err)
	}
	if err := VerifySpecDocument(context.Background(), srv.Client(), &manifest.Spec{
		URL: srv.URL + "/openapi.yaml", Format: "openapi-3", SHA256: yamlHex,
	}, time.Second); err != nil {
		t.Fatalf("valid YAML openapi-3 failed: %v", err)
	}
	if err := VerifySpecDocument(context.Background(), srv.Client(), &manifest.Spec{
		URL: srv.URL + "/docs", Format: "openapi-3", SHA256: validHex,
	}, time.Second); err == nil || !strings.Contains(err.Error(), "HTML page") {
		t.Fatalf("expected HTML rejection, got: %v", err)
	}
	if err := VerifySpecDocument(context.Background(), srv.Client(), &manifest.Spec{
		URL: srv.URL + "/openapi.json", Format: "openapi-3", SHA256: strings.Repeat("0", 64),
	}, time.Second); err == nil || !strings.Contains(err.Error(), "does not match pinned") {
		t.Fatalf("expected sha256 mismatch error, got: %v", err)
	}
	if err := VerifySpecDocument(context.Background(), srv.Client(), &manifest.Spec{
		URL: srv.URL + "/wrong-schema.json", Format: "openapi-3",
	}, time.Second); err == nil || !strings.Contains(err.Error(), "top-level keys") {
		t.Fatalf("expected missing openapi key error, got: %v", err)
	}
}

type roundTripFunc func(*http.Request) (*http.Response, error)

func (fn roundTripFunc) RoundTrip(req *http.Request) (*http.Response, error) {
	return fn(req)
}

func TestClassifyDNSErrorTransientIgnoredWhenFlagFalse(t *testing.T) {
	cat := &manifest.Catalog{
		Apps: []*manifest.App{{
			ID: "transient", DefaultProvider: "p", Lifecycle: manifest.Lifecycle{Status: "active"},
			Providers: []*manifest.Provider{{
				App: "transient", ID: "p", Kind: manifest.KindVendorMCP, Lifecycle: manifest.ProviderLifecycle{Status: "active"},
				Transport: manifest.Transport{Kind: "http", URL: "https://mcp.flaky.com/mcp"},
			}},
		}},
	}
	resolver := &fakeResolver{
		results: map[string]func(int) ([]string, error){
			"mcp.flaky.com": func(int) ([]string, error) {
				return nil, errors.New("temporary dns hiccup")
			},
		},
	}
	report, err := Check(context.Background(), cat, Options{
		Resolver:       resolver,
		Retries:        0,
		FailOnDNSError: false,
	})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(report.Findings) != 0 {
		t.Fatalf("expected 0 findings when FailOnDNSError=false, got %+v", report.Findings)
	}
}

func TestCheckTwoResolverAgreement(t *testing.T) {
	cat := &manifest.Catalog{
		Apps: []*manifest.App{
			{
				ID: "agreed-dead", DefaultProvider: "p", Lifecycle: manifest.Lifecycle{Status: "active"},
				Providers: []*manifest.Provider{{
					App: "agreed-dead", ID: "p", Kind: manifest.KindVendorMCP, Lifecycle: manifest.ProviderLifecycle{Status: "active"},
					Transport: manifest.Transport{Kind: "http", URL: "https://mcp.agreed-dead.example/mcp"},
				}},
			},
			{
				ID: "disagreed", DefaultProvider: "p", Lifecycle: manifest.Lifecycle{Status: "active"},
				Providers: []*manifest.Provider{{
					App: "disagreed", ID: "p", Kind: manifest.KindVendorMCP, Lifecycle: manifest.ProviderLifecycle{Status: "active"},
					Transport: manifest.Transport{Kind: "http", URL: "https://mcp.disagreed.example/mcp"},
				}},
			},
			{
				ID: "transient-split", DefaultProvider: "p", Lifecycle: manifest.Lifecycle{Status: "active"},
				Providers: []*manifest.Provider{{
					App: "transient-split", ID: "p", Kind: manifest.KindVendorMCP, Lifecycle: manifest.ProviderLifecycle{Status: "active"},
					Transport: manifest.Transport{Kind: "http", URL: "https://mcp.transient-split.example/mcp"},
				}},
			},
		},
	}
	r8 := &fakeResolver{results: map[string]func(int) ([]string, error){
		"mcp.agreed-dead.example": func(int) ([]string, error) {
			return nil, &net.DNSError{Err: "no such host", Name: "mcp.agreed-dead.example", IsNotFound: true}
		},
		"mcp.disagreed.example": func(int) ([]string, error) {
			return nil, &net.DNSError{Err: "no such host", Name: "mcp.disagreed.example", IsNotFound: true}
		},
		"mcp.transient-split.example": func(int) ([]string, error) {
			return nil, &net.DNSError{Err: "no such host", Name: "mcp.transient-split.example", IsNotFound: true}
		},
	}}
	r1 := &fakeResolver{results: map[string]func(int) ([]string, error){
		"mcp.agreed-dead.example": func(int) ([]string, error) {
			return nil, &net.DNSError{Err: "no such host", Name: "mcp.agreed-dead.example", IsNotFound: true}
		},
		"mcp.disagreed.example": func(int) ([]string, error) {
			return []string{"198.51.100.77"}, nil
		},
		"mcp.transient-split.example": func(int) ([]string, error) {
			return nil, &net.DNSError{Err: "i/o timeout", Name: "mcp.transient-split.example", IsTimeout: true}
		},
	}}

	report, err := Check(context.Background(), cat, Options{
		Resolvers:     []DNSResolver{r8, r1},
		ResolverNames: DefaultResolverAddresses,
		Retries:       0,
		Timeout:       time.Second,
	})
	if err != nil {
		t.Fatalf("Check error: %v", err)
	}
	if len(report.Findings) != 1 || report.Findings[0].Host != "mcp.agreed-dead.example" {
		t.Fatalf("expected only agreed-dead finding, got %+v", report.Findings)
	}
	if !strings.Contains(report.Findings[0].Detail, "8.8.8.8:53") || !strings.Contains(report.Findings[0].Detail, "1.1.1.1:53") {
		t.Fatalf("expected two-resolver detail, got %q", report.Findings[0].Detail)
	}

	df := BuildDeadHostsFile(report, DefaultResolverAddresses, false)
	encoded, err := EncodeDeadHostsFile(df)
	if err != nil {
		t.Fatalf("EncodeDeadHostsFile: %v", err)
	}
	parsed, err := ParseDeadHostsFile(encoded)
	if err != nil {
		t.Fatalf("ParseDeadHostsFile: %v", err)
	}
	offline := ReportFromDeadHosts(cat, parsed, true)
	if len(offline.Findings) != 1 || offline.Findings[0].Host != "mcp.agreed-dead.example" {
		t.Fatalf("ReportFromDeadHosts findings = %+v", offline.Findings)
	}
	filtered, summary := FilterReachable(cat, offline)
	if len(summary.ComingSoonApps) != 1 || summary.ComingSoonApps[0] != "agreed-dead" {
		t.Fatalf("ComingSoonApps = %v, want [agreed-dead]", summary.ComingSoonApps)
	}
	if filtered.App("disagreed") == nil || filtered.App("transient-split") == nil {
		t.Fatal("disagreed and transient-split apps should survive")
	}
}
