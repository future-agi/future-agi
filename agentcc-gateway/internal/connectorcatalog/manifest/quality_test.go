package manifest

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestIsLikelyHTMLDocsURL(t *testing.T) {
	cases := []struct {
		url  string
		want bool
	}{
		{"https://developers.abacum.io/", true},
		{"https://developers.abacum.io", true},
		{"https://docs.vendor.com/api/index.html", true},
		{"https://docs.vendor.com/api/reference.HTM", true},
		{"https://docs.vendor.com/api/guide.md", true},
		{"https://backstage.io/docs/features/software-catalog/software-catalog-api/", true},
		{"https://goharbor.io/docs/main/build-customize-contribute/configure-swagger/", true},
		{"https://docs.moodle.org/dev/Web_services", true},
		{"https://prometheus.io/docs/prometheus/latest/querying/api/", true},
		{"https://docs.vendor.com/rest/endpoints", true},
		{"https://vendor.github.io/widget-api-docs/", true},
		{"https://developer.vendor.com/api/v2/intro/", true},
		{"https://vendor.dev/playground", true},
		{"https://api.vendor.com/openapi.json", false},
		{"https://api.vendor.com/v1/openapi.yaml", false},
		{"https://docs.clockify.me/openapi.json", false},
		{"https://dev.mailjet.com/_spec/openapi/openapi-mailjet.yaml", false},
		{"https://developer.spotify.com/reference/web-api/open-api-schema.yaml", false},
		{"https://raw.githubusercontent.com/line/line-openapi/main/messaging-api.yml", false},
		{"https://gmail.googleapis.com/$discovery/rest?version=v1", false},
		{"https://api.vendor.com/swagger/v2", false},
		{"https://api.vendor.com/v2/api-docs", false},
	}
	for _, tc := range cases {
		if got := IsLikelyHTMLDocsURL(tc.url); got != tc.want {
			t.Errorf("IsLikelyHTMLDocsURL(%q) = %v, want %v", tc.url, got, tc.want)
		}
	}
}

func TestHasDisallowedHTMLDocsSpecURL(t *testing.T) {
	cases := []struct {
		app, provider, url string
		want               bool
	}{
		{"auth0", "futureagi-rest", "https://auth0.com/docs/api/management/v2", false},
		{"brave-search", "managed", "https://api.search.brave.com/app/documentation/web-search/get-started", false},
		{"shopify", "futureagi-rest", "https://shopify.dev/docs/api/admin-graphql", false},
		{"backstage-spotify", "futureagi-rest", "https://backstage.io/docs/features/software-catalog/software-catalog-api/", true},
		{"harbor-registry", "futureagi-rest", "https://goharbor.io/docs/main/build-customize-contribute/configure-swagger/", true},
		{"moodle-lms", "futureagi-rest", "https://docs.moodle.org/dev/Web_services", true},
		{"prometheus-api", "futureagi-rest", "https://prometheus.io/docs/prometheus/latest/querying/api/", true},
		{"acme", "futureagi-rest", "https://api.acme.test/openapi.json", false},
	}
	for _, tc := range cases {
		if got := HasDisallowedHTMLDocsSpecURL(tc.app, tc.provider, tc.url); got != tc.want {
			t.Errorf("HasDisallowedHTMLDocsSpecURL(%q, %q, %q) = %v, want %v", tc.app, tc.provider, tc.url, got, tc.want)
		}
	}
}

func TestFindDoubledWord(t *testing.T) {
	cases := []struct {
		text string
		word string
		ok   bool
	}{
		{"List Abacum abacum datasets", "abacum", true},
		{"Get Acme acme record", "acme", true},
		{"List datasets for Abacum", "", false},
		{"Verify that that is valid", "", false},
		{"Return top 10 10 items", "", false},
	}
	for _, tc := range cases {
		word, ok := FindDoubledWord(tc.text)
		if ok != tc.ok || word != tc.word {
			t.Errorf("FindDoubledWord(%q) = (%q, %v), want (%q, %v)", tc.text, word, ok, tc.word, tc.ok)
		}
	}
}

func TestAuditQualityAndCheckL1RejectDocsRootSpecAndDoubledWords(t *testing.T) {
	p := &Provider{
		App:       "abacum",
		ID:        "futureagi-rest",
		Kind:      KindREST,
		HostKind:  "vendor_saas",
		Lifecycle: ProviderLifecycle{Status: "active"},
		Upstream: &Upstream{
			Spec: &Spec{
				URL:     "https://developers.abacum.io/",
				Format:  "openapi-3",
				SHA256:  strings.Repeat("a", 64),
				Licence: "Proprietary",
			},
		},
		Tools: Tools{
			Source:         ToolsOperations,
			DefaultPosture: PostureAsk,
			Items: []Tool{
				{
					Name:        "list_datasets",
					Title:       "List Abacum abacum datasets",
					Description: "List datasets in Abacum abacum workspace.",
					Annotations: Annotations{ReadOnlyHint: true},
					Operation:   &Operation{Method: "GET", Path: "/v1/datasets"},
					InputSchema: json.RawMessage(`{"type":"object"}`),
				},
			},
		},
		path: "apps/abacum/providers/futureagi-rest.yaml",
	}
	// Both checkProviderL1 and CheckL1 must fail the catalog build on site-root/HTML
	// spec URLs and template doubled words.
	if errs := checkProviderL1(p); len(errs) == 0 {
		t.Fatalf("checkProviderL1 should reject docs-root spec URL and doubled words, got none")
	}
	cat := &Catalog{
		Apps: []*App{{
			ID:        "abacum",
			Name:      "Abacum",
			Lifecycle: Lifecycle{Status: "active"},
			Providers: []*Provider{p},
		}},
	}
	err := CheckL1(cat)
	if err == nil {
		t.Fatalf("CheckL1 must fail on docs-root spec URL and doubled words")
	}
	for _, want := range []string{
		"site root or HTML docs page",
		`title "List Abacum abacum datasets" repeats the word "abacum"`,
		`description repeats the word "abacum"`,
	} {
		if !strings.Contains(err.Error(), want) {
			t.Errorf("CheckL1 error missing %q:\n%v", want, err)
		}
	}
	rep := AuditQuality(cat)
	joined := strings.Join(rep.RestSpecIssues, "\n")
	for _, want := range []string{
		"site root or HTML docs page",
		`title "List Abacum abacum datasets" repeats the word "abacum"`,
		`description repeats the word "abacum"`,
	} {
		if !strings.Contains(joined, want) {
			t.Errorf("expected AuditQuality RestSpecIssues containing %q, got:\n%s", want, joined)
		}
	}
}

