package connectors

import (
	"fmt"
	"os"
	"os/exec"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/bundle"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

const startFixture = "AGENTCC_TEST_BUNDLE_START"

// startProcess runs one test of this binary in a process of its own, where
// nothing but the package's start has touched the bundle yet. env may give
// startFixture another value.
func startProcess(t *testing.T, test string, env ...string) (string, error) {
	t.Helper()
	cmd := exec.Command(os.Args[0], "-test.run=^"+test+"$", "-test.v")
	cmd.Env = append(append(os.Environ(), startFixture+"=1"), env...)
	out, err := cmd.CombinedOutput()
	return string(out), err
}

// A process that has read the bundle holds it packed, and one that has loaded
// the catalog holds its records besides, not the text they were read from.
func TestTheBundleIsKeptPacked(t *testing.T) {
	const mark = "heap in use: "
	if os.Getenv(startFixture) != "" {
		var started, loaded runtime.MemStats
		runtime.GC()
		runtime.ReadMemStats(&started)
		cat, err := Load("")
		if err != nil {
			t.Fatal(err)
		}
		runtime.GC()
		runtime.ReadMemStats(&loaded)
		runtime.KeepAlive(cat)
		fmt.Println(mark, started.HeapAlloc, loaded.HeapAlloc)
		return
	}
	out, err := startProcess(t, "TestTheBundleIsKeptPacked")
	if err != nil {
		t.Fatalf("%v\n%s", err, out)
	}
	_, rest, _ := strings.Cut(out, mark)
	var started, loaded int
	if _, err := fmt.Sscan(rest, &started, &loaded); err != nil {
		t.Fatalf("no heap sizes in %q", out)
	}
	unpacked := len(BundleJSON())
	t.Logf("in use: %d bytes after the start, %d with the catalog; unpacked the bundle has %d", started, loaded, unpacked)
	// The records take less than the text they were read from.
	if started > unpacked/2 || loaded-started > unpacked*3/2 {
		t.Fatal("the unpacked bundle is still held")
	}
}

// What the admission refuses besides records that are not valid.
func TestEmbeddedAdmissionRefusesARepeatedAndNoProvider(t *testing.T) {
	fsys := os.DirFS("../../internal/connectorcatalog/manifest/testdata/valid")
	cat, err := manifest.LoadDir(fsys)
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name, want string
		change     func(*bundle.Bundle)
	}{
		{"as built", "", func(*bundle.Bundle) {}},
		{"a provider twice", "is in the bundle twice", func(b *bundle.Bundle) { b.Providers = append(b.Providers, b.Providers[0]) }},
		{"no record", "holds no provider", func(b *bundle.Bundle) { b.Apps, b.Providers, b.Platforms = nil, nil, nil }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			b, err := bundle.Build(fsys, cat, nil, time.Date(2026, 11, 24, 0, 0, 0, 0, time.UTC),
				func() (string, error) { return strings.Repeat("a", 40), nil })
			if err != nil {
				t.Fatal(err)
			}
			tc.change(b)
			if b.SHA256, err = bundle.Digest(b.Apps, b.Providers, b.Platforms); err != nil {
				t.Fatal(err)
			}
			data, err := b.Encode()
			if err != nil {
				t.Fatal(err)
			}
			_, err = embeddedFrom(data)
			if tc.want == "" && err != nil {
				t.Fatal(err)
			}
			if tc.want != "" && (err == nil || !strings.Contains(err.Error(), tc.want)) {
				t.Fatalf("embeddedFrom = %v, want %q", err, tc.want)
			}
		})
	}
}
