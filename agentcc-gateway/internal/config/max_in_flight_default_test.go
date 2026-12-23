package config

import (
	"os"
	"path/filepath"
	"runtime"
	"testing"
)

// The admission gate is on by default, sized from the host, so a burst of
// thousands of concurrent requests is shed with 503 + Retry-After instead of
// piling up on Redis and failing valid keys.
func TestMaxInFlightDefaultsOnAndSizedFromHost(t *testing.T) {
	t.Setenv("AGENTCC_MAX_IN_FLIGHT", "")
	t.Setenv("AGENTCC_ADMIN_TOKEN", strongToken)
	cfg, err := Load("")
	if err != nil {
		t.Fatalf("Load error: %v", err)
	}
	want := max(runtime.GOMAXPROCS(0)*64, 512)
	if cfg.Server.MaxInFlight != want || want <= 0 {
		t.Fatalf("server.max_in_flight = %d, want %d (gate on by default)", cfg.Server.MaxInFlight, want)
	}
	if got := DefaultMaxInFlight(); got < 512 {
		t.Fatalf("DefaultMaxInFlight() = %d, want at least 512", got)
	}
}

func TestMaxInFlightEnvOverride(t *testing.T) {
	t.Setenv("AGENTCC_ADMIN_TOKEN", strongToken)
	t.Setenv("AGENTCC_MAX_IN_FLIGHT", "1500")
	cfg, err := Load("")
	if err != nil {
		t.Fatalf("Load error: %v", err)
	}
	if cfg.Server.MaxInFlight != 1500 {
		t.Fatalf("server.max_in_flight = %d, want 1500 from AGENTCC_MAX_IN_FLIGHT", cfg.Server.MaxInFlight)
	}

	// The variable wins over the file, and 0 turns the gate off.
	path := filepath.Join(t.TempDir(), "agentcc.yaml")
	if err := os.WriteFile(path, []byte("server:\n  max_in_flight: 3000\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("AGENTCC_MAX_IN_FLIGHT", "0")
	cfg, err = Load(path)
	if err != nil {
		t.Fatalf("Load error: %v", err)
	}
	if cfg.Server.MaxInFlight != 0 {
		t.Fatalf("server.max_in_flight = %d, want 0 from AGENTCC_MAX_IN_FLIGHT", cfg.Server.MaxInFlight)
	}
}

func TestMaxInFlightPerOrgDefaultsAndOverrides(t *testing.T) {
	if got := DefaultMaxInFlightPerOrg(512); got != 128 {
		t.Fatalf("DefaultMaxInFlightPerOrg(512) = %d, want 128", got)
	}
	if got := DefaultMaxInFlightPerOrg(2); got != 1 {
		t.Fatalf("DefaultMaxInFlightPerOrg(2) = %d, want 1", got)
	}
	if got := DefaultMaxInFlightPerOrg(1); got != 0 {
		t.Fatalf("DefaultMaxInFlightPerOrg(1) = %d, want 0", got)
	}
	if got := (ServerConfig{MaxInFlight: 512, MaxInFlightPerOrg: -1}).EffectiveMaxInFlightPerOrg(); got != 0 {
		t.Fatalf("EffectiveMaxInFlightPerOrg(disabled) = %d, want 0", got)
	}
	if got := (ServerConfig{MaxInFlight: 100, MaxInFlightPerOrg: 250}).EffectiveMaxInFlightPerOrg(); got != 100 {
		t.Fatalf("EffectiveMaxInFlightPerOrg(clamped) = %d, want 100", got)
	}

	for _, tc := range []struct{ limit, perOrg, want int }{
		{512, 0, 768}, {512, 64, 768}, {512, -1, 512}, {1, 0, 1}, {0, 0, 0}, {0, 64, 0},
	} {
		if got := (ServerConfig{MaxInFlight: tc.limit, MaxInFlightPerOrg: tc.perOrg}).MaxInFlightCeiling(); got != tc.want {
			t.Fatalf("MaxInFlightCeiling(%d, %d) = %d, want %d", tc.limit, tc.perOrg, got, tc.want)
		}
	}

	t.Setenv("AGENTCC_ADMIN_TOKEN", strongToken)
	t.Setenv("AGENTCC_MAX_IN_FLIGHT", "400")
	t.Setenv("AGENTCC_MAX_IN_FLIGHT_PER_ORG", "64")
	cfg, err := Load("")
	if err != nil {
		t.Fatalf("Load error: %v", err)
	}
	if cfg.Server.EffectiveMaxInFlightPerOrg() != 64 {
		t.Fatalf("EffectiveMaxInFlightPerOrg() = %d, want 64 from AGENTCC_MAX_IN_FLIGHT_PER_ORG", cfg.Server.EffectiveMaxInFlightPerOrg())
	}
}
