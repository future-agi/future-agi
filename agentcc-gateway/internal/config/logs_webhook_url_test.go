package config

import (
	"strings"
	"testing"
)

// Request logs go to the control plane unless a dedicated logs webhook is
// configured, from the config file or AGENTCC_LOGS_WEBHOOK_URL.
func TestControlPlaneConfig_LogsWebhookBase(t *testing.T) {
	for _, tc := range []struct {
		name string
		cfg  ControlPlaneConfig
		want string
	}{
		{"falls back to the control plane", ControlPlaneConfig{URL: "http://backend:8000"}, "http://backend:8000"},
		{"blank override falls back", ControlPlaneConfig{URL: "http://backend:8000", LogsWebhookURL: "   "}, "http://backend:8000"},
		{"dedicated webhook", ControlPlaneConfig{URL: "http://backend:8000", LogsWebhookURL: " http://logs-webhook:8000 "}, "http://logs-webhook:8000"},
	} {
		if got := tc.cfg.LogsWebhookBase(); got != tc.want {
			t.Errorf("%s: LogsWebhookBase() = %q, want %q", tc.name, got, tc.want)
		}
	}
}

func TestLoadFromEnv_LogsWebhookURL(t *testing.T) {
	t.Setenv("AGENTCC_CONTROL_PLANE_URL", "http://backend:8000")
	t.Setenv("AGENTCC_ADMIN_TOKEN", strongToken)

	cfg, err := Load("")
	if err != nil {
		t.Fatalf("Load error: %v", err)
	}
	if cfg.ControlPlane.LogsWebhookURL != "" {
		t.Errorf("logs_webhook_url = %q, want empty by default", cfg.ControlPlane.LogsWebhookURL)
	}
	if got := cfg.ControlPlane.LogsWebhookBase(); got != "http://backend:8000" {
		t.Errorf("LogsWebhookBase() = %q, want the control plane URL", got)
	}

	t.Setenv("AGENTCC_LOGS_WEBHOOK_URL", "  http://backend-logs-webhook:8000  ")
	cfg, err = Load("")
	if err != nil {
		t.Fatalf("Load error: %v", err)
	}
	if got := cfg.ControlPlane.LogsWebhookBase(); got != "http://backend-logs-webhook:8000" {
		t.Errorf("LogsWebhookBase() = %q, want the dedicated webhook from env", got)
	}
}

// The logs webhook receives the webhook secret and every request log, so a
// URL that is not plain http(s), or that carries credentials, a query or a
// fragment, is refused at load time.
func TestLoadFromEnv_LogsWebhookURLRejectsUnsafeValues(t *testing.T) {
	t.Setenv("AGENTCC_CONTROL_PLANE_URL", "http://backend:8000")
	t.Setenv("AGENTCC_ADMIN_TOKEN", strongToken)
	for _, bad := range []string{
		"ftp://logs:21",
		"backend-logs-webhook:8000",
		"http://user:pass@logs:8000",
		"http://logs:8000/?token=x",
		"http://logs:8000/#frag",
		"http:///no-host",
	} {
		t.Run(bad, func(t *testing.T) {
			t.Setenv("AGENTCC_LOGS_WEBHOOK_URL", bad)
			_, err := Load("")
			if err == nil {
				t.Fatalf("Load accepted logs_webhook_url %q", bad)
			}
			if !strings.Contains(err.Error(), "logs_webhook_url") {
				t.Fatalf("error %q does not name logs_webhook_url", err)
			}
			if strings.Contains(err.Error(), "pass") || strings.Contains(err.Error(), "token=x") {
				t.Fatalf("error %q echoes the rejected URL", err)
			}
		})
	}
}
