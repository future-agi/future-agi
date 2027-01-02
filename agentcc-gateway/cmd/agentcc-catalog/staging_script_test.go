package main

import (
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
)

const (
	stagingScript  = "../../../scripts/connector-catalog/build-staging-mock.sh"
	stagingFixture = "../../../scripts/connector-catalog/testdata/staging-mock-sample"
	sampleBase     = "https://staging.example.test/_mock-connectors"
)

func buildCatalogTool(t *testing.T) string {
	t.Helper()
	bin := filepath.Join(t.TempDir(), "agentcc-catalog")
	cmd := exec.Command("go", "build", "-o", bin, ".")
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("go build: %v\n%s", err, out)
	}
	return bin
}

func runStagingScript(t *testing.T, bin, out, base string) (string, error) {
	t.Helper()
	cmd := exec.Command("bash", stagingScript)
	cmd.Env = append(os.Environ(), "MOCK_BASE_URL="+base, "OUT_DIR="+out, "AGENTCC_CATALOG_BIN="+bin)
	b, err := cmd.CombinedOutput()
	return string(b), err
}

func appIDs(t *testing.T, dir string) []string {
	t.Helper()
	entries, err := os.ReadDir(filepath.Join(dir, "apps"))
	if err != nil {
		t.Fatal(err)
	}
	var ids []string
	for _, e := range entries {
		if e.IsDir() {
			ids = append(ids, e.Name())
		}
	}
	return ids
}

// The staging build writes a gateway catalog directory (every real app plus
// the two mock apps, both test-only) and the matching Django bundle, from one
// input: the mock's public base URL. The directory loads in a gateway only
// with the flag at 1.
func TestStagingMockBuildWritesCatalogDirAndDjangoBundle(t *testing.T) {
	if testing.Short() {
		t.Skip("builds the whole catalog")
	}
	bin := buildCatalogTool(t)
	out := filepath.Join(t.TempDir(), "out")
	if msg, err := runStagingScript(t, bin, out, sampleBase); err != nil {
		t.Fatalf("script: %v\n%s", err, msg)
	}
	real := appIDs(t, filepath.Join("..", "..", "catalog", "connectors"))
	got := appIDs(t, filepath.Join(out, "catalog"))
	if len(got) != len(real)+2 {
		t.Fatalf("catalog dir has %d apps, want the %d real apps and 2 mock apps", len(got), len(real))
	}
	for _, id := range []string{"staging-mock-key", "staging-mock-oauth"} {
		if !contains(got, id) {
			t.Errorf("catalog dir has no app %s", id)
		}
	}
	django, err := os.ReadFile(filepath.Join(out, "django", "catalog.json"))
	if err != nil {
		t.Fatal(err)
	}
	bundleData, err := os.ReadFile(filepath.Join(out, "catalog", "dist", "catalog.json"))
	if err != nil {
		t.Fatal(err)
	}
	if string(django) != string(bundleData) {
		t.Error("the Django bundle is not the gateway catalog dir's bundle")
	}
	for _, want := range []string{`"id": "staging-mock-key"`, `"id": "staging-mock-oauth"`, sampleBase + "/mcp-key", sampleBase + "/mcp\""} {
		if !strings.Contains(string(django), want) {
			t.Errorf("the Django bundle does not contain %s", want)
		}
	}
	t.Setenv("AGENTCC_ALLOW_TEST_CONNECTORS", "")
	if _, err := connectors.LoadDir(filepath.Join(out, "catalog")); err == nil {
		t.Error("the staging catalog dir loaded with the flag unset")
	}
	t.Setenv("AGENTCC_ALLOW_TEST_CONNECTORS", "1")
	cat, err := connectors.LoadDir(filepath.Join(out, "catalog"))
	if err != nil {
		t.Fatalf("the staging catalog dir with the flag at 1: %v", err)
	}
	key := cat.Records.App("staging-mock-key")
	oauth := cat.Records.App("staging-mock-oauth")
	if key == nil || oauth == nil || key.Lifecycle.Status != "test" || oauth.Lifecycle.Status != "test" {
		t.Fatalf("mock apps %+v %+v are not both test-only", key, oauth)
	}
	if key.Name != "Mock key app (staging)" || oauth.Name != "Mock sign-in app (staging)" {
		t.Errorf("names %q, %q", key.Name, oauth.Name)
	}
	if kp := key.Provider("key"); kp == nil || kp.Auth.Kind != "api_key" || kp.Transport.URL != sampleBase+"/mcp-key" || kp.Lifecycle.Status != "test" {
		t.Errorf("key provider %+v", kp)
	}
	if op := oauth.Provider("mcp"); op == nil || op.Auth.Kind != "mcp_oauth" || op.Transport.URL != sampleBase+"/mcp" || op.Lifecycle.Status != "test" {
		t.Errorf("oauth provider %+v", op)
	}
	// The repository's own catalog and bundle are untouched.
	if _, err := os.Stat(filepath.Join("..", "..", "catalog", "connectors", "apps", "staging-mock-key")); err == nil {
		t.Error("the build wrote the mock app into the repository's catalog")
	}
}

