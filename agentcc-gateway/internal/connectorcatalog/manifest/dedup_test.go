package manifest

import (
	"slices"
	"strings"
	"testing"
)

func TestNormalizeMCPURL(t *testing.T) {
	cases := []struct {
		in   string
		want string
		ok   bool
	}{
		{"https://MCP.Grafana.net:443/mcp/", "https://mcp.grafana.net/mcp", true},
		{"https://mcp.grafana.net/mcp", "https://mcp.grafana.net/mcp", true},
		{"https://mcp.axiom.co/", "https://mcp.axiom.co", true},
		{"https://{connectorsHost}/gmail/mcp", "", false},
		{"https://{account}.snowflakecomputing.com/mcp", "", false},
	}
	for _, tc := range cases {
		got, ok := NormalizeMCPURL(tc.in)
		if ok != tc.ok || got != tc.want {
			t.Errorf("NormalizeMCPURL(%q) = (%q, %v), want (%q, %v)", tc.in, got, ok, tc.want, tc.ok)
		}
	}
}

func TestDeduplicateGrafanaAxiomAndGitHubTwins(t *testing.T) {
	cat := &Catalog{
		Apps: []*App{
			{
				ID: "axiom", Name: "Axiom", DefaultProvider: "axiom-oauth",
				Vendor:     Vendor{Name: "Axiom", Domains: []string{"axiom.co"}},
				Categories: []string{"observability"},
				Lifecycle:  Lifecycle{Status: "active"},
				Providers: []*Provider{{
					App: "axiom", ID: "axiom-oauth", Kind: KindVendorMCP,
					Transport: Transport{Kind: "http", URL: "https://mcp.axiom.co/mcp"},
					Auth:      Auth{Kind: AuthMCPOAuth},
					Quality:   Quality{Tier: "verified"},
					Lifecycle: ProviderLifecycle{Status: "active"},
				}},
			},
			{
				ID: "axiom-mcp", Name: "Axiom MCP", DefaultProvider: "axiom-key",
				Vendor:     Vendor{Name: "Axiom", Domains: []string{"axiom.co"}},
				Categories: []string{"observability", "logging"},
				Lifecycle:  Lifecycle{Status: "active"},
				Providers: []*Provider{{
					App: "axiom-mcp", ID: "axiom-key", Kind: KindVendorMCP,
					Transport: Transport{Kind: "http", URL: "https://mcp.axiom.co:443/mcp/"},
					Auth:      Auth{Kind: AuthAPIKey},
					Quality:   Quality{Tier: "listed"},
					Lifecycle: ProviderLifecycle{Status: "active"},
				}},
			},
			{
				ID: "grafana", Name: "Grafana", DefaultProvider: "rest",
				Vendor:     Vendor{Name: "Grafana Labs", Domains: []string{"grafana.com", "grafana.net"}},
				Categories: []string{"monitoring"},
				Lifecycle:  Lifecycle{Status: "active"},
				Providers: []*Provider{{
					App: "grafana", ID: "rest", Kind: KindREST,
					Transport: Transport{Kind: "http", URL: "https://{connectorsHost}/grafana/mcp"},
					Auth:      Auth{Kind: AuthAPIKey},
					Quality:   Quality{Tier: "listed"},
					Lifecycle: ProviderLifecycle{Status: "active"},
				}},
			},
			{
				ID: "grafana-mcp", Name: "Grafana MCP", DefaultProvider: "vendor-mcp",
				Vendor:     Vendor{Name: "Grafana Labs", Domains: []string{"grafana.com"}},
				Categories: []string{"monitoring"},
				Icon:       &Icon{Light: `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><path d="M1 1L23 23"/></svg>`},
				Lifecycle:  Lifecycle{Status: "active"},
				Providers: []*Provider{{
					App: "grafana-mcp", ID: "vendor-mcp", Kind: KindVendorMCP,
					Transport: Transport{Kind: "http", URL: "https://mcp.grafana.net/mcp"},
					Auth:      Auth{Kind: AuthMCPOAuth},
					Quality:   Quality{Tier: "verified"},
					Lifecycle: ProviderLifecycle{Status: "active"},
				}},
			},
			{
				ID: "github", Name: "GitHub", DefaultProvider: "remote",
				Vendor:    Vendor{Name: "GitHub", Domains: []string{"github.com"}},
				Lifecycle: Lifecycle{Status: "active"},
				Providers: []*Provider{{
					App: "github", ID: "remote", Kind: KindVendorMCP,
					Transport: Transport{Kind: "http", URL: "https://api.githubcopilot.com/mcp/"},
					Auth:      Auth{Kind: AuthOAuth2},
					Quality:   Quality{Tier: "verified"},
					Lifecycle: ProviderLifecycle{Status: "active"},
				}},
			},
			{
				ID: "github-remote-mcp", Name: "GitHub Remote MCP", DefaultProvider: "remote",
				Vendor:    Vendor{Name: "GitHub", Domains: []string{"github.com"}},
				Lifecycle: Lifecycle{Status: "active"},
				Providers: []*Provider{{
					App: "github-remote-mcp", ID: "remote", Kind: KindVendorMCP,
					Transport: Transport{Kind: "http", URL: "https://api.githubcopilot.com/mcp"},
					Auth:      Auth{Kind: AuthOAuth2},
					Quality:   Quality{Tier: "listed"},
					Lifecycle: ProviderLifecycle{Status: "active"},
				}},
			},
		},
	}

	if err := CheckDuplicates(cat); err == nil {
		t.Fatal("CheckDuplicates expected errors for axiom/grafana/github twins, got nil")
	} else {
		msg := err.Error()
		for _, want := range []string{"axiom-mcp", "grafana-mcp", "github-remote-mcp"} {
			if !strings.Contains(msg, want) {
				t.Errorf("CheckDuplicates error missing %q:\n%s", want, msg)
			}
		}
	}

	deduped, merges := Deduplicate(cat)
	if len(merges) != 3 {
		t.Fatalf("got %d merges, want 3: %+v", len(merges), merges)
	}
	if len(deduped.Apps) != 3 {
		t.Fatalf("got %d apps after dedup, want 3", len(deduped.Apps))
	}
	if err := CheckDuplicates(deduped); err != nil {
		t.Fatalf("deduplicated catalog still fails CheckDuplicates: %v", err)
	}

	// Axiom should carry both oauth and api_key providers.
	axiom := deduped.App("axiom")
	if axiom == nil || len(axiom.Providers) != 2 {
		t.Fatalf("axiom providers = %v, want 2 merged providers", axiom)
	}
	if axiom.Provider("axiom-key") == nil || axiom.Provider("axiom-key").App != "axiom" {
		t.Errorf("axiom-key should be reparented to axiom")
	}

	// Grafana should inherit the icon from grafana-mcp and carry both rest + vendor-mcp.
	grafana := deduped.App("grafana")
	if grafana == nil || len(grafana.Providers) != 2 {
		t.Fatalf("grafana providers = %v, want 2 merged providers", grafana)
	}
	if grafana.Icon == nil {
		t.Error("grafana should inherit icon from absorbed grafana-mcp")
	}

	// GitHub duplicate provider with exact same (kind, auth.kind, normalized URL) should be skipped.
	github := deduped.App("github")
	if github == nil || len(github.Providers) != 1 {
		t.Fatalf("github should skip exact duplicate provider, got %d providers", len(github.Providers))
	}
}

