package recognize

import (
	"go/build"
	"os/exec"
	"strings"
	"testing"
)

// The collector is a static, cgo-free binary. The phone matcher's library
// must not change that, so read the source of this package and of every
// non-standard package it imports, recursively, and fail on any file that
// imports "C". The parent scrubber package is checked on its own files: its
// other dependencies (pdata, gRPC) predate the phone matcher.
func TestPhoneDependenciesHaveNoCgo(t *testing.T) {
	ctxt := build.Default
	// With cgo disabled go/build would silently drop files that import "C"
	// instead of listing them in CgoFiles.
	ctxt.CgoEnabled = true
	if ctxt.GOROOT == "" {
		// A test binary built with -trimpath does not know its GOROOT, and
		// go/build needs it to run the go command that resolves modules.
		out, err := exec.Command("go", "env", "GOROOT").Output()
		if err != nil {
			t.Fatalf("cannot locate GOROOT: %v", err)
		}
		ctxt.GOROOT = strings.TrimSpace(string(out))
	}
	const module = "github.com/future-agi/future-agi/fi-collector/pkg/piiscrub"
	load := func(path string) *build.Package {
		t.Helper()
		pkg, err := ctxt.Import(path, ".", 0)
		if err != nil {
			t.Fatalf("cannot load %s: %v", path, err)
		}
		// The standard library is not walked: it is not what this checks.
		if !pkg.Goroot && len(pkg.CgoFiles) > 0 {
			t.Errorf("%s uses cgo in %v", path, pkg.CgoFiles)
		}
		return pkg
	}
	load(module)
	seen := map[string]bool{}
	var walk func(path string)
	walk = func(path string) {
		if seen[path] || path == "C" {
			return
		}
		seen[path] = true
		pkg := load(path)
		if pkg.Goroot {
			return
		}
		for _, imp := range pkg.Imports {
			walk(imp)
		}
	}
	walk(module + "/recognize")
	// Guard against a walk that silently stopped before the library.
	for _, path := range []string{"github.com/nyaruka/phonenumbers", "github.com/nyaruka/phonenumbers/gen"} {
		if !seen[path] {
			t.Errorf("%s is not among the scrubber's dependencies", path)
		}
	}
}
