package config

import (
	"strings"
	"testing"
	"time"
)

func TestBatchRetention(t *testing.T) {
	var unset BatchesConfig
	if got := unset.Retention(true); got != 24*time.Hour {
		t.Errorf("default outside the memory = %s, want 24h", got)
	}
	if got := unset.Retention(false); got != time.Hour {
		t.Errorf("default in memory = %s, want 1h", got)
	}
	t.Setenv(EnvBatchResultRetention, "72h")
	set := BatchesConfig{ResultRetention: time.Hour}
	set.loadEnv()
	if set.Retention(true) != 72*time.Hour || set.Retention(false) != 72*time.Hour {
		t.Errorf("with %s=72h: %s and %s", EnvBatchResultRetention, set.Retention(true), set.Retention(false))
	}
	t.Setenv(EnvBatchResultRetention, "3 days")
	set.loadEnv()
	if set.ResultRetention != 72*time.Hour {
		t.Errorf("a value that is no duration changed the setting to %s", set.ResultRetention)
	}
}

func TestBatchRetentionLimits(t *testing.T) {
	for d, ok := range map[time.Duration]bool{
		0: true, time.Minute: true, 720 * time.Hour: true,
		-time.Hour: false, time.Second: false, 721 * time.Hour: false,
	} {
		cfg := DefaultConfig()
		cfg.Batches.ResultRetention = d
		err := cfg.Validate()
		refused := err != nil && strings.Contains(err.Error(), "batches.result_retention")
		if refused == ok {
			t.Errorf("result_retention %s: %v, want accepted = %v", d, err, ok)
		}
	}
}
