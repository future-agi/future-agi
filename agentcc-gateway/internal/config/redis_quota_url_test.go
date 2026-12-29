package config

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestRedisQuotaURLFromEnvAndNeverInJSON(t *testing.T) {
	t.Setenv("AGENTCC_QUOTA_REDIS_URL", "")
	cfg, err := Load("")
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Redis.QuotaURL != "" {
		t.Fatalf("QuotaURL default = %q, want empty", cfg.Redis.QuotaURL)
	}

	const url = "redis://:synthetic-password@redis:6379/0"
	t.Setenv("AGENTCC_QUOTA_REDIS_URL", " "+url+"\n")
	if cfg, err = Load(""); err != nil {
		t.Fatal(err)
	}
	if cfg.Redis.QuotaURL != url {
		t.Fatalf("QuotaURL = %q, want %q", cfg.Redis.QuotaURL, url)
	}
	raw, err := json.Marshal(cfg.Redis)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(raw), "synthetic-password") {
		t.Fatalf("the settings as JSON carry the password: %s", raw)
	}
}
