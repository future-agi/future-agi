package config

import (
	"os"
	"path/filepath"
	"testing"
)

func TestCacheMaxSizeBytesFromFileAndEnv(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.yaml")
	yaml := "cache:\n  max_size_bytes: 100\n  semantic:\n    max_size_bytes: 200\n"
	if err := os.WriteFile(path, []byte(yaml), 0o600); err != nil {
		t.Fatal(err)
	}
	check := func(exact, semantic int) {
		t.Helper()
		cfg, err := Load(path)
		if err != nil {
			t.Fatal(err)
		}
		if cfg.Cache.MaxSizeBytes != exact || cfg.Cache.Semantic.MaxSizeBytes != semantic {
			t.Errorf("max_size_bytes = %d, semantic %d, want %d and %d",
				cfg.Cache.MaxSizeBytes, cfg.Cache.Semantic.MaxSizeBytes, exact, semantic)
		}
	}
	check(100, 200)
	t.Setenv("AGENTCC_CACHE_MAX_SIZE_BYTES", "300")
	t.Setenv("AGENTCC_CACHE_SEMANTIC_MAX_SIZE_BYTES", "-1")
	check(300, -1)
}
