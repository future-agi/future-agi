package mcp

import (
	"crypto/sha256"
	"encoding/hex"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// Omega EE copies the omega-ee-attach fixtures and refuses to pin a set whose
// files do not match SHA256SUMS, or whose digest the spec does not state. A
// fixture edit must therefore re-pin the set (validate.py --write-sums) and
// move the digest in the spec and the release notes with it.
func TestOmegaEEAttachSetCanBePinned(t *testing.T) {
	root := filepath.Join("..", "..", "..")
	fixtures := filepath.Join("..", "..", "scripts", "scenarios", "fixtures", "omega-ee-attach")
	read := func(path string) []byte {
		t.Helper()
		data, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		return data
	}
	digest := func(data []byte) string {
		sum := sha256.Sum256(data)
		return hex.EncodeToString(sum[:])
	}

	sums := read(filepath.Join(fixtures, "SHA256SUMS"))
	lines := strings.Split(strings.TrimSpace(string(sums)), "\n")
	if len(lines) < 10 {
		t.Fatalf("SHA256SUMS lists %d files, want the whole contract set", len(lines))
	}
	for _, line := range lines {
		want, file, ok := strings.Cut(line, "  ")
		if !ok {
			t.Fatalf("SHA256SUMS line %q is not \"<sha256>  <file>\"", line)
		}
		if got := digest(read(filepath.Join(fixtures, filepath.FromSlash(file)))); got != want {
			t.Errorf("%s changed without re-pinning: sha256 %s, SHA256SUMS says %s", file, got, want)
		}
	}

	set := "`sha256:" + digest(sums) + "`"
	for _, doc := range []string{"docs/gateway/connectors/omega-ee-attach.md", "docs/gateway/release-notes.md"} {
		if !strings.Contains(string(read(filepath.Join(root, filepath.FromSlash(doc)))), set) {
			t.Errorf("%s does not state the set digest %s", doc, set)
		}
	}
}
