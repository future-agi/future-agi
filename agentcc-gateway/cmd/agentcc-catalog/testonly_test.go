package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// addTestOnlyApp gives the copy a test-only app: close's records under another
// id, their lifecycle status test.
func (c *catalogCopy) addTestOnlyApp(t *testing.T) {
	t.Helper()
	read := func(rel string) string {
		data, err := os.ReadFile(filepath.Join(c.catalog, rel))
		if err != nil {
			t.Fatal(err)
		}
		return string(data)
	}
	app := strings.Replace(read("apps/close/app.yaml"), "\nid: close\n", "\nid: staging-mock-key\n", 1)
	app = strings.Replace(app, "lifecycle: { status: active }", "lifecycle: { status: test }", 1)
	prov := strings.Replace(read("apps/close/providers/close-mcp.yaml"), "\napp: close\n", "\napp: staging-mock-key\n", 1)
	prov = strings.Replace(prov, "lifecycle: { status: active }", "lifecycle: { status: test }", 1)
	for rel, content := range map[string]string{
		"apps/staging-mock-key/app.yaml":                 app,
		"apps/staging-mock-key/providers/close-mcp.yaml": prov,
	} {
		if err := writeFile(filepath.Join(c.catalog, rel), []byte(content)); err != nil {
			t.Fatal(err)
		}
	}
}

// build, check and check --sources-only refuse a catalog that holds a test-only
// record, naming it and the flag that admits it, and build writes nothing.
func TestTestOnlyRecordsAreRefusedByDefault(t *testing.T) {
	c := newCopy(t)
	c.addTestOnlyApp(t)
	for _, args := range [][]string{
		{"build", "--date", "2026-10-20", "--source-commit", testCommit},
		{"check"},
		{"check", "--sources-only"},
	} {
		out := c.run(t, 1, args...)
		for _, want := range []string{"staging-mock-key", "test-only", "--allow-test-apps"} {
			if !strings.Contains(out, want) {
				t.Errorf("%v: output does not mention %q:\n%s", args, want, out)
			}
		}
	}
	if _, err := os.Stat(filepath.Join(c.catalog, "dist")); err == nil {
		t.Error("a refused build wrote dist/")
	}
	if data, _ := os.ReadFile(c.django); strings.Contains(string(data), "staging-mock-key") {
		t.Error("a refused build wrote the test-only app into the Django copy")
	}
}

// With --allow-test-apps the bundle and the Django copy carry the app, and
// check agrees with them only when it is given the same flag.
func TestAllowTestAppsBuildsTheStagingBundle(t *testing.T) {
	c := newCopy(t)
	c.addTestOnlyApp(t)
	c.build(t, "--allow-test-apps")
	snap := c.snapshot(t)
	if !strings.Contains(snap["django:catalog.json"], `"id": "staging-mock-key"`) || snap["django:catalog.json"] != snap["dist/catalog.json"] {
		t.Fatal("the Django copy is not the bundle carrying the test-only app")
	}
	if !strings.Contains(snap["dist/catalog.json"], `"status": "test"`) {
		t.Fatal(`the bundle does not carry "status": "test"`)
	}
	c.run(t, 0, "check", "--allow-test-apps")
	c.run(t, 0, "check", "--allow-test-apps", "--sources-only")
	c.run(t, 1, "check")
}

// The repository's catalog builds and checks with no flag at all.
func TestRepoCatalogNeedsNoAllowTestApps(t *testing.T) {
	code, out := cli("check", "--sources-only", "--catalog", filepath.Join("..", "..", "catalog", "connectors"))
	if code != 0 {
		t.Fatalf("exit %d:\n%s", code, out)
	}
}
