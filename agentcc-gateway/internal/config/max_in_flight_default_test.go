package config

import (
	"os"
	"path/filepath"
	"runtime"
	"strconv"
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
	t.Setenv("AGENTCC_MAX_IN_FLIGHT_PER_ORG", "64")
	cfg, err := Load("")
	if err != nil {
		t.Fatalf("Load error: %v", err)
	}
	if cfg.Server.EffectiveMaxInFlightPerOrg() != 64 {
		t.Fatalf("EffectiveMaxInFlightPerOrg() = %d, want 64 from AGENTCC_MAX_IN_FLIGHT_PER_ORG", cfg.Server.EffectiveMaxInFlightPerOrg())
	}
}

// A limit an operator set is never exceeded, and brings no share by itself,
// also when it is the default's own number.
func TestMaxInFlightSetByAnOperatorIsTheCeiling(t *testing.T) {
	t.Setenv("AGENTCC_ADMIN_TOKEN", strongToken)
	def := DefaultMaxInFlight()
	same := strconv.Itoa(def)
	for _, tc := range []struct {
		name, file, env, perOrg string
		ceiling, share          int
	}{
		{"not set", "server:\n  port: 8080\n", "", "", def + def/2, def / 4},
		{"empty in the file", "server:\n  max_in_flight:\n", "", "", def + def/2, def / 4},
		{"not a number in the environment", "", "many", "", def + def/2, def / 4},
		{"not set, share set", "", "", "64", def + def/2, 64},
		{"file", "server:\n  max_in_flight: 1024\n", "", "", 1024, 0},
		{"environment", "", "1024", "", 1024, 0},
		{"file, the default's number", "server:\n  max_in_flight: " + same + "\n", "", "", def, 0},
		{"environment, the default's number", "", same, "", def, 0},
		{"file, share set", "server:\n  max_in_flight: 1024\n", "", "64", 1024, 64},
		{"both, the environment wins", "server:\n  max_in_flight: 1024\n", "2048", "", 2048, 0},
		{"both, off in the environment", "server:\n  max_in_flight: 1024\n", "0", "", 0, 0},
		{"both, not a number in the environment", "server:\n  max_in_flight: 1024\n", "many", "", 1024, 0},
		{"empty variable in the file", "server:\n  max_in_flight: ${UNSET_IN_FLIGHT}\n", "", "", def + def/2, def / 4},
		{"negative", "server:\n  max_in_flight: -1\n", "", "", -1, 0},
		{"off, share set", "server:\n  max_in_flight: 0\n", "", "64", 0, 64},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv("AGENTCC_MAX_IN_FLIGHT", tc.env)
			t.Setenv("AGENTCC_MAX_IN_FLIGHT_PER_ORG", tc.perOrg)
			path := filepath.Join(t.TempDir(), "agentcc.yaml")
			if err := os.WriteFile(path, []byte(tc.file), 0o600); err != nil {
				t.Fatal(err)
			}
			cfg, err := Load(path)
			if err != nil {
				t.Fatalf("Load error: %v", err)
			}
			if got := cfg.Server.MaxInFlightCeiling(); got != tc.ceiling {
				t.Errorf("MaxInFlightCeiling() = %d, want %d", got, tc.ceiling)
			}
			if got := cfg.Server.EffectiveMaxInFlightPerOrg(); got != tc.share {
				t.Errorf("EffectiveMaxInFlightPerOrg() = %d, want %d", got, tc.share)
			}
		})
	}
}
