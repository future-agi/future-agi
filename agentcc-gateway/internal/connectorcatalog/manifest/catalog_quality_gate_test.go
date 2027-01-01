package manifest_test

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
	"testing/fstest"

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
			if p.Upstream == nil || p.Upstream.Spec == nil || manifest.HasDisallowedHTMLDocsSpecURL(app.ID, p.ID, p.Upstream.Spec.URL) {
				t.Errorf("active REST provider %s/%s has missing or disallowed HTML/root upstream.spec.url (%v)", app.ID, p.ID, p.Upstream)
			}
		}
	}
	if activeREST < 39 {
		t.Fatalf("expected >= 39 active REST providers (26 spec-backed + 13 hand-curated), got %d", activeREST)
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
		"akeneo",
		"argocd",
		"backstage-spotify",
		"coder-workspaces",
		"dev-to",
		"discourse",
		"finix",
		"forgejo",
		"gitea",
		"harbor-registry",
		"jenkins",
		"marqeta",
		"moodle-lms",
		"openweather",
		"orthanc-dicom",
		"prometheus-api",
		"sec-edgar",
		"worldpay",
	} {
		app := cat.Records.App(mustBeSunset)
		if app == nil {
			continue
		}
		if app.Lifecycle.Status != "sunset" {
			t.Errorf("app %s should be sunset, got status=%q", mustBeSunset, app.Lifecycle.Status)
		}
		for _, p := range app.Providers {
			if p.Lifecycle.Status != "sunset" {
				t.Errorf("provider %s/%s should be sunset, got status=%q", mustBeSunset, p.ID, p.Lifecycle.Status)
			}
		}
	}

	for _, mustBeActive := range []string{
		"activecampaign", "adyen", "auth0", "azure-devops", "brave-search",
		"clockify", "confluence", "discord", "elasticsearch", "gcp-gcs",
		"gcp-pubsub", "ghost-cms", "gmail", "google-admin", "google-calendar",
		"google-chat", "google-contacts", "google-docs", "google-drive",
		"google-forms", "google-meet", "google-sheets", "google-slides",
		"google-tasks",
		"jira", "line", "mailgun", "mailjet", "metabase",
		"microsoft-excel", "microsoft-onedrive", "microsoft-onenote",
		"microsoft-outlook", "microsoft-planner", "microsoft-sharepoint",
		"microsoft-teams", "microsoft-todo",
		"okta", "openai", "printify", "sendgrid", "serper",
		"shipengine", "shopify", "spotify", "woocommerce",
	} {
		app := cat.Records.App(mustBeActive)
		if app == nil || app.Lifecycle.Status != "active" {
			t.Errorf("expected REST app %q to be active in shipped catalog", mustBeActive)
		}
	}
	for _, managedApp := range []string{"brave-search", "serper"} {
		app := cat.Records.App(managedApp)
		if app == nil {
			t.Fatalf("missing managed app %q in shipped catalog", managedApp)
		}
		mp := app.Provider("managed")
		if mp == nil || mp.Lifecycle.Status != "active" || mp.Version != "1.0.1" {
			t.Errorf("expected %s/managed@1.0.1 to remain active, got %+v", managedApp, mp)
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
		diskRep := manifest.AuditQuality(diskCat)
		if len(diskRep.RestSpecIssues) != 0 {
			t.Fatalf("expected 0 RestSpecIssues in source catalog, got %d (first: %s)", len(diskRep.RestSpecIssues), diskRep.RestSpecIssues[0])
		}
		for _, app := range diskCat.Apps {
			for _, p := range app.Providers {
				if p.Kind != manifest.KindREST || p.Lifecycle.Status == "sunset" || p.Lifecycle.Status == manifest.StatusTest {
					continue
				}
				if !p.HasSpecBacking() {
					t.Errorf("active REST provider %s/%s lacks a tools.yaml overlay or pinned spec under fixtures/spec/", app.ID, p.ID)
				}
				if p.Tools.Generated != "" && !p.HasToolsOverlay() {
					t.Errorf("active REST provider %s/%s declares tools.generated without tools.yaml", app.ID, p.ID)
				}
			}
		}
	}
}

