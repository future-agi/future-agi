package config

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestMetricsTokenConfig(t *testing.T) {
	unsetEnv(t, adminTokenEnv...)
	unsetEnv(t, "AGENTCC_METRICS_TOKEN")
	path := writeConfig(t, "prometheus:\n  token: "+strongToken+"\n")
	check := func(want string) {
		t.Helper()
		cfg, err := Load(path)
		if err != nil {
			t.Fatal(err)
		}
		if cfg.Prometheus.Token != want || cfg.Prometheus.Enabled || cfg.Admin.Token != "" {
			t.Error("unexpected metrics token, metrics enablement or admin credential")
		}
		encoded, err := json.Marshal(cfg.Prometheus)
		if err != nil || strings.Contains(string(encoded), "token") || (want != "" && strings.Contains(string(encoded), want)) {
			t.Error("metrics token must be excluded from JSON")
		}
	}
	check(strongToken)
	t.Setenv("AGENTCC_METRICS_TOKEN", "env-"+strongToken)
	check("env-" + strongToken)
	t.Setenv("AGENTCC_METRICS_TOKEN", "")
	check("")
}

func TestMetricsTokenRejectsCredentialReuse(t *testing.T) {
	token, digest := triggerAdminConfigCredential(t)
	for _, tc := range []struct{ key, value string }{
		{"AGENTCC_ADMIN_TOKEN", token},
		{"AGENTCC_ADMIN_TOKEN_PREVIOUS", token},
		{"AGENTCC_CONTROL_PLANE_TOKEN", token},
		{"AGENTCC_INTERNAL_API_KEY", token},
		{"AGENTCC_TRIGGER_ADMIN_TOKEN_SHA256", digest},
		{"AGENTCC_TRIGGER_ADMIN_TOKEN_SHA256_NEXT", digest},
	} {
		t.Run(tc.key, func(t *testing.T) {
			triggerAdminConfigEnv(t)
			t.Setenv(tc.key, tc.value)
			t.Setenv("AGENTCC_METRICS_TOKEN", token)
			_, err := Load("")
			if err == nil || !strings.Contains(err.Error(), "prometheus.token") || strings.Contains(err.Error(), token) || strings.Contains(err.Error(), digest) {
				t.Error("expected a redacted credential reuse error")
			}
		})
	}
}