func TestAnalyzeSVGQualityAndAuditQuality(t *testing.T) {
	placeholder := `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/></svg>`
	if isP, _ := AnalyzeSVGQuality(placeholder); !isP {
		t.Error("single circle SVG should be detected as a placeholder")
	}
	realMark := `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><path d="M12 2L2 7l10 5 10-5-10-5zM2 17l10 5 10-5M2 12l10 5 10-5"/></svg>`
	if isP, reason := AnalyzeSVGQuality(realMark); isP {
		t.Errorf("multi-segment brand path should not be flagged as placeholder: %s", reason)
	}

	cat := &Catalog{
		Apps: []*App{
			{
				ID: "azure-devops", Name: "Azure DevOps", DefaultProvider: "rest",
				Vendor:    Vendor{Name: "Microsoft", Domains: []string{"azure.com"}},
				Icon:      &Icon{Light: realMark},
				Lifecycle: Lifecycle{Status: "active"},
				Providers: []*Provider{{
					App: "azure-devops", ID: "rest", Kind: KindREST,
					Quality:   Quality{Tier: "verified"},
					Lifecycle: ProviderLifecycle{Status: "active"},
					Tools: Tools{
						Source: ToolsOperations,
						Items: []Tool{{
							Name: "list_projects", Title: "List projects", Description: "List Azure DevOps projects.",
							Annotations: Annotations{ReadOnlyHint: true},
							Operation:   &Operation{Method: "GET", Path: "/_apis/projects"},
							InputSchema: json.RawMessage(`{"type":"object"}`),
						}},
					},
				}},
			},
			{
				ID: "azure-monitor", Name: "Azure Monitor", DefaultProvider: "rest",
				Vendor:    Vendor{Name: "Microsoft", Domains: []string{"azure.com"}},
				Icon:      &Icon{Light: realMark}, // duplicate suite mark
				Lifecycle: Lifecycle{Status: "active"},
				Providers: []*Provider{{
					App: "azure-monitor", ID: "rest", Kind: KindREST,
					Quality:   Quality{Tier: "listed"},
					Lifecycle: ProviderLifecycle{Status: "active"},
				}},
			},
			{
				ID: "osano", Name: "Osano", DefaultProvider: "mcp",
				Vendor:    Vendor{Name: "Osano", Domains: []string{"osano.com"}},
				Icon:      &Icon{Light: placeholder},
				Lifecycle: Lifecycle{Status: "active"},
				Providers: []*Provider{{
					App: "osano", ID: "mcp", Kind: KindVendorMCP,
					Quality:   Quality{Tier: "listed"},
					Lifecycle: ProviderLifecycle{Status: "active"},
				}},
			},
			{
				ID: "no-logo", Name: "No Logo", DefaultProvider: "mcp",
				Vendor:    Vendor{Name: "NoLogo", Domains: []string{"nologo.io"}},
				Lifecycle: Lifecycle{Status: "active"},
				Providers: []*Provider{{
					App: "no-logo", ID: "mcp", Kind: KindVendorMCP,
					Quality:   Quality{Tier: "listed"},
					Lifecycle: ProviderLifecycle{Status: "active"},
				}},
			},
		},
	}

	rep := AuditQuality(cat)
	if rep.ActiveApps != 4 {
		t.Fatalf("ActiveApps = %d, want 4", rep.ActiveApps)
	}
	if rep.Icons.WithIcon != 3 || rep.Icons.MissingIcon != 1 {
		t.Errorf("Icon counts = %+v, want 3 with icon, 1 missing", rep.Icons)
	}
	if len(rep.Icons.PlaceholderApps) != 1 || rep.Icons.PlaceholderApps[0] != "osano" {
		t.Errorf("PlaceholderApps = %v, want [osano]", rep.Icons.PlaceholderApps)
	}
	if len(rep.Icons.DuplicateIconGroups) != 1 || len(rep.Icons.DuplicateIconGroups[0]) != 2 {
		t.Errorf("DuplicateIconGroups = %v, want [[azure-devops azure-monitor]]", rep.Icons.DuplicateIconGroups)
	}
	if len(rep.Depth.ThinTopTierApps) != 1 || rep.Depth.ThinTopTierApps[0].AppID != "azure-devops" {
		t.Errorf("ThinTopTierApps = %+v, want [azure-devops]", rep.Depth.ThinTopTierApps)
	}
}
