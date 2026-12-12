package main

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/overlay"
)

func TestOME1882_CatalogRefusesSymlinkOutputAndInput(t *testing.T) {
	tmp := t.TempDir()
	outside := filepath.Join(tmp, "outside.txt")
	if err := os.WriteFile(outside, []byte("original"), 0o644); err != nil {
		t.Fatal(err)
	}
	root := filepath.Join(tmp, "catalog")
	if err := os.MkdirAll(filepath.Join(root, "dist"), 0o755); err != nil {
		t.Fatal(err)
	}
	linkOut := filepath.Join(root, "dist", "out.json")
	if err := os.Symlink(outside, linkOut); err != nil {
		t.Fatal(err)
	}
	if err := writeFile(linkOut, []byte("clobbered")); err == nil {
		t.Fatalf("writeFile followed output symlink %s", linkOut)
	}
	got, _ := os.ReadFile(outside)
	if string(got) != "original" {
		t.Fatalf("outside file was modified through symlink: %q", string(got))
	}

	// Linked input in manifest loader is rejected.
	inRoot := filepath.Join(tmp, "inputs")
	if err := os.MkdirAll(filepath.Join(inRoot, "apps", "demo"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outside, filepath.Join(inRoot, "apps", "demo", "app.yaml")); err != nil {
		t.Fatal(err)
	}
	if _, err := manifest.LoadDir(os.DirFS(inRoot)); err == nil {
		t.Fatalf("manifest.LoadDir accepted symlinked input")
	}
	if _, err := overlay.FindDocuments(os.DirFS(inRoot)); err == nil {
		t.Fatalf("overlay.FindDocuments accepted symlinked input")
	}
}
