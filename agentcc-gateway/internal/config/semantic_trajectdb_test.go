package config

import (
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestSemanticTrajectDBConfigFromFileAndEnv(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.yaml")
	contents := "cache:\n  semantic:\n    backend: trajectdb\n    trajectdb:\n      url: http://trajectdb:4318\n      database: cache_db\n      table: agentcc_semantic_cache\n      timeout: 4s\n"
	if err := os.WriteFile(path, []byte(contents), 0o600); err != nil {
		t.Fatal(err)
	}
	cfg, err := Load(path)
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Cache.Semantic.Backend != "trajectdb" || cfg.Cache.Semantic.TrajectDB.URL != "http://trajectdb:4318" ||
		cfg.Cache.Semantic.TrajectDB.Database != "cache_db" || cfg.Cache.Semantic.TrajectDB.Table != "agentcc_semantic_cache" ||
		cfg.Cache.Semantic.TrajectDB.Timeout != 4*time.Second {
		t.Fatalf("unexpected TrajectDB config: %+v", cfg.Cache.Semantic)
	}

	t.Setenv("AGENTCC_CACHE_SEMANTIC_TRAJECTDB_URL", "http://127.0.0.1:14404")
	t.Setenv("AGENTCC_CACHE_SEMANTIC_TRAJECTDB_API_KEY", "test-key")
	t.Setenv("AGENTCC_CACHE_SEMANTIC_TRAJECTDB_DATABASE", "env_db")
	t.Setenv("AGENTCC_CACHE_SEMANTIC_TRAJECTDB_TABLE", "env_table")
	t.Setenv("AGENTCC_CACHE_SEMANTIC_TRAJECTDB_TIMEOUT", "7s")
	cfg, err = Load(path)
	if err != nil {
		t.Fatal(err)
	}
	got := cfg.Cache.Semantic.TrajectDB
	if got.URL != "http://127.0.0.1:14404" || got.APIKey != "test-key" || got.Database != "env_db" || got.Table != "env_table" || got.Timeout != 7*time.Second {
		t.Fatalf("environment did not override TrajectDB config: %+v", got)
	}
}
