package manifest

import (
	"os"
	"reflect"
	"strings"
	"testing"
	"testing/fstest"
)

// stagingFixture is the valid fixture plus a test-only copy of close, which
// has one provider: both its app record and its provider say lifecycle test.
func stagingFixture(t *testing.T) fstest.MapFS {
	t.Helper()
	fsys := fixture(t)
	cloneApp(t, fsys, "close", "staging-mock-key")
	edit(t, fsys, "apps/staging-mock-key/app.yaml", "lifecycle: { status: active }", "lifecycle: { status: test }")
	edit(t, fsys, "apps/staging-mock-key/providers/close-mcp.yaml", "lifecycle: { status: active }", "lifecycle: { status: test }")
	return fsys
}

// A record can be marked test-only with lifecycle status test, on an app and
// on a provider; the schema and L0 accept it, and TestOnly names each such
// record, apps first, in id order.
func TestLifecycleStatusTestMarksTestOnlyRecords(t *testing.T) {
	cat := mustLoad(t, stagingFixture(t))
	got := TestOnly(cat)
	want := []string{"app staging-mock-key", "provider staging-mock-key/close-mcp"}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("TestOnly = %q, want %q", got, want)
	}
	if got := TestOnly(mustLoad(t, fixture(t))); len(got) != 0 {
		t.Fatalf("TestOnly on a catalog with no test record = %q, want none", got)
	}
}

// A provider alone can be test-only, under an app that is not.
func TestLifecycleStatusTestOnAProviderAlone(t *testing.T) {
	fsys := fixture(t)
	edit(t, fsys, "apps/close/providers/close-mcp.yaml", "lifecycle: { status: active }", "lifecycle: { status: test }")
	got := TestOnly(mustLoad(t, fsys))
	want := []string{"provider close/close-mcp"}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("TestOnly = %q, want %q", got, want)
	}
}

// The schema file and the Go definitions agree: the JSON schema's
// lifecycleStatus enum lists test, as the Go one does.
func TestSchemaFileListsStatusTest(t *testing.T) {
	data, err := os.ReadFile(repoCatalogRoot + "/schema/connector-manifest.v1.json")
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(data), `"lifecycleStatus": { "enum": ["active", "deprecated", "sunset", "test"] }`) {
		t.Fatal("schema/connector-manifest.v1.json lifecycleStatus does not list test")
	}
}

// The repository's own catalog has no test-only record: staging's two mock
// apps are built at deploy time and never committed to it.
func TestRepoCatalogHasNoTestOnlyRecord(t *testing.T) {
	cat, err := validateRepoCatalog(os.DirFS(repoCatalogRoot))
	if err != nil {
		t.Fatal(err)
	}
	if got := TestOnly(cat); len(got) != 0 {
		t.Fatalf("catalog/connectors has test-only records: %q", got)
	}
}