func TestSunsetTwinWithReplacedByIsAllowed(t *testing.T) {
	cat := &Catalog{
		Apps: []*App{
			{
				ID: "incident-io", Name: "incident.io", DefaultProvider: "mcp",
				Vendor:    Vendor{Name: "incident.io", Domains: []string{"incident.io"}},
				Lifecycle: Lifecycle{Status: "active"},
				Providers: []*Provider{{
					App: "incident-io", ID: "mcp", Kind: KindVendorMCP,
					Transport: Transport{Kind: "http", URL: "https://mcp.incident.io/mcp"},
					Lifecycle: ProviderLifecycle{Status: "active"},
				}},
			},
			{
				ID: "incident-io-mcp", Name: "incident.io MCP", DefaultProvider: "mcp",
				Vendor:    Vendor{Name: "incident.io", Domains: []string{"incident.io"}},
				Lifecycle: Lifecycle{Status: "sunset", SunsetAt: "2026-12-01", ReplacedBy: "incident-io"},
				Providers: []*Provider{{
					App: "incident-io-mcp", ID: "mcp", Kind: KindVendorMCP,
					Transport: Transport{Kind: "http", URL: "https://mcp.incident.io/mcp"},
					Lifecycle: ProviderLifecycle{Status: "sunset", SunsetAt: "2026-12-01"},
				}},
			},
		},
	}
	if err := CheckDuplicates(cat); err != nil {
		t.Fatalf("sunset twin with replacedBy should be allowed, got: %v", err)
	}
}

