package config

import "testing"

func TestPreviousAdminTokenConfig(t *testing.T) {
	t.Setenv("AGENTCC_ADMIN_TOKEN", "0123456789abcdef0123456789abcdef")
	t.Setenv("AGENTCC_ADMIN_TOKEN_PREVIOUS", "fedcba9876543210fedcba9876543210")

	path := writeConfig(t, "admin:\n  token: \"${AGENTCC_ADMIN_TOKEN}\"\n")
	cfg, err := Load(path)
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if cfg.Admin.Token != "0123456789abcdef0123456789abcdef" {
		t.Fatalf("Admin.Token = %q, want current token", cfg.Admin.Token)
	}
	if cfg.Admin.PreviousToken != "fedcba9876543210fedcba9876543210" {
		t.Fatalf("Admin.PreviousToken = %q, want previous token", cfg.Admin.PreviousToken)
	}
}

func TestEmptyCurrentAdminTokenClearsConfiguredToken(t *testing.T) {
	t.Setenv("AGENTCC_ALLOW_INSECURE_ADMIN_TOKEN", "1")
	t.Setenv("AGENTCC_ADMIN_TOKEN", "")
	t.Setenv("AGENTCC_ADMIN_TOKEN_PREVIOUS", "")

	path := writeConfig(t, "admin:\n  token: \"0123456789abcdef0123456789abcdef\"\n")
	cfg, err := Load(path)
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if cfg.Admin.Token != "" {
		t.Fatalf("Admin.Token = %q, want empty when AGENTCC_ADMIN_TOKEN is explicitly empty", cfg.Admin.Token)
	}
}
