package config

import (
	"bytes"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"log/slog"
	"strings"
	"testing"
)

func triggerAdminConfigCredential(t *testing.T) (string, string) {
	t.Helper()
	raw := make([]byte, 32)
	if _, err := rand.Read(raw); err != nil {
		t.Fatal(err)
	}
	token := base64.RawURLEncoding.EncodeToString(raw)
	sum := sha256.Sum256([]byte(token))
	return token, hex.EncodeToString(sum[:])
}

func triggerAdminConfigEnv(t *testing.T) {
	t.Helper()
	unsetEnv(t, adminTokenEnv...)
	unsetEnv(t, EnvInternalAPIKey, "AGENTCC_TRIGGER_ADMIN_TOKEN_SHA256", "AGENTCC_TRIGGER_ADMIN_TOKEN_SHA256_NEXT")
	t.Setenv(EnvDeploymentProfile, "self-hosted")
	t.Setenv("AGENTCC_MCP_ENABLED", "false")
}

func TestLoadTriggerAdminDigests(t *testing.T) {
	_, current := triggerAdminConfigCredential(t)
	_, next := triggerAdminConfigCredential(t)
	_, override := triggerAdminConfigCredential(t)
	for _, tc := range []struct {
		name, file, current, next string
		env                       map[string]string
	}{
		{"disabled", "", "", "", nil},
		{"file", "admin:\n  trigger_admin_token_sha256: " + current + "\n  trigger_admin_token_sha256_next: " + next + "\n", current, next, nil},
		{"env", "", current, next, map[string]string{"AGENTCC_TRIGGER_ADMIN_TOKEN_SHA256": current, "AGENTCC_TRIGGER_ADMIN_TOKEN_SHA256_NEXT": next}},
		{"next only", "", "", next, map[string]string{"AGENTCC_TRIGGER_ADMIN_TOKEN_SHA256_NEXT": next}},
		{"empty env disables file digests", "admin:\n  trigger_admin_token_sha256: " + current + "\n  trigger_admin_token_sha256_next: " + next + "\n", "", "", map[string]string{"AGENTCC_TRIGGER_ADMIN_TOKEN_SHA256": "", "AGENTCC_TRIGGER_ADMIN_TOKEN_SHA256_NEXT": ""}},
		{"env overrides file", "admin:\n  trigger_admin_token_sha256: " + current + "\n  trigger_admin_token_sha256_next: " + next + "\n", override, current, map[string]string{"AGENTCC_TRIGGER_ADMIN_TOKEN_SHA256": override, "AGENTCC_TRIGGER_ADMIN_TOKEN_SHA256_NEXT": current}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			triggerAdminConfigEnv(t)
			for name, value := range tc.env {
				t.Setenv(name, value)
			}
			path := ""
			if tc.file != "" {
				path = writeConfig(t, tc.file)
			}
			cfg, err := Load(path)
			if err != nil {
				t.Fatal(err)
			}
			if cfg.Admin.TriggerAdminTokenSHA256 != tc.current || cfg.Admin.TriggerAdminTokenSHA256Next != tc.next {
				t.Error("effective digests do not match config/env precedence")
			}
			encoded, err := json.Marshal(cfg.Admin)
			if err != nil {
				t.Fatal(err)
			}
			if string(encoded) != "{}" {
				t.Error("admin credentials or digests are exposed by JSON serialization")
			}
		})
	}
}

func TestLoadTriggerAdminDigestsRejectInvalidWithoutEcho(t *testing.T) {
	token, digest := triggerAdminConfigCredential(t)
	for _, field := range []struct{ yaml, env string }{
		{"trigger_admin_token_sha256", "AGENTCC_TRIGGER_ADMIN_TOKEN_SHA256"},
		{"trigger_admin_token_sha256_next", "AGENTCC_TRIGGER_ADMIN_TOKEN_SHA256_NEXT"},
	} {
		for _, invalid := range []struct{ name, value string }{
			{"uppercase", strings.Repeat("A", 64)},
			{"short", digest[:63]},
			{"long", digest + "0"},
			{"nonhex", "g" + digest[1:]},
			{"padded", " " + digest + " "},
			{"plaintext", token},
		} {
			for _, source := range []string{"file", "env"} {
				t.Run(field.yaml+"/"+invalid.name+"/"+source, func(t *testing.T) {
					triggerAdminConfigEnv(t)
					// The existing development-only global token override cannot
					// relax the new digest format contract.
					t.Setenv(EnvAllowInsecureAdminToken, "true")
					var logs bytes.Buffer
					previous := slog.Default()
					slog.SetDefault(slog.New(slog.NewTextHandler(&logs, nil)))
					defer slog.SetDefault(previous)
					path := ""
					if source == "env" {
						t.Setenv(field.env, invalid.value)
					} else {
						path = writeConfig(t, "admin:\n  "+field.yaml+": \""+invalid.value+"\"\n")
					}
					_, err := Load(path)
					if err == nil {
						t.Fatal("invalid digest did not fail configuration load")
					}
					if !strings.Contains(err.Error(), "trigger_admin_token_sha256") {
						t.Error("validation error does not identify the trigger digest setting")
					}
					for _, secret := range []string{invalid.value, token, digest} {
						if strings.Contains(err.Error(), secret) || strings.Contains(logs.String(), secret) {
							t.Error("configuration diagnostics echo credential material")
						}
					}
				})
			}
		}
	}
}
