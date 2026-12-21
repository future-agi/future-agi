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

	// Active REST apps with host_selector (spec-backed and hand-curated) compile
	// with their declared host header.
	for slug, wantHeader := range map[string]string{
		"activecampaign": "X-ActiveCampaign-URL",
		"auth0":          "X-Auth0-Tenant-URL",
		"confluence":     "X-Confluence-Site-URL",
		"elasticsearch":  "X-Elasticsearch-URL",
		"ghost-cms":      "X-Ghost-Site-URL",
		"jira":           "X-Jira-Site-URL",
		"mailgun":        "X-Mailgun-API-URL",
		"metabase":       "X-Metabase-URL",
		"okta":           "X-Okta-Domain-URL",
		"shopify":        "X-Shopify-Shop-URL",
		"woocommerce":    "X-WooCommerce-Store-URL",
	} {
		compiled := byID[slug]
		if compiled == nil {
			t.Fatalf("missing compiled active REST app %s", slug)
		}
		if compiled.cred == nil || compiled.cred.host == nil {
			t.Fatalf("%s: expected host_selector on compiled credentialSpec", slug)
		}
		if compiled.cred.host.name != wantHeader {
			t.Errorf("%s: host header = %q, want %q", slug, compiled.cred.host.name, wantHeader)
		}
	}
	if byID["azure-devops"] == nil {
		t.Fatalf("missing compiled active REST app azure-devops")
	}

	// All 18 unbacked template REST apps are sunset and excluded from compiled active REST apps.
	for _, slug := range []string{
		"akeneo", "argocd", "backstage-spotify", "coder-workspaces",
		"dev-to", "discourse", "finix", "forgejo", "gitea",
		"harbor-registry", "jenkins", "marqeta", "moodle-lms",
		"openweather", "orthanc-dicom", "prometheus-api",
		"sec-edgar", "worldpay",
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

	// Active REST managed providers (brave-search/managed@1.0.1 and serper/managed@1.0.1)
	// compile from the embedded catalog and map Authorization: Bearer <platform_key>
	// to the REST provider's API-key header.
	for slug, want := range map[string]struct {
		header     string
		verifyTool string
	}{
		"brave-search": {header: "X-Subscription-Token", verifyTool: "web_search"},
		"serper":       {header: "X-API-KEY", verifyTool: "search_google_web"},
	} {
		appRec := cat.Records.App(slug)
		if appRec == nil || appRec.Provider("managed") == nil {
			t.Fatalf("embedded catalog missing %s/managed provider", slug)
		}
		mp := appRec.Provider("managed")
		if mp.Lifecycle.Status != "active" || mp.Version != "1.0.1" {
			t.Fatalf("embedded catalog %s/managed = (%s, %s), want (active, 1.0.1)", slug, mp.Lifecycle.Status, mp.Version)
		}
		if mp.Auth.Verify == nil || mp.Auth.Verify.Tool != want.verifyTool {
			t.Fatalf("embedded catalog %s/managed verify.tool = %+v, want %q", slug, mp.Auth.Verify, want.verifyTool)
		}
		compiled := byID[slug]
		if compiled == nil || !compiled.cred.managedBearerFallback {
			t.Fatalf("compiled %s missing managedBearerFallback", slug)
		}
		req := httptest.NewRequest(http.MethodPost, "https://connectors.test/"+slug+"/mcp", nil)
		req.Header.Set("Authorization", "Bearer fagi-platform-key-fixture")
		cred, ch := compiled.cred.extract(req)
		if ch != nil || cred == nil {
			t.Fatalf("%s managed bearer extract failed: ch=%+v", slug, ch)
		}
		if got := cred.header.Get(want.header); got != "fagi-platform-key-fixture" {
			t.Errorf("%s mapped managed bearer to %s=%q, want platform key", slug, want.header, got)
		}
	}
}

func TestRuntimeAndSelfHostedRefuseSharedProjectHosts(t *testing.T) {
	sharedHosts := []string{
		"ci.jenkins.io",
		"meta.discourse.org",
		"dev.coder.com",
		"codeberg.org",
		"try.access.worldpay.com",
		"ci.woodpecker-ci.org",
		"gerrit-review.googlesource.com",
	}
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
	}
	for _, host := range sharedHosts {
		if !isBlockedRuntimeNonCustomerHost(host) {
			t.Errorf("expected %q to be refused by isBlockedRuntimeNonCustomerHost", host)
		}
		tool := &Tool{
			Name:   "list_items",
			method: http.MethodGet,
			origin: "https://" + host,
			host:   host,
			path:   "/api/v1/items",
		}
		ans := vc.do(context.Background(), tool, &request{method: http.MethodGet, path: "/api/v1/items"}, nil)
		if ans.outcome != outcomeTransport || !strings.Contains(ans.failure, "public demo, sandbox, or placeholder host") {
			t.Errorf("vendorClient.do(%s) got outcome=%v failure=%q", host, ans.outcome, ans.failure)
		}
		if _, reason := selectHostWithMode("https://"+host, nil, nil, true); reason == "" {
			t.Errorf("selectHostWithMode(%s, selfHosted=true) expected refusal", host)
		}
	}
	if hits.Load() != 0 {
		t.Fatalf("expected 0 outbound HTTP calls to blocked hosts, got %d", hits.Load())
	}
	if h, reason := selectHostWithMode("https://ci.acme-corp.test", nil, nil, true); reason != "" || h.host == "" {
		t.Fatalf("expected customer self-hosted FQDN to pass, got h=%+v reason=%q", h, reason)
	}
}
