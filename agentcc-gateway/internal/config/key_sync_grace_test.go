package config

import (
	"strings"
	"testing"
)

// Unset, the new-key grace is left to the key store's default; it is not
// written into the config.
func TestKeySyncNewKeyGrace_UnsetUsesTheDefault(t *testing.T) {
	cfg, err := Load("")
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if cfg.Auth.KeySyncNewKeyGraceSeconds != nil {
		t.Errorf("KeySyncNewKeyGraceSeconds = %d, want unset", *cfg.Auth.KeySyncNewKeyGraceSeconds)
	}
}

// Every whole number of seconds from 0 to the maximum is taken from the
// environment, with surrounding space.
func TestKeySyncNewKeyGrace_FromEnv(t *testing.T) {
	for value, want := range map[string]int{
		"0":   0,
		"5":   5,
		" 30": 30,
		"300": MaxKeySyncNewKeyGraceSeconds,
	} {
		t.Run(value, func(t *testing.T) {
			t.Setenv(EnvKeySyncNewKeyGraceSeconds, value)
			cfg, err := Load("")
			if err != nil {
				t.Fatalf("Load: %v", err)
			}
			if got := cfg.Auth.KeySyncNewKeyGraceSeconds; got == nil || *got != want {
				t.Errorf("KeySyncNewKeyGraceSeconds = %v, want %d", got, want)
			}
		})
	}
}

// A grace that is not a whole number, or is out of bounds, fails startup
// rather than running with a grace nobody chose.
func TestKeySyncNewKeyGrace_FromEnvRefusesBadValues(t *testing.T) {
	for _, value := range []string{"301", "-1", "abc", "5s", "1.5", "99999999999999999999"} {
		t.Run(value, func(t *testing.T) {
			t.Setenv(EnvKeySyncNewKeyGraceSeconds, value)
			_, err := Load("")
			if err == nil || !strings.Contains(err.Error(), EnvKeySyncNewKeyGraceSeconds) {
				t.Fatalf("Load = %v, want a refusal naming %s", err, EnvKeySyncNewKeyGraceSeconds)
			}
		})
	}
}

// A config built in code is checked by Validate too.
func TestKeySyncNewKeyGrace_Validate(t *testing.T) {
	for seconds, wantErr := range map[int]bool{0: false, 5: false, 300: false, 301: true, -1: true} {
		cfg := DefaultConfig()
		cfg.Auth.KeySyncNewKeyGraceSeconds = &seconds
		if err := cfg.Validate(); (err != nil) != wantErr {
			t.Errorf("Validate with %d seconds = %v, want error: %v", seconds, err, wantErr)
		}
	}
}
