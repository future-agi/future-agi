package main

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// One of several gateways can be idle while the others work, so only a gateway
// that is alone reports stopped traffic by itself.
func TestStoppedTrafficIsWatchedOnlyWithoutRedis(t *testing.T) {
	for _, redis := range []bool{false, true} {
		cfg := config.DefaultConfig()
		cfg.Alerting.Enabled = true
		cfg.Redis.Enabled = redis
		p, err := buildAlertingPlugin(cfg, tenant.NewStore())
		if err != nil {
			t.Fatal(err)
		}
		if got := p.WatchesQuiet(); got == redis {
			t.Errorf("with Redis %v, the timer runs: %v", redis, got)
		}
		p.StopQuiet()
		if p.WatchesQuiet() {
			t.Error("the timer runs on after StopQuiet")
		}
	}
}
