package config

import (
	"bytes"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func captureDefaultSlog(t *testing.T) *bytes.Buffer {
	t.Helper()
	var buf bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&buf, nil)))
	t.Cleanup(func() { slog.SetDefault(prev) })
	return &buf
}

func TestLoad_AuthEnabledByDefaultWithStartupWarning(t *testing.T) {
	unsetEnv(t, adminTokenEnv...)
	unsetEnv(t, "AGENTCC_AUTH_ENABLED", EnvInternalAPIKey, EnvDeploymentProfile)
	buf := captureDefaultSlog(t)

	path := filepath.Join(t.TempDir(), "config.yaml")
	if err := os.WriteFile(path, []byte("server:\n  port: 8080\n"), 0o600); err != nil {
		t.Fatalf("writing config: %v", err)
	}

	cfg, err := Load(path)
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if !cfg.Auth.Enabled {
		t.Fatal("Auth.Enabled = false, want true when auth.enabled is omitted")
	}
	if !strings.Contains(buf.String(), "authentication enabled by default") {
		t.Errorf("expected default-auth startup warning, got:\n%s", buf.String())
	}
}

func TestLoad_ExplicitAuthDisabledHonoredWithoutDefaultWarning(t *testing.T) {
	unsetEnv(t, adminTokenEnv...)
	unsetEnv(t, "AGENTCC_AUTH_ENABLED", EnvInternalAPIKey, EnvDeploymentProfile)
	buf := captureDefaultSlog(t)

	path := filepath.Join(t.TempDir(), "config.yaml")
	if err := os.WriteFile(path, []byte("auth:\n  enabled: false\n"), 0o600); err != nil {
		t.Fatalf("writing config: %v", err)
	}

	cfg, err := Load(path)
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if cfg.Auth.Enabled {
		t.Fatal("Auth.Enabled = true, want false when auth.enabled is explicitly false")
	}
	if strings.Contains(buf.String(), "authentication enabled by default") {
		t.Errorf("unexpected default-auth warning when auth.enabled=false:\n%s", buf.String())
	}
}

func TestLoad_EnvAuthDisabledHonoredWithoutDefaultWarning(t *testing.T) {
	unsetEnv(t, adminTokenEnv...)
	unsetEnv(t, EnvInternalAPIKey, EnvDeploymentProfile)
	t.Setenv("AGENTCC_AUTH_ENABLED", "false")
	buf := captureDefaultSlog(t)

	cfg, err := Load("")
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if cfg.Auth.Enabled {
		t.Fatal("Auth.Enabled = true, want false when AGENTCC_AUTH_ENABLED=false")
	}
	if strings.Contains(buf.String(), "authentication enabled by default") {
		t.Errorf("unexpected default-auth warning when AGENTCC_AUTH_ENABLED=false:\n%s", buf.String())
	}
}

func TestLoad_ExplicitAuthEnabledEmitsNoDefaultWarning(t *testing.T) {
	unsetEnv(t, adminTokenEnv...)
	unsetEnv(t, "AGENTCC_AUTH_ENABLED", EnvInternalAPIKey, EnvDeploymentProfile)
	buf := captureDefaultSlog(t)

	path := filepath.Join(t.TempDir(), "config.yaml")
	if err := os.WriteFile(path, []byte("auth:\n  enabled: true\n"), 0o600); err != nil {
		t.Fatalf("writing config: %v", err)
	}

	cfg, err := Load(path)
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if !cfg.Auth.Enabled {
		t.Fatal("Auth.Enabled = false, want true when auth.enabled=true")
	}
	if strings.Contains(buf.String(), "authentication enabled by default") {
		t.Errorf("unexpected default-auth warning when auth.enabled=true:\n%s", buf.String())
	}
}

func TestLoad_InternalKeyStillOverridesEnvAuthDisabled(t *testing.T) {
	unsetEnv(t, adminTokenEnv...)
	unsetEnv(t, EnvDeploymentProfile)
	t.Setenv("AGENTCC_AUTH_ENABLED", "false")
	t.Setenv(EnvInternalAPIKey, "test-internal-key")

	cfg, err := Load("")
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if !cfg.Auth.Enabled {
		t.Fatal("Auth.Enabled = false, want true when AGENTCC_INTERNAL_API_KEY is set")
	}
}
