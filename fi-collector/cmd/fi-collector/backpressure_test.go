package main

import (
	"gopkg.in/yaml.v3"
	"io"
	"log/slog"
	"strings"
	"testing"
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

// TestTrajectoryEnableSettingsStart: dedup canary or on, a canary project list
// and the billing flag each start the collector. Dedup stays off unless it is
// set, and an invalid value still stops the collector.
func TestTrajectoryEnableSettingsStart(t *testing.T) {
	const project = "11111111-1111-4111-8111-111111111111"
	for _, tc := range []struct {
		name, mode string
		env        map[string]string
	}{
		{"default", "off", nil},
		{"explicit off", "off", map[string]string{"FI_TRAJECTORY_DEDUP_MODE": "off", "FI_COMPACT_SPAN_ATTRS": "false", "FI_BILL_DEDUPED_BYTES": "false"}},
		{"on", "on", map[string]string{"FI_TRAJECTORY_DEDUP_MODE": "on"}},
		{"canary with projects", "canary", map[string]string{"FI_TRAJECTORY_DEDUP_MODE": "canary", "FI_TRAJECTORY_DEDUP_PROJECTS": project}},
		{"on with the billing kill switch", "on", map[string]string{"FI_TRAJECTORY_DEDUP_MODE": "on", "FI_BILL_DEDUPED_BYTES": "false"}},
		{"projects alone", "off", map[string]string{"FI_TRAJECTORY_DEDUP_PROJECTS": project}},
		{"billing flag alone", "off", map[string]string{"FI_BILL_DEDUPED_BYTES": "true"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			for k, v := range tc.env {
				t.Setenv(k, v)
			}
			cfg := rootConfig{}
			cfg.Observed.Mode = "disabled"
			if err := applyEnvOverrides(slog.New(slog.NewTextHandler(io.Discard, nil)), &cfg); err != nil {
				t.Fatalf("%v must start the collector: %v", tc.env, err)
			}
			if string(cfg.Trajectory.Mode) != tc.mode {
				t.Fatalf("dedup mode %q, want %q", cfg.Trajectory.Mode, tc.mode)
			}
		})
	}
	for _, tc := range []struct{ key, value, want string }{
		{"FI_COMPACT_SPAN_ATTRS", "true", "no longer supported"},
		{"FI_TRAJECTORY_DEDUP_MODE", "shadow", "invalid FI_TRAJECTORY_DEDUP_MODE"},
		{"FI_TRAJECTORY_MAX_REUSE_AGE", "72h", "max_reuse_age"},
	} {
		t.Run(tc.key+"="+tc.value, func(t *testing.T) {
			t.Setenv(tc.key, tc.value)
			cfg := rootConfig{}
			cfg.Observed.Mode = "disabled"
			err := applyEnvOverrides(slog.New(slog.NewTextHandler(io.Discard, nil)), &cfg)
			if err == nil || !strings.Contains(err.Error(), tc.want) {
				t.Fatalf("expected refusal %q for %s=%s, got %v", tc.want, tc.key, tc.value, err)
			}
		})
	}
}
