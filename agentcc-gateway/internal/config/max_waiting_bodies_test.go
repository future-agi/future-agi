package config

import (
	"os"
	"path/filepath"
	"testing"
)

// Large bodies wait for their turn by default. The variable wins over the file,
// and an explicit 0 or a negative value stays: it turns the line off.
func TestMaxWaitingBodies(t *testing.T) {
	t.Setenv("AGENTCC_ADMIN_TOKEN", strongToken)
	for _, tc := range []struct {
		file, env string
		want      int
	}{
		{"", "", DefaultMaxWaitingBodies},
		{"server: {port: 8080}", "", DefaultMaxWaitingBodies},
		{"server: {max_waiting_bodies: 32}", "", 32},
		{"server: {max_waiting_bodies: 0}", "", 0},
		{"server: {max_waiting_bodies: -1}", "", -1},
		{"server: {max_waiting_bodies: 32}", "64", 64},
		{"server: {max_waiting_bodies: 32}", "0", 0},
		{"", "-1", -1},
	} {
		t.Setenv("AGENTCC_MAX_WAITING_BODIES", tc.env)
		path := filepath.Join(t.TempDir(), "config.yaml")
		if err := os.WriteFile(path, []byte(tc.file), 0o600); err != nil {
			t.Fatal(err)
		}
		cfg, err := Load(path)
		if err != nil {
			t.Fatalf("%q, %q: %v", tc.file, tc.env, err)
		}
		if got := cfg.Server.MaxWaitingBodies; got != tc.want {
			t.Errorf("file %q, variable %q: %d, want %d", tc.file, tc.env, got, tc.want)
		}
	}
}
