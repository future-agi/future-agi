package main

import (
	"os"
	"path/filepath"
	"testing"
)

func TestComputeAutoGOMEMLIMITFromCgroupAndMeminfo(t *testing.T) {
	t.Setenv("GOMEMLIMIT", "")
	dir := t.TempDir()
	cg2 := filepath.Join(dir, "memory.max")
	mi := filepath.Join(dir, "meminfo")

	// 4 GiB cgroup limit vs 16 GiB host RAM -> 80% of 4 GiB
	if err := os.WriteFile(cg2, []byte("4294967296\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(mi, []byte("MemTotal:       16777216 kB\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	got := computeAutoGOMEMLIMIT(cg2, "", mi)
	want := int64(4294967296) * 4 / 5
	if got != want {
		t.Fatalf("computeAutoGOMEMLIMIT = %d, want %d", got, want)
	}

	// Explicit GOMEMLIMIT env disables auto sizing
	t.Setenv("GOMEMLIMIT", "2GiB")
	if got := computeAutoGOMEMLIMIT(cg2, "", mi); got != 0 {
		t.Fatalf("expected 0 when GOMEMLIMIT is set, got %d", got)
	}
}
