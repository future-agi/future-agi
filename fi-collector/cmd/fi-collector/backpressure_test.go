package main

import (
	"gopkg.in/yaml.v3"
	"io"
	"log/slog"
	"strings"
	"testing"
	"time"
)

func TestObsoletePendingRowBudgetIsRejected(t *testing.T) {
	for _, v := range []string{"0", "42", "-1", "invalid"} {
		t.Run(v, func(t *testing.T) {
			t.Setenv("FI_MAX_PENDING_ROWS", v)
			if err := applyEnvOverrides(slog.New(slog.NewTextHandler(io.Discard, nil)), &rootConfig{}); err == nil || !strings.Contains(err.Error(), "FI_INGEST_BUDGET_MIB") {
				t.Fatalf("obsolete row setting silently accepted: %v", err)
			}
		})
	}
}

func TestObsoleteYAMLRowBudgetIsRejected(t *testing.T) {
	for _, v := range []string{"0", "42", "-1"} {
		t.Run(v, func(t *testing.T) {
			var cfg rootConfig
			if err := yaml.Unmarshal([]byte("server:\n  max_pending_rows: "+v+"\n"), &cfg); err != nil {
				t.Fatal(err)
			}
			if err := applyEnvOverrides(slog.New(slog.NewTextHandler(io.Discard, nil)), &cfg); err == nil {
				t.Fatal("obsolete YAML row budget silently accepted")
			}
		})
	}
}

// A collector still configured for what was removed must not start as if it
// were not: its rows would go nowhere, or its bill would change.
func TestSettingsOfRemovedFeaturesAreRefused(t *testing.T) {
	discard := slog.New(slog.NewTextHandler(io.Discard, nil))
	for _, tc := range []struct{ key, value string }{
		{"FI_CH_URL", "http://trajectdb:8123"},
		{"FI_TRAJECTORY_DEDUP_MODE", "on"},
		{"FI_TRAJECTORY_DEDUP_MODE", "canary"},
		{"FI_TRAJECTORY_DEDUP_PROJECTS", "11111111-1111-1111-1111-111111111111"},
		{"FI_COMPACT_SPAN_ATTRS", "true"},
		{"FI_BILL_DEDUPED_BYTES", "true"},
	} {
		t.Run(tc.key+"="+tc.value, func(t *testing.T) {
			t.Setenv(tc.key, tc.value)
			if err := applyEnvOverrides(discard, &rootConfig{}); err == nil || !strings.Contains(err.Error(), tc.key) {
				t.Fatalf("%s=%s: err = %v, want a refusal naming it", tc.key, tc.value, err)
			}
		})
	}
	for _, block := range []string{"dedup_mode: canary", "bill_deduped_bytes: true"} {
		t.Run(block, func(t *testing.T) {
			var cfg rootConfig
			if err := yaml.Unmarshal([]byte("trajectory:\n  "+block+"\n"), &cfg); err != nil {
				t.Fatal(err)
			}
			if err := applyEnvOverrides(discard, &cfg); err == nil {
				t.Fatal("the YAML setting was accepted")
			}
		})
	}
	t.Run("off or replaced", func(t *testing.T) {
		t.Setenv("FI_CH_URL", "http://trajectdb:8123")
		t.Setenv("FI_TRAJECTDB_URL", "http://trajectdb:4318")
		t.Setenv("FI_TRAJECTORY_DEDUP_MODE", "off")
		t.Setenv("FI_COMPACT_SPAN_ATTRS", "false")
		t.Setenv("FI_BILL_DEDUPED_BYTES", "false")
		var cfg rootConfig
		// The block older config files carry.
		if err := yaml.Unmarshal([]byte("trajectory:\n  dedup_mode: off\n  canary_projects: []\n  seen_redis: \"on\"\n"), &cfg); err != nil {
			t.Fatal(err)
		}
		if err := applyEnvOverrides(discard, &cfg); err != nil {
			t.Fatalf("harmless leftovers were refused: %v", err)
		}
	})
}

func TestBatchMaxAgeEnvOverride(t *testing.T) {
	discard := slog.New(slog.NewTextHandler(io.Discard, nil))

	t.Run("unset preserves configured default", func(t *testing.T) {
		cfg := rootConfig{}
		cfg.Server.BatchMaxAge = 5 * time.Second
		if err := applyEnvOverrides(discard, &cfg); err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if cfg.Server.BatchMaxAge != 5*time.Second {
			t.Fatalf("BatchMaxAge = %v, want 5s", cfg.Server.BatchMaxAge)
		}
	})

	t.Run("positive duration overrides default", func(t *testing.T) {
		t.Setenv("FI_BATCH_MAX_AGE", "200ms")
		cfg := rootConfig{}
		cfg.Server.BatchMaxAge = 5 * time.Second
		if err := applyEnvOverrides(discard, &cfg); err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if cfg.Server.BatchMaxAge != 200*time.Millisecond {
			t.Fatalf("BatchMaxAge = %v, want 200ms", cfg.Server.BatchMaxAge)
		}
	})

	for _, bad := range []string{"0s", "-100ms", "not-a-duration", "200"} {
		t.Run("invalid_"+bad, func(t *testing.T) {
			t.Setenv("FI_BATCH_MAX_AGE", bad)
			cfg := rootConfig{}
			cfg.Server.BatchMaxAge = 5 * time.Second
			if err := applyEnvOverrides(discard, &cfg); err != nil {
				t.Fatalf("unexpected error: %v", err)
			}
			if cfg.Server.BatchMaxAge != 5*time.Second {
				t.Fatalf("invalid %q overwrote BatchMaxAge to %v", bad, cfg.Server.BatchMaxAge)
			}
		})
	}
}
