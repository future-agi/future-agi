package restmcp

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

func TestIsBlockedDemoOrPlaceholderHost(t *testing.T) {
	blocked := []string{
		"demo.goharbor.io",
		"registry.goharbor.io",
		"demo.promlabs.com",
		"demo.backstage.io",
		"demo.orthanc-server.com",
		"sandbox.moodledemo.net",
		"sandbox-api.marqeta.com",
		"finix.sandbox-payments-api.com",
		"demo.akeneo.com",
		"ci.jenkins.io",
		"meta.discourse.org",
		"dev.coder.com",
		"codeberg.org",
		"try.access.worldpay.com",
		"your-tenant.us.auth0.com",
		"your-site.atlassian.net",
		"api.example.com",
	}
	for _, host := range blocked {
		if !isBlockedDemoOrPlaceholderHost(host) {
			t.Errorf("expected %q to be blocked as demo/sandbox/placeholder host", host)
		}
	}

	allowed := []string{
		"api.github.com",
		"api.stripe.com",
		"acme.myshopify.com",
		"localhost",
		"fixture.example.test",
		"demo.example.test",
	}
	for _, host := range allowed {
		if isBlockedDemoOrPlaceholderHost(host) {
			t.Errorf("expected %q to be allowed", host)
		}
	}
}

func TestVendorClientRefusesDemoOriginBeforeSendingCredentials(t *testing.T) {
	var hits atomic.Int32
	capture := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		w.WriteHeader(http.StatusOK)
	}))
	defer capture.Close()

	vc := &vendorClient{
		http:     capture.Client(),
		timeout:  2 * time.Second,
		maxBytes: 1 << 20,
		replay: map[string]string{
			"https://demo.goharbor.io": capture.URL,
		},
	}
	tool := &Tool{
		Name:   "list_harbor_projects",
		method: http.MethodGet,
		origin: "https://demo.goharbor.io",
		host:   "demo.goharbor.io",
		path:   "/api/v2.0/projects",
	}
	ans := vc.do(context.Background(), tool, &request{method: http.MethodGet, path: "/api/v2.0/projects"}, nil)
	if ans.outcome != outcomeTransport {
		t.Fatalf("expected outcomeTransport refusal, got %v", ans.outcome)
	}
	if !strings.Contains(ans.failure, "public demo, sandbox, or placeholder host") {
		t.Fatalf("unexpected refusal message: %q", ans.failure)
	}
	if hits.Load() != 0 {
		t.Fatalf("expected 0 outbound HTTP calls to demo host, got %d", hits.Load())
	}
}

func TestCompileBuildTimeRefusesDemoSandboxAndUnselectedPlaceholderOrigins(t *testing.T) {
	makeCatalog := func(appID, domain, origin string, withHostSelector bool) *manifest.Catalog {
		parts := []manifest.CredentialPart{
			{In: "header", Name: "Authorization", Prefix: "Bearer ", Secret: true},
		}
		if withHostSelector {
			parts = append(parts, manifest.CredentialPart{
				In:        "header",
				Name:      "X-Tenant-URL",
				Secret:    false,
				Source:    "customer",
				Kind:      "host_selector",
				Hosts:     []string{domain},
				HostMatch: "subdomain",
			})
		}
		schema, _ := json.Marshal(map[string]any{
			"type":                 "object",
			"additionalProperties": false,
			"x-origin":             origin,
		})
		app := &manifest.App{
			ID:     appID,
			Name:   appID,
			Vendor: manifest.Vendor{Name: "Test", Domains: []string{domain}},
		}
		app.Providers = []*manifest.Provider{
			{
				App:       appID,
				ID:        "futureagi-rest",
				Kind:      manifest.KindREST,
				Transport: manifest.Transport{Kind: "http", URL: "https://{connectorsHost}/" + appID + "/mcp"},
				Auth:      manifest.Auth{Kind: manifest.AuthAPIKey, CredentialParts: parts},
				Lifecycle: manifest.ProviderLifecycle{Status: "active"},
				Tools: manifest.Tools{
					Source: manifest.ToolsOperations,
					Items: []manifest.Tool{
						{
							Name:        "ping",
							Operation:   &manifest.Operation{Method: "GET", Path: "/v1/ping"},
							InputSchema: schema,
							Annotations: manifest.Annotations{ReadOnlyHint: true},
						},
					},
				},
			},
		}
		return &manifest.Catalog{Apps: []*manifest.App{app}}
	}

	// Public demo/sandbox origins MUST be refused at Compile time with or without host_selector.
	for _, tc := range []struct {
		name             string
		app, domain, url string
		withSelector     bool
	}{
		{"harbor demo without selector", "harbor-registry", "goharbor.io", "https://demo.goharbor.io", false},
		{"harbor demo even with selector", "harbor-registry", "goharbor.io", "https://demo.goharbor.io", true},
		{"prometheus demo", "prometheus-api", "promlabs.com", "https://demo.promlabs.com", false},
		{"moodle sandbox", "moodle-lms", "moodledemo.net", "https://sandbox.moodledemo.net", false},
		{"marqeta sandbox", "marqeta", "marqeta.com", "https://sandbox-api.marqeta.com", false},
		{"placeholder without host_selector", "okta", "okta.com", "https://your-org.okta.com", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if apps, err := Compile(makeCatalog(tc.app, tc.domain, tc.url, tc.withSelector)); err == nil {
				t.Fatalf("Compile accepted %s (%s), got %d apps", tc.name, tc.url, len(apps))
			}
		})
	}

	// Placeholder origin WITH a host_selector compiles cleanly (e.g. Okta).
	if apps, err := Compile(makeCatalog("okta", "okta.com", "https://your-org.okta.com", true)); err != nil || len(apps) != 1 {
		t.Fatalf("Compile(placeholder with host_selector): apps=%d err=%v", len(apps), err)
	}
}

