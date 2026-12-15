package trajectory_test

import (
	"bytes"
	"flag"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"testing"

	"github.com/future-agi/future-agi/fi-collector/internal/trajectorycontract"
)

var updateContractFixtures = flag.Bool("update", false, "rewrite the shared trajectory contract fixtures")

// TestTrajectoryContractFixturesUpToDate regenerates the writer/reader contract
// fixtures from the real converter and fails when the committed files differ.
// Generate itself fails unless every extracted side reconstructs to the exact
// bytes the dedup-off path stores. The Python reader tests consume the same
// files, so a change to the envelope, hashes or previews fails both sides.
//
// Regenerate with:
//
//	go test ./pkg/trajectory -run TestTrajectoryContractFixturesUpToDate -update
func TestTrajectoryContractFixturesUpToDate(t *testing.T) {
	files, err := trajectorycontract.Generate()
	if err != nil {
		t.Fatalf("generate contract fixtures: %v", err)
	}
	dir := filepath.Join("..", "..", "..", filepath.FromSlash(trajectorycontract.FixtureDir))
	names := make([]string, 0, len(files))
	for name := range files {
		names = append(names, name)
	}
	sort.Strings(names)
	for _, name := range names {
		want := files[name]
		path := filepath.Join(dir, name)
		if *updateContractFixtures {
			if err := os.MkdirAll(dir, 0o755); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(path, want, 0o644); err != nil {
				t.Fatal(err)
			}
			continue
		}
		got, err := os.ReadFile(path)
		if err != nil {
			t.Fatalf("read %s: %v (regenerate with -update)", path, err)
		}
		if !bytes.Equal(got, want) {
			t.Errorf("%s drifted from the converter output; regenerate with "+
				"go test ./pkg/trajectory -run TestTrajectoryContractFixturesUpToDate -update "+
				"and keep the Python reader tests green", path)
		}
	}
}

// Check the original JSON bytes, not the characters produced by decoding them.
func TestTrajectoryContractCorpusCarriesUnicodeEscapes(t *testing.T) {
	for _, c := range trajectorycontract.Corpus() {
		if c.Name != "unicode_escape_sequences" {
			continue
		}
		if !c.WantInput || !c.WantOutput {
			t.Fatal("both sides of the unicode escape case must be extracted")
		}
		for _, escape := range []string{`\u00e9`, `\u00C9`, `\ud83d\ude80`, `\u2028`, `\u2029`, `\u0041\u002f`} {
			if !strings.Contains(c.Input, escape) {
				t.Errorf("input lost original JSON escape %q: %s", escape, c.Input)
			}
		}
		for _, escape := range []string{`\u00e9`, `\ud83d\ude00`, `\u2028`} {
			if !strings.Contains(c.Output, escape) {
				t.Errorf("output lost original JSON escape %q: %s", escape, c.Output)
			}
		}
		return
	}
	t.Fatal("missing unicode_escape_sequences corpus case")
}