func restFixtureGateCatalogFS(status string, withGenerated bool, extraFiles map[string]string) fstest.MapFS {
	appYAML := `schema: "connector-manifest/v1#app"
id: "acme"
version: "1.0.0"
name: "Acme"
description: "Acme test REST connector."
vendor:
  name: "Acme"
  domains: ["acme.test"]
eeCategory: "productivity"
group: "other"
categories: ["productivity"]
tags: ["acme"]
docsUrl: "https://docs.acme.test/api"
defaultProvider: "futureagi-rest"
lifecycle:
  status: "` + status + `"
sources:
  - fact: "vendor.domains"
    url: "https://docs.acme.test/api"
    fetchedAt: "2026-12-01"
`
	if status == "sunset" {
		appYAML = strings.Replace(appYAML, "  status: \"sunset\"\n", "  status: \"sunset\"\n  sunsetAt: \"2026-12-17\"\n", 1)
	}

	toolsBlock := `tools:
  source: "operations"
  defaultPosture: "ask"
  items:
    - name: "list_items"
      title: "List items"
      description: "List Acme items."
      annotations:
        readOnlyHint: true
        destructiveHint: false
        idempotentHint: true
        openWorldHint: true
      posture: "auto"
      operation:
        method: "GET"
        path: "/v1/items"
      inputSchema:
        type: "object"
        x-origin: "https://api.acme.test"
        additionalProperties: false
        properties: {}
      response:
        maxBytes: 65536
`
	if withGenerated {
		toolsBlock = `tools:
  source: "operations"
  defaultPosture: "ask"
  generated: "tools.generated.json"
`
	}

	lifecycleBlock := "lifecycle:\n  status: \"" + status + "\"\n"
	if status == "sunset" {
		lifecycleBlock += "  sunsetAt: \"2026-12-17\"\n"
	}

	providerYAML := `schema: "connector-manifest/v1#provider"
app: "acme"
id: "futureagi-rest"
version: "1.0.0"
kind: "rest"
hostKind: "vendor_saas"
publisher: "futureagi"
vendorStatus:
  label: "unknown"
transport:
  kind: "http"
  url: "https://{connectorsHost}/acme/mcp"
  variant: "streamable"
hosted: true
trusted: false
accountModes: ["agent"]
auth:
  kind: "api_key"
  credentialParts:
    - in: "header"
      name: "Authorization"
      prefix: "Bearer "
      secret: true
      label: "API key"
      help: "Acme API key."
      helpUrl: "https://docs.acme.test/auth"
  verify:
    tool: "list_items"
` + toolsBlock + `pricing:
  model: "vendor_plan"
upstream:
  spec:
    url: "https://api.acme.test/openapi.json"
    format: "openapi-3"
    sha256: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    licence: "Apache-2.0"
quality:
  tier: "listed"
  owner: "connectors"
` + lifecycleBlock + `sources:
  - fact: "upstream.spec"
    url: "https://api.acme.test/openapi.json"
    fetchedAt: "2026-12-01"
`

	fsys := fstest.MapFS{
		"apps/acme/app.yaml":                      &fstest.MapFile{Data: []byte(appYAML), Mode: 0o644},
		"apps/acme/providers/futureagi-rest.yaml": &fstest.MapFile{Data: []byte(providerYAML), Mode: 0o644},
	}
	if withGenerated {
		genJSON := `{
  "schema": "connector-manifest/v1#tools-generated",
  "spec": {
    "url": "https://api.acme.test/openapi.json",
    "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  },
  "tools": [
    {
      "name": "list_items",
      "title": "List items",
      "description": "List Acme items.",
      "annotations": {
        "readOnlyHint": true,
        "destructiveHint": false,
        "idempotentHint": true,
        "openWorldHint": true
      },
      "posture": "auto",
      "operation": {
        "method": "GET",
        "path": "/v1/items"
      },
      "inputSchema": {
        "type": "object",
        "x-origin": "https://api.acme.test",
        "additionalProperties": false,
        "properties": {}
      },
      "response": {
        "maxBytes": 65536
      }
    }
  ]
}
`
		fsys["apps/acme/providers/futureagi-rest/tools.generated.json"] = &fstest.MapFile{Data: []byte(genJSON), Mode: 0o644}
	}
	for rel, content := range extraFiles {
		fsys[rel] = &fstest.MapFile{Data: []byte(content), Mode: 0o644}
	}
	return fsys
}