func TestEmbeddedCatalogHasNoDemoOrUnselectedPlaceholderRestOriginsAndCompilesManagedSiblings(t *testing.T) {
	cat, err := connectors.Embedded()
	if err != nil {
		t.Fatalf("Embedded: %v", err)
	}
	apps, err := Compile(cat.Records)
	if err != nil {
		t.Fatalf("Compile(embedded): %v", err)
	}
	byID := map[string]*App{}
	for _, a := range apps {
		byID[a.ID] = a
	}

	// OME-1686 + OME-1436: Every active REST provider in the shipped catalog must
	// have zero public demo/sandbox origins and zero placeholder origins without a
	// customer host_selector.
	for _, a := range cat.Records.Apps {
		for _, p := range a.Providers {
			if !servedProvider(p) {
				continue
			}
			hasSelector := false
			for _, cp := range p.Auth.CredentialParts {
				if cp.Kind == "host_selector" {
					hasSelector = true
					break
				}
			}
			for _, mt := range p.AllTools() {
				schema, err := parseInputSchema(mt.InputSchema)
				if err != nil {
					t.Fatalf("%s/%s tool %s: %v", a.ID, p.ID, mt.Name, err)
				}
				_, host, err := vendorOrigin(schema.origin, a.Vendor.Domains)
				if err != nil {
					t.Fatalf("%s/%s tool %s: %v", a.ID, p.ID, mt.Name, err)
				}
				if isPublicDemoOrSandboxHost(host) {
					t.Errorf("%s/%s tool %s ships public demo/sandbox host %s", a.ID, p.ID, mt.Name, host)
				}
				if !hasSelector && isBlockedDemoOrPlaceholderHost(host) {
					t.Errorf("%s/%s tool %s ships placeholder host %s without host_selector", a.ID, p.ID, mt.Name, host)
				}
			}
		}
	}

	// Active spec-backed REST apps with host_selector compile with their declared host header.
	for slug, wantHeader := range map[string]string{
		"activecampaign": "X-ActiveCampaign-URL",
		"mailgun":        "X-Mailgun-API-URL",
		"shopify":        "X-Shopify-Shop-URL",
	} {
		compiled := byID[slug]
		if compiled == nil {
			t.Fatalf("missing compiled spec-backed REST app %s", slug)
		}
		if compiled.cred == nil || compiled.cred.host == nil {
			t.Fatalf("%s: expected host_selector on compiled credentialSpec", slug)
		}
		if compiled.cred.host.name != wantHeader {
			t.Errorf("%s: host header = %q, want %q", slug, compiled.cred.host.name, wantHeader)
		}
	}

	// Unbacked template REST apps are sunset and excluded from compiled active REST apps.
	for _, slug := range []string{
		"harbor-registry", "prometheus-api", "backstage-spotify",
		"orthanc-dicom", "moodle-lms", "akeneo",
		"jenkins", "discourse", "coder-workspaces", "forgejo",
		"finix", "marqeta",
		"brave-search", "openweather", "sec-edgar", "serper",
	} {
		if byID[slug] != nil {
			t.Errorf("sunset unbacked template REST app %s must not be compiled as active", slug)
		}
	}

	// Self-hosted host_selector enforcement: customer domains are accepted while
	// public demo, fixed project origins, HTTP, and IP literals are refused.
	if h, reason := selectHostWithMode("https://instance.acme-corp.internal.example-customer.com", nil, nil, true); reason != "" || h.host == "" {
		t.Errorf("self-hosted selector refused customer domain: %q", reason)
	}
	for _, bad := range []string{
		"https://demo.goharbor.io",
		"https://registry.goharbor.io",
		"https://ci.jenkins.io",
		"https://meta.discourse.org",
		"https://dev.coder.com",
		"https://codeberg.org",
		"http://harbor.acme-corp.com",
		"https://169.254.169.254",
	} {
		if _, reason := selectHostWithMode(bad, nil, nil, true); reason == "" {
			t.Errorf("expected %q to be refused by self-hosted selector", bad)
		}
	}

	// Managed bearer fallback maps Authorization: Bearer <platform_key> to the REST
	// provider's API-key header when an active managed sibling provider is present.
	managedCat := &manifest.Catalog{
		Apps: []*manifest.App{{
			ID:     "acme-search",
			Name:   "Acme Search",
			Vendor: manifest.Vendor{Name: "Acme", Domains: []string{"acme.test"}},
			Providers: []*manifest.Provider{
				{
					App:       "acme-search",
					ID:        "futureagi-rest",
					Kind:      manifest.KindREST,
					Transport: manifest.Transport{Kind: "http", URL: "https://{connectorsHost}/acme-search/mcp", Variant: "streamable"},
					Lifecycle: manifest.ProviderLifecycle{Status: "active"},
					Auth: manifest.Auth{
						Kind: manifest.AuthAPIKey,
						CredentialParts: []manifest.CredentialPart{
							{In: "header", Name: "X-API-Key", Secret: true},
						},
					},
					Tools: manifest.Tools{
						Source: manifest.ToolsOperations,
						Items: []manifest.Tool{{
							Name:        "search",
							Title:       "Search",
							Description: "Search Acme.",
							Operation:   &manifest.Operation{Method: "GET", Path: "/v1/search"},
							InputSchema: []byte(`{"type":"object","x-origin":"https://api.acme.test","properties":{},"additionalProperties":false}`),
						}},
					},
				},
				{
					App:       "acme-search",
					ID:        "managed",
					Kind:      manifest.KindREST,
					Transport: manifest.Transport{Kind: "http", URL: "https://{connectorsHost}/acme-search/mcp", Variant: "streamable"},
					Lifecycle: manifest.ProviderLifecycle{Status: "active"},
					Auth: manifest.Auth{
						Kind:   manifest.AuthManagedVendor,
						Verify: &manifest.Verify{Tool: "search"},
					},
					Tools: manifest.Tools{
						Source: manifest.ToolsOperations,
						Items: []manifest.Tool{{
							Name:        "search",
							Title:       "Search",
							Description: "Search Acme.",
							Operation:   &manifest.Operation{Method: "GET", Path: "/v1/search"},
							InputSchema: []byte(`{"type":"object","x-origin":"https://api.acme.test","properties":{},"additionalProperties":false}`),
						}},
					},
				},
			},
		}},
	}
	managedApps, err := Compile(managedCat)
	if err != nil || len(managedApps) != 1 {
		t.Fatalf("Compile(managedCat) = (%d apps, %v), want 1 app", len(managedApps), err)
	}
	if !managedApps[0].cred.managedBearerFallback {
		t.Fatalf("compiled acme-search missing managedBearerFallback")
	}
	req := httptest.NewRequest(http.MethodPost, "https://connectors.test/acme-search/mcp", nil)
	req.Header.Set("Authorization", "Bearer fagi-platform-key-fixture")
	cred, ch := managedApps[0].cred.extract(req)
	if ch != nil || cred == nil {
		t.Fatalf("acme-search managed bearer extract failed: ch=%+v", ch)
	}
	if got := cred.header.Get("X-API-Key"); got != "fagi-platform-key-fixture" {
		t.Errorf("acme-search mapped managed bearer to X-API-Key=%q, want platform key", got)
	}
}
