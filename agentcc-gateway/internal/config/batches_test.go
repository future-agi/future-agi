package config

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestBatchRetention(t *testing.T) {
	var unset BatchesConfig
	if got := unset.Retention(true); got != 24*time.Hour {
		t.Errorf("default outside the memory = %s, want 24h", got)
	}
	if got := unset.Retention(false); got != time.Hour {
		t.Errorf("default in memory = %s, want 1h", got)
	}
	t.Setenv(EnvBatchResultRetention, "72h")
	set := BatchesConfig{ResultRetention: time.Hour}
	set.loadEnv()
	if set.Retention(true) != 72*time.Hour || set.Retention(false) != 72*time.Hour {
		t.Errorf("with %s=72h: %s and %s", EnvBatchResultRetention, set.Retention(true), set.Retention(false))
	}
}

// The gateway does not start with another time than the one in its environment.
func TestBatchRetentionRefusesABadEnvironment(t *testing.T) {
	for _, v := range []string{"0", "0s", "7d", "3 days", "30s", "721h", "-1h"} {
		t.Setenv(EnvBatchResultRetention, v)
		if _, err := Load(""); err == nil || !strings.Contains(err.Error(), EnvBatchResultRetention) {
			t.Errorf("with %q the settings load with %v, want an error that names the setting", v, err)
		}
	}
	for _, v := range []string{"", " ", "1m", "720h"} {
		t.Setenv(EnvBatchResultRetention, v)
		if _, err := Load(""); err != nil {
			t.Errorf("with %q: %v", v, err)
		}
	}
}

// The gateway loads its settings with Load: the environment wins over the file.
func TestBatchRetentionIsLoaded(t *testing.T) {
	file := filepath.Join(t.TempDir(), "config.yaml")
	if err := os.WriteFile(file, []byte("batches:\n  result_retention: 48h\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	load := func(path string) time.Duration {
		t.Helper()
		cfg, err := Load(path)
		if err != nil {
			t.Fatal(err)
		}
		return cfg.Batches.Retention(true)
	}
	t.Setenv(EnvBatchResultRetention, "")
	if got := load(file); got != 48*time.Hour {
		t.Errorf("from the file = %s, want 48h", got)
	}
	t.Setenv(EnvBatchResultRetention, "72h")
	if a, b := load(file), load(""); a != 72*time.Hour || b != 72*time.Hour {
		t.Errorf("with %s=72h = %s over the file and %s without one, want 72h", EnvBatchResultRetention, a, b)
	}
}

func TestBatchRetentionLimits(t *testing.T) {
	for d, ok := range map[time.Duration]bool{
		0: true, time.Minute: true, 720 * time.Hour: true,
		-time.Hour: false, time.Second: false, 721 * time.Hour: false,
	} {
		cfg := DefaultConfig()
		cfg.Batches.ResultRetention = d
		err := cfg.Validate()
		refused := err != nil && strings.Contains(err.Error(), "batches.result_retention")
		if refused == ok {
			t.Errorf("result_retention %s: %v, want accepted = %v", d, err, ok)
		}
	}
}
