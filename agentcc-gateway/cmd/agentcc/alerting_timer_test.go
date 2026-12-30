package main

import (
	"os"
	"strconv"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// One of several gateways can be idle while the others work, so only a gateway
// that is alone reports stopped traffic from its own counts. It is alone when it
// has no Redis client, also when the Redis settings cannot be used.
func TestStoppedTrafficIsWatchedByOneGatewayOrByAllTogether(t *testing.T) {
	db, _ := strconv.Atoi(os.Getenv("TEST_REDIS_DB"))
	for name, address := range map[string]string{"without Redis": "", "with Redis": os.Getenv("TEST_REDIS_ADDR")} {
		t.Run(name, func(t *testing.T) {
			var client *redisstate.Client
			if name == "with Redis" {
				if address == "" {
					t.Skip("TEST_REDIS_ADDR not set")
				}
				var err error
				if client, err = redisstate.NewClient(redisstate.Config{Address: address, DB: db}); err != nil {
					t.Fatal(err)
				}
				defer client.Close()
			}
			cfg := config.DefaultConfig()
			cfg.Alerting.Enabled = true
			p, err := buildAlertingPlugin(cfg, tenant.NewStore())
			if err != nil {
				t.Fatal(err)
			}
			watchStoppedTraffic(p, client, "test:")
			if alone, shared := p.WatchesQuiet(), p.WatchesShared(); alone != (client == nil) || shared != (client != nil) {
				t.Errorf("counts alone: %v, with the others: %v", alone, shared)
			}
			p.Close(t.Context())
			if p.WatchesQuiet() || p.WatchesShared() {
				t.Error("the timer runs on after Close")
			}
		})
	}
}
