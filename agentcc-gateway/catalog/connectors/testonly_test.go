package connectors

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/bundle"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

const testOnlyApp = `schema: "connector-manifest/v1#app"
id: staging-mock-key
version: 1.0.0
name: Mock key app (staging)
description: "Synthetic app for staging."
vendor:
  name: Staging mock
  domains: [staging.example.test]
eeCategory: productivity
group: other
categories: [productivity]
docsUrl: https://staging.example.test/_mock-connectors/mcp-key
defaultProvider: key
lifecycle: { status: test }
sources:
  - fact: vendor.domains
    url: https://staging.example.test/_mock-connectors/mcp-key
    fetchedAt: 2026-11-24
`

const testOnlyProvider = `schema: "connector-manifest/v1#provider"
app: staging-mock-key
id: key
version: 1.0.0
kind: vendor_mcp
publisher: vendor
vendorStatus: { label: unknown }
transport:
  kind: http
  url: https://staging.example.test/_mock-connectors/mcp-key
  era: auto
hosted: true
trusted: false
accountModes: [agent]
auth:
  kind: api_key
  credentialParts:
    - in: header
      name: Authorization
      prefix: "Bearer "
      secret: true
      label: API key
tools: { source: upstream_mcp, defaultPosture: ask }
pricing: { model: vendor_plan }
quality: { tier: listed, owner: connectors }
lifecycle: { status: test }
sources:
  - fact: transport.url
    url: https://staging.example.test/_mock-connectors/mcp-key
    fetchedAt: 2026-11-24
  - fact: auth.kind
    url: https://staging.example.test/_mock-connectors/mcp-key
    fetchedAt: 2026-11-24
  - fact: auth.credentialParts
    url: https://staging.example.test/_mock-connectors/mcp-key
    fetchedAt: 2026-11-24
x-omega: { oss: exclude }
`

func writeTestOnlyCatalog(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	app := filepath.Join(dir, "apps", "staging-mock-key")
	if err := os.MkdirAll(filepath.Join(app, "providers"), 0o755); err != nil {
		t.Fatal(err)
	}
	for path, content := range map[string]string{
		filepath.Join(app, "app.yaml"):              testOnlyApp,
		filepath.Join(app, "providers", "key.yaml"): testOnlyProvider,
	} {
		if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	return dir
}

// A catalog directory holding a test-only app is refused at load unless
// AGENTCC_ALLOW_TEST_CONNECTORS is exactly 1, with an error that names the
// app and the variable, so a gateway given such a directory does not start.
func TestLoadDirRefusesTestOnlyAppsUnlessAllowed(t *testing.T) {
	dir := writeTestOnlyCatalog(t)
	for _, value := range []string{"", "0", "true", "yes", "2"} {
		t.Setenv("AGENTCC_ALLOW_TEST_CONNECTORS", value)
		cat, err := LoadDir(dir)
		if err == nil || cat != nil {
			t.Fatalf("flag %q: LoadDir = %v, %v; want a refusal", value, cat, err)
		}
		for _, want := range []string{"staging-mock-key", "AGENTCC_ALLOW_TEST_CONNECTORS=1", "test-only"} {
			if !strings.Contains(err.Error(), want) {
				t.Errorf("flag %q: error does not mention %q:\n%v", value, want, err)
			}
		}
		if _, err := Load(dir); err == nil {
			t.Errorf("flag %q: Load(dir) accepted the directory", value)
		}
	}
}

func TestLoadDirAdmitsTestOnlyAppsWhenAllowed(t *testing.T) {
	dir := writeTestOnlyCatalog(t)
	t.Setenv("AGENTCC_ALLOW_TEST_CONNECTORS", "1")
	cat, err := LoadDir(dir)
	if err != nil {
		t.Fatalf("LoadDir with the flag at 1: %v", err)
	}
	app := cat.Records.App("staging-mock-key")
	if app == nil || app.Lifecycle.Status != "test" || app.Provider("key") == nil {
		t.Fatalf("the test-only app is not in the loaded catalog: %+v", app)
	}
}

// A directory with no test-only record loads whatever the flag says.
func TestLoadDirWithNoTestOnlyAppIgnoresTheFlag(t *testing.T) {
	dir := t.TempDir()
	src := filepath.Join("..", "..", "..", "e2e", "stack", "mcp-mock", "catalog")
	if _, err := os.Stat(src); err != nil {
		src = filepath.Join("..", "..", "internal", "connectorcatalog", "manifest", "testdata", "valid")
	}
	if err := os.CopyFS(dir, os.DirFS(src)); err != nil {
		t.Fatal(err)
	}
	for _, value := range []string{"", "1"} {
		t.Setenv("AGENTCC_ALLOW_TEST_CONNECTORS", value)
		if _, err := LoadDir(dir); err != nil {
			t.Fatalf("flag %q: %v", value, err)
		}
	}
}

// The embedded catalog never contains a test-only app, with the flag on or
// off, and neither does the bundle file it embeds.
func TestEmbeddedCatalogHasNoTestOnlyApp(t *testing.T) {
	for _, value := range []string{"", "1"} {
		t.Setenv("AGENTCC_ALLOW_TEST_CONNECTORS", value)
		cat, err := Embedded()
		if err != nil {
			t.Fatal(err)
		}
		for _, a := range cat.Records.Apps {
			if a.Lifecycle.Status == "test" {
				t.Errorf("the embedded catalog has the test-only app %s", a.ID)
			}
			for _, p := range a.Providers {
				if p.Lifecycle.Status == "test" {
					t.Errorf("the embedded catalog has the test-only provider %s/%s", a.ID, p.ID)
				}
			}
		}
	}
	if strings.Contains(string(BundleJSON), `"status": "test"`) {
		t.Error(`dist/catalog.json has a record with "status": "test"`)
	}
}

// What the embedded admission does with a bundle that carries a test-only
// app: refuses it, whatever the flag says. (The staging bundle is a catalog_dir
// and Django's copy, never the embedded one.) The bytes are a real bundle built
// from a directory holding one, passed through the function Embedded() uses.
func TestEmbeddedAdmissionRefusesABundleWithATestOnlyApp(t *testing.T) {
	dir := writeTestOnlyCatalog(t)
	t.Setenv("AGENTCC_ALLOW_TEST_CONNECTORS", "1")
	fsys := os.DirFS(dir)
	cat, err := manifest.LoadDir(fsys)
	if err != nil {
		t.Fatal(err)
	}
	b, err := bundle.Build(fsys, cat, nil, time.Date(2026, 11, 24, 0, 0, 0, 0, time.UTC),
		func() (string, error) { return strings.Repeat("a", 40), nil })
	if err != nil {
		t.Fatal(err)
	}
	data, err := b.Encode()
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(data), `"status": "test"`) {
		t.Fatal("the bundle built for the test does not carry a test-only record")
	}
	got, err := embeddedFrom(data)
	if err == nil || got != nil || !strings.Contains(err.Error(), "staging-mock-key") || !strings.Contains(err.Error(), "never part of the embedded catalog") {
		t.Fatalf("embeddedFrom = %v, %v; want a refusal naming the app", got, err)
	}
	if _, err := embeddedFrom([]byte(embeddedCatalogJSON)); err != nil {
		t.Fatalf("the real embedded bundle is refused: %v", err)
	}
}