func TestCheckDuplicatesAllowsExplicitlyAllowlistedSharedMCPURL(t *testing.T) {
	cat := &Catalog{
		Apps: []*App{
			{
				ID:        "microsoft-outlook",
				Lifecycle: Lifecycle{Status: "active"},
				Providers: []*Provider{
					{
						App:       "microsoft-outlook",
						ID:        "workiq",
						Kind:      KindVendorMCP,
						Transport: Transport{Kind: "http", URL: "https://mcp.workiq.microsoft.com/mcp"},
						Lifecycle: ProviderLifecycle{Status: "active"},
					},
				},
			},
			{
				ID:        "microsoft-teams",
				Lifecycle: Lifecycle{Status: "active"},
				Providers: []*Provider{
					{
						App:       "microsoft-teams",
						ID:        "workiq",
						Kind:      KindVendorMCP,
						Transport: Transport{Kind: "http", URL: "https://mcp.workiq.microsoft.com/mcp"},
						Lifecycle: ProviderLifecycle{Status: "active"},
					},
				},
			},
		},
	}
	if err := CheckDuplicates(cat); err != nil {
		t.Fatalf("expected allowlisted shared MCP pair to pass CheckDuplicates, got %v", err)
	}
	if err := CheckSharedMCPURLs(cat); err != nil {
		t.Fatalf("expected allowlisted shared MCP pair to pass CheckSharedMCPURLs, got %v", err)
	}
}

func TestResolveAppAliasFollowsSunsetReplacedBy(t *testing.T) {
	cat := &Catalog{
		Apps: []*App{
			{ID: "grafana", Lifecycle: Lifecycle{Status: "active"}},
			{ID: "grafana-mcp", Lifecycle: Lifecycle{Status: "sunset", ReplacedBy: "grafana"}},
		},
	}
	resolved, chain := ResolveAppAlias(cat, "grafana-mcp")
	if resolved == nil || resolved.ID != "grafana" {
		t.Fatalf("expected grafana-mcp to resolve to grafana, got %+v", resolved)
	}
	if len(chain) != 1 || chain[0] != "grafana-mcp" {
		t.Fatalf("expected alias chain [grafana-mcp], got %v", chain)
	}
	direct, directChain := ResolveAppAlias(cat, "grafana")
	if direct == nil || direct.ID != "grafana" || len(directChain) != 0 {
		t.Fatalf("expected direct resolution for grafana, got %+v chain=%v", direct, directChain)
	}
}

// vendorMCPApp is an active app with one active vendor_mcp provider at url.
func vendorMCPApp(id, url string) *App {
	return &App{
		ID:        id,
		Lifecycle: Lifecycle{Status: "active"},
		Providers: []*Provider{{
			App:       id,
			ID:        "vendor-mcp",
			Kind:      KindVendorMCP,
			Transport: Transport{Kind: "http", URL: url},
			Lifecycle: ProviderLifecycle{Status: "active"},
		}},
	}
}

func TestCheckSharedMCPURLsRefusesANewSharedEndpoint(t *testing.T) {
	cat := &Catalog{Apps: []*App{
		vendorMCPApp("acme", "https://mcp.acme.example/mcp"),
		vendorMCPApp("acme-tickets", "https://MCP.acme.example:443/mcp/"),
	}}
	err := CheckSharedMCPURLs(cat)
	if err == nil {
		t.Fatal("two active apps on one vendor MCP endpoint passed the lint")
	}
	for _, want := range []string{"acme", "acme-tickets", "https://mcp.acme.example/mcp", "SharedMCPURLAllowlist"} {
		if !strings.Contains(err.Error(), want) {
			t.Errorf("lint error %q does not name %q", err, want)
		}
	}

	// Sunsetting the twin into the base app clears the finding.
	cat.Apps[1].Lifecycle = Lifecycle{Status: "sunset", SunsetAt: "2026-12-15", ReplacedBy: "acme"}
	if err := CheckSharedMCPURLs(cat); err != nil {
		t.Fatalf("a sunset twin still fails the lint: %v", err)
	}
}

func TestCheckSharedMCPURLsToleratesOnlyListedPendingTwins(t *testing.T) {
	cat := &Catalog{Apps: []*App{
		vendorMCPApp("sentry", "https://mcp.sentry.dev/mcp"),
		vendorMCPApp("sentry-mcp", "https://mcp.sentry.dev/mcp"),
	}}
	if err := CheckSharedMCPURLs(cat); err != nil {
		t.Fatalf("a pair listed in SharedMCPURLPendingConsolidation failed the lint: %v", err)
	}
	found := false
	for _, f := range FindDuplicates(cat) {
		if f.Reason == DuplicateReasonSharedMCPURL && f.CanonicalApp == "sentry" && f.DuplicateApp == "sentry-mcp" {
			found = true
		}
	}
	if !found {
		t.Fatal("FindDuplicates no longer reports a pending twin pair; the audit must keep showing it")
	}
	if got := StaleSharedMCPURLEntries(cat); !slices.Contains(got, "SharedMCPURLAllowlist microsoft-outlook/microsoft-teams") ||
		slices.Contains(got, "SharedMCPURLPendingConsolidation sentry/sentry-mcp") {
		t.Fatalf("StaleSharedMCPURLEntries = %v: want outlook/teams stale and sentry/sentry-mcp in use", got)
	}
}