func TestRestSpecFixtureGateRejectsUnbackedActiveProviders(t *testing.T) {
	cases := []struct {
		name          string
		status        string
		withGenerated bool
		extraFiles    map[string]string
		wantErrSubstr string
	}{
		{
			name:          "active inline REST provider without tools.yaml or fixtures/spec fails gate",
			status:        "active",
			withGenerated: false,
			wantErrSubstr: "has no tools.yaml overlay or fixtures/spec/ spec fixture",
		},
		{
			name:          "active REST provider with only non-spec cassette fixture fails gate",
			status:        "active",
			withGenerated: false,
			extraFiles: map[string]string{
				"apps/acme/providers/futureagi-rest/fixtures/cassettes/acme.calls.json": `{"calls":[]}`,
			},
			wantErrSubstr: "has no tools.yaml overlay or fixtures/spec/ spec fixture",
		},
		{
			name:          "active generated REST provider with spec fixture but no tools.yaml fails gate",
			status:        "active",
			withGenerated: true,
			extraFiles: map[string]string{
				"apps/acme/providers/futureagi-rest/fixtures/spec/acme.openapi.json": `{"openapi":"3.0.3"}`,
			},
			wantErrSubstr: "declares tools.generated (tools.generated.json) without a tools.yaml overlay",
		},
		{
			name:          "active inline REST provider with pinned fixtures/spec file passes gate",
			status:        "active",
			withGenerated: false,
			extraFiles: map[string]string{
				"apps/acme/providers/futureagi-rest/fixtures/spec/acme.openapi.json": `{"openapi":"3.0.3"}`,
			},
		},
		{
			name:          "active generated REST provider with tools.yaml and fixtures/spec passes gate",
			status:        "active",
			withGenerated: true,
			extraFiles: map[string]string{
				"apps/acme/providers/futureagi-rest/tools.yaml":                      "schema: connector-gen/rest-overlay/v1\n",
				"apps/acme/providers/futureagi-rest/fixtures/spec/acme.openapi.json": `{"openapi":"3.0.3"}`,
			},
		},
		{
			name:          "sunset REST provider without fixture or overlay is exempt",
			status:        "sunset",
			withGenerated: true,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			cat, err := manifest.LoadDir(restFixtureGateCatalogFS(tc.status, tc.withGenerated, tc.extraFiles))
			if err != nil {
				t.Fatalf("LoadDir: %v", err)
			}
			l1Err := manifest.CheckL1(cat)
			rep := manifest.AuditQuality(cat)
			if tc.wantErrSubstr == "" {
				if l1Err != nil {
					t.Fatalf("CheckL1 unexpected error: %v", l1Err)
				}
				if len(rep.RestSpecIssues) != 0 {
					t.Fatalf("AuditQuality RestSpecIssues = %v, want empty", rep.RestSpecIssues)
				}
				return
			}
			if l1Err == nil || !strings.Contains(l1Err.Error(), tc.wantErrSubstr) {
				t.Errorf("CheckL1 err = %v, want substring %q", l1Err, tc.wantErrSubstr)
			}
			joined := strings.Join(rep.RestSpecIssues, "\n")
			if !strings.Contains(joined, tc.wantErrSubstr) {
				t.Errorf("AuditQuality RestSpecIssues = %q, want substring %q", joined, tc.wantErrSubstr)
			}
		})
	}
}

