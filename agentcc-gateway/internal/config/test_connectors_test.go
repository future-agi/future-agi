package config

import (
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// Only the value 1 admits test-only connector apps: a typo, "true", "yes",
// an empty value and an unset variable all leave them refused.
func TestAllowTestConnectorsOnlyForExactlyOne(t *testing.T) {
	if EnvAllowTestConnectors != "AGENTCC_ALLOW_TEST_CONNECTORS" {
		t.Fatalf("EnvAllowTestConnectors = %q", EnvAllowTestConnectors)
	}
	for _, tc := range []struct {
		value string
		set   bool
		want  bool
	}{
		{"", false, false},
		{"", true, false},
		{"0", true, false},
		{"true", true, false},
		{"yes", true, false},
		{" 1", true, false},
		{"1 ", true, false},
		{"11", true, false},
		{"1", true, true},
	} {
		if tc.set {
			t.Setenv(EnvAllowTestConnectors, tc.value)
		} else {
			t.Setenv(EnvAllowTestConnectors, "")
			os.Unsetenv(EnvAllowTestConnectors)
		}
		if got := AllowTestConnectors(); got != tc.want {
			t.Errorf("%s=%q (set %t): AllowTestConnectors() = %t, want %t", EnvAllowTestConnectors, tc.value, tc.set, got, tc.want)
		}
	}
}

// The flag that admits test-only apps is for staging only. No file under the
// repository's deploy trees (Helm, compose, standalone, distributed) sets or
// names it, so no production deploy can carry it. The scan runs over the tree
// at test time; it does not rely on a list of files.
func TestNoDeployFileNamesTheTestConnectorsFlag(t *testing.T) {
	repo, err := filepath.Abs(filepath.Join("..", "..", ".."))
	if err != nil {
		t.Fatal(err)
	}
	roots := []string{filepath.Join(repo, "deploy"), filepath.Join(repo, "agentcc-gateway", "deploy")}
	composeFiles, _ := filepath.Glob(filepath.Join(repo, "docker-compose*.yml"))
	for _, root := range roots {
		if info, err := os.Stat(root); err != nil || !info.IsDir() {
			t.Fatalf("%s is not a directory: the guard would scan nothing", root)
		}
	}
	if len(composeFiles) == 0 {
		t.Fatal("no docker-compose*.yml at the repository root: the guard would scan nothing")
	}
	var scanned int
	var hits []string
	scan := func(path string) {
		data, err := os.ReadFile(path)
		if err != nil {
			t.Errorf("read %s: %v", path, err)
			return
		}
		scanned++
		if strings.Contains(string(data), EnvAllowTestConnectors) {
			rel, _ := filepath.Rel(repo, path)
			hits = append(hits, rel)
		}
	}
	for _, root := range roots {
		err := filepath.WalkDir(root, func(path string, d fs.DirEntry, err error) error {
			if err != nil {
				return err
			}
			if d.IsDir() && (d.Name() == ".git" || d.Name() == "node_modules") {
				return fs.SkipDir
			}
			if d.Type().IsRegular() {
				scan(path)
			}
			return nil
		})
		if err != nil {
			t.Fatal(err)
		}
	}
	for _, f := range composeFiles {
		scan(f)
	}
	if scanned < 20 {
		t.Fatalf("the guard read only %d files; the deploy trees are larger than that", scanned)
	}
	if len(hits) > 0 {
		t.Errorf("%s appears in %s: the flag that admits test-only connector apps must never be set by a deploy file", EnvAllowTestConnectors, strings.Join(hits, ", "))
	}
}
