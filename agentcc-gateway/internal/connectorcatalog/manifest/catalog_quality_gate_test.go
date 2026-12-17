package manifest_test

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

func TestShippedCatalogRESTProvidersSatisfyHostKindSpecAndLivenessGates(t *testing.T) {
	cat, err := connectors.Embedded()
	if err != nil {
		t.Fatalf("connectors.Embedded(): %v", err)
	}
	if err := manifest.CheckL1(cat.Records); err != nil {
		t.Fatalf("embedded catalog failed CheckL1: %v", err)
	}

	rep := manifest.AuditQuality(cat.Records)
	if len(rep.RestSpecIssues) != 0 {
		t.Fatalf("expected 0 RestSpecIssues in shipped catalog, got %d (first: %s)", len(rep.RestSpecIssues), rep.RestSpecIssues[0])
	}

	activeREST := 0
	for _, app := range cat.Records.Apps {
		for _, p := range app.Providers {
			if p.Kind != manifest.KindREST || p.Lifecycle.Status == "sunset" || p.Lifecycle.Status == manifest.StatusTest {
				continue
			}
			activeREST++
			if p.HostKind != "vendor_saas" && p.HostKind != "self_hosted" {
				t.Errorf("active REST provider %s/%s missing explicit hostKind (got %q)", app.ID, p.ID, p.HostKind)
			}
			if p.HostKind == "self_hosted" {
				hasSel := false
				for _, cp := range p.Auth.CredentialParts {
					if cp.Kind == "host_selector" {
						hasSel = true
						break
					}
				}
				if !hasSel {
					t.Errorf("self_hosted active REST provider %s/%s lacks host_selector", app.ID, p.ID)
				}
			}
			if p.Upstream == nil || p.Upstream.Spec == nil || manifest.IsLikelyHTMLDocsURL(p.Upstream.Spec.URL) {
				t.Errorf("active REST provider %s/%s has missing or HTML/root upstream.spec.url", app.ID, p.ID)
			}
		}
	}
	if activeREST < 40 {
		t.Fatalf("expected >= 40 validated active REST providers, got %d", activeREST)
	}

	for _, mustBeSunset := range []string{
		"abacum",
		"woodpecker-ci",
		"woodpecker",
		"gerrit-code-review",
		"jfrog-artifactory",
		"yokoy",
		"wolfram-alpha",
		"dashlane-business",
		"bugcrowd",
		"adobe-workfront",
	} {
		app := cat.Records.App(mustBeSunset)
		if app == nil {
			continue
		}
		for _, p := range app.Providers {
			if p.Lifecycle.Status != "sunset" {
				t.Errorf("provider %s/%s should be sunset, got status=%q", mustBeSunset, p.ID, p.Lifecycle.Status)
			}
		}
	}

	for _, mustBeActive := range []string{
		"okta", "auth0", "jira", "confluence",
		"elasticsearch", "ghost-cms", "metabase", "woocommerce",
		"jenkins", "discourse", "coder-workspaces", "forgejo",
		"worldpay", "azure-devops", "dev-to",
		"brave-search", "openweather", "sec-edgar", "serper",
		"gmail", "shopify", "discord", "mailgun", "openai",
	} {
		app := cat.Records.App(mustBeActive)
		if app == nil || app.Lifecycle.Status != "active" {
			t.Errorf("expected app %q to be active in shipped catalog", mustBeActive)
		}
	}

	srcDir := filepath.Join("..", "..", "..", "catalog", "connectors")
	if _, err := os.Stat(filepath.Join(srcDir, "apps")); err == nil {
		diskCat, err := manifest.LoadDir(os.DirFS(srcDir))
		if err != nil {
			t.Fatalf("LoadDir(%s): %v", srcDir, err)
		}
		if err := manifest.CheckL1(diskCat); err != nil {
			t.Fatalf("source catalog CheckL1 failed: %v", err)
		}
	}
}