func TestRestSpecQualityRejectsHTMLDocsURLsEvenWithToolsOverlay(t *testing.T) {
	overlayFiles := map[string]string{
		"apps/acme/providers/futureagi-rest/tools.yaml": "schema: connector-gen/rest-overlay/v1\n",
	}
	cases := []struct {
		name          string
		specURL       string
		extraFiles    map[string]string
		wantErrSubstr string
	}{
		{
			name:          "HTML docs URL with /docs/ path fails even with mirrored tools.yaml overlay",
			specURL:       "https://backstage.io/docs/features/software-catalog/software-catalog-api/",
			extraFiles:    overlayFiles,
			wantErrSubstr: "a mirrored tools.yaml overlay alone does not satisfy the spec requirement",
		},
		{
			name:          "HTML docs URL with configure-swagger under /docs/ fails with mirrored tools.yaml overlay",
			specURL:       "https://goharbor.io/docs/main/build-customize-contribute/configure-swagger/",
			extraFiles:    overlayFiles,
			wantErrSubstr: "a mirrored tools.yaml overlay alone does not satisfy the spec requirement",
		},
		{
			name:          "docs subdomain HTML page fails even with mirrored tools.yaml overlay",
			specURL:       "https://docs.moodle.org/dev/Web_services",
			extraFiles:    overlayFiles,
			wantErrSubstr: "a mirrored tools.yaml overlay alone does not satisfy the spec requirement",
		},
		{
			name:          "HTML docs URL without tools.yaml fails both HTML docs and spec backing checks",
			specURL:       "https://prometheus.io/docs/prometheus/latest/querying/api/",
			wantErrSubstr: "site root or HTML docs page",
		},
		{
			name:       "valid OpenAPI JSON URL with tools.yaml overlay passes",
			specURL:    "https://api.acme.test/openapi.json",
			extraFiles: overlayFiles,
		},
		{
			name:       "valid OpenAPI YAML URL on docs host with tools.yaml overlay passes",
			specURL:    "https://docs.acme.test/reference/openapi.yaml",
			extraFiles: overlayFiles,
		},
		{
			name:       "valid Google Discovery spec URL with tools.yaml overlay passes",
			specURL:    "https://acme.googleapis.com/$discovery/rest?version=v1",
			extraFiles: overlayFiles,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			fsys := restFixtureGateCatalogFS("active", true, tc.extraFiles)
			pf := fsys["apps/acme/providers/futureagi-rest.yaml"]
			pf.Data = []byte(strings.ReplaceAll(string(pf.Data), "https://api.acme.test/openapi.json", tc.specURL))
			gf := fsys["apps/acme/providers/futureagi-rest/tools.generated.json"]
			gf.Data = []byte(strings.ReplaceAll(string(gf.Data), "https://api.acme.test/openapi.json", tc.specURL))

			cat, err := manifest.LoadDir(fsys)
			if err != nil {
				t.Fatalf("LoadDir: %v", err)
			}
			l1Err := manifest.CheckL1(cat)
			rep := manifest.AuditQuality(cat)
			if tc.wantErrSubstr == "" {
				if l1Err != nil {
					t.Fatalf("CheckL1 unexpected error: %v", l1Err)
				}
				if len(rep.RestSpecIssues) != 0 {
					t.Fatalf("AuditQuality RestSpecIssues = %v, want empty", rep.RestSpecIssues)
				}
				return
			}
			if l1Err == nil || !strings.Contains(l1Err.Error(), tc.wantErrSubstr) {
				t.Errorf("CheckL1 err = %v, want substring %q", l1Err, tc.wantErrSubstr)
			}
			joined := strings.Join(rep.RestSpecIssues, "\n")
			if !strings.Contains(joined, tc.wantErrSubstr) {
				t.Errorf("AuditQuality RestSpecIssues = %q, want substring %q", joined, tc.wantErrSubstr)
			}
		})
	}
}