// The committed fixture is the two mock apps as the script renders them for
// the sample base: the shape, and nothing else, is in the repository.
func TestStagingMockSampleFixtureIsWhatTheScriptRenders(t *testing.T) {
	if testing.Short() {
		t.Skip("builds the whole catalog")
	}
	bin := buildCatalogTool(t)
	out := filepath.Join(t.TempDir(), "out")
	if msg, err := runStagingScript(t, bin, out, sampleBase); err != nil {
		t.Fatalf("script: %v\n%s", err, msg)
	}
	var files int
	err := filepath.WalkDir(stagingFixture, func(p string, d fs.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return err
		}
		files++
		rel, _ := filepath.Rel(stagingFixture, p)
		want, err := os.ReadFile(p)
		if err != nil {
			return err
		}
		got, err := os.ReadFile(filepath.Join(out, "catalog", rel))
		if err != nil {
			t.Errorf("%s: %v", rel, err)
			return nil
		}
		if string(got) != string(want) {
			t.Errorf("%s differs from the fixture", rel)
		}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	if files != 4 {
		t.Errorf("the fixture has %d files, want 4 (two apps, two providers)", files)
	}
}

// A base URL that is not an http(s) URL with a path of its own is refused
// before anything is written.
func TestStagingMockBuildRefusesABadBaseURL(t *testing.T) {
	bin := buildCatalogTool(t)
	for _, base := range []string{"", "staging.example.test/_mock-connectors", "https://staging.example.test", "https://staging.example.test/",
		"https://staging.example.test/_mock-connectors?x=1", "ftp://staging.example.test/_mock-connectors", "https://staging.example.test/a b",
		"https://staging.example.test/a/./b", "https://staging.example.test/a/../b", "https://staging.example.test/__mock"} {
		out := filepath.Join(t.TempDir(), "out")
		msg, err := runStagingScript(t, bin, out, base)
		if err == nil {
			t.Errorf("MOCK_BASE_URL %q was accepted:\n%s", base, msg)
			continue
		}
		if !strings.Contains(msg, "MOCK_BASE_URL") {
			t.Errorf("MOCK_BASE_URL %q: the refusal does not name it:\n%s", base, msg)
		}
		if _, err := os.Stat(out); err == nil {
			t.Errorf("MOCK_BASE_URL %q: wrote %s", base, out)
		}
	}
}

func contains(list []string, s string) bool {
	for _, v := range list {
		if v == s {
			return true
		}
	}
	return false
}

// OUT_DIR is refused, with nothing created or removed, when it is the repository's
// catalog, holds it, or sits inside it.
func TestStagingMockBuildRefusesAnOutputDirAroundTheCatalog(t *testing.T) {
	bin := buildCatalogTool(t)
	repoCatalog, err := filepath.Abs(filepath.Join("..", "..", "catalog", "connectors"))
	if err != nil {
		t.Fatal(err)
	}
	gateway := filepath.Dir(filepath.Dir(repoCatalog))
	for _, out := range []string{repoCatalog, filepath.Join(repoCatalog, "new"), filepath.Join(gateway, "catalog"), gateway, filepath.Join(gateway, "..", "scripts")} {
		msg, err := runStagingScript(t, bin, out, sampleBase)
		if err == nil {
			t.Errorf("OUT_DIR %s was accepted:\n%s", out, msg)
		}
	}
	if _, err := os.Stat(filepath.Join(repoCatalog, "new")); err == nil {
		t.Error("a refused OUT_DIR was created inside the repository's catalog")
	}
	if _, err := os.Stat(filepath.Join(repoCatalog, "apps")); err != nil {
		t.Errorf("the repository's catalog lost its apps: %v", err)
	}
}
