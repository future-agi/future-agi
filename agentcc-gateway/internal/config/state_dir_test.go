package config

import (
	"os"
	"path/filepath"
	"testing"
)

func TestStateDirSettings(t *testing.T) {
	file := filepath.Join(t.TempDir(), "config.yaml")
	if err := os.WriteFile(file, []byte("state_dir:\n  path: /from/file\n  max_mb: 10\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name, file string
		env        map[string]string
		path       string
		maxBytes   int64
	}{
		{name: "default", path: "", maxBytes: 4096 << 20},
		{name: "file", file: file, path: "/from/file", maxBytes: 10 << 20},
		{name: "environment over file", file: file, env: map[string]string{EnvStateDir: "/from/env", EnvStateDirMaxMB: "20"}, path: "/from/env", maxBytes: 20 << 20},
		{name: "an empty path turns it off", file: file, env: map[string]string{EnvStateDir: ""}, path: "", maxBytes: 10 << 20},
		{name: "not a number", file: file, env: map[string]string{EnvStateDirMaxMB: "2GB"}, path: "/from/file", maxBytes: 10 << 20},
	} {
		t.Run(tc.name, func(t *testing.T) {
			for name, value := range tc.env {
				t.Setenv(name, value)
			}
			cfg, err := Load(tc.file)
			if err != nil {
				t.Fatal(err)
			}
			if cfg.StateDir.Path != tc.path || cfg.StateDir.MaxBytes() != tc.maxBytes {
				t.Fatalf("path %q, max %d; want %q, %d", cfg.StateDir.Path, cfg.StateDir.MaxBytes(), tc.path, tc.maxBytes)
			}
		})
	}
}

func TestStateDirRefusesANegativeLimit(t *testing.T) {
	cfg := DefaultConfig()
	cfg.StateDir.MaxMB = -1
	if err := cfg.Validate(); err == nil {
		t.Fatal("Validate accepted max_mb -1")
	}
}
