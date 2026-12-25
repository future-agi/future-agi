package main

import (
	"context"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// What a call holds in Redis stays held for as long as the settings let a call run,
// as a request or as an async job, and never for less than budget.MinHoldTTL.
func TestHoldsInRedisLiveAsLongAsACallMayRun(t *testing.T) {
	for name, tc := range map[string]struct {
		set  func(*config.Config)
		want time.Duration
	}{
		"a request":        {func(c *config.Config) { c.Server.MaxRequestTimeout = 20 * time.Minute }, 20 * time.Minute},
		"an async job":     {func(c *config.Config) { c.Async.MaxJobTimeout = time.Hour }, time.Hour},
		"short calls only": {func(c *config.Config) { c.Server.MaxRequestTimeout = time.Minute }, budget.MinHoldTTL - time.Minute},
	} {
		t.Run(name, func(t *testing.T) {
			client, prefix := seedRedis(t)
			cfg := config.DefaultConfig()
			cfg.Server.MaxRequestTimeout = 5 * time.Minute
			tc.set(cfg)
			lives := func(what string) {
				t.Helper()
				ctx := context.Background()
				sets, err := client.Redis().Keys(ctx, prefix+"*:holdexp").Result()
				if err != nil || len(sets) != 1 {
					t.Fatalf("%s: %v (%v), want the holds of one", what, sets, err)
				}
				holds, err := client.Redis().ZRangeWithScores(ctx, sets[0], 0, -1).Result()
				if err != nil || len(holds) != 1 {
					t.Fatalf("%s: holds %v (%v), want one", what, holds, err)
				}
				if left := time.Until(time.UnixMilli(int64(holds[0].Score))); left <= tc.want || left > tc.want+time.Minute {
					t.Errorf("%s is held for %v, and a call may run %v", what, left.Round(time.Second), tc.want)
				}
				client.Redis().Del(ctx, sets[0])
			}

			cfg.Budgets = config.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly", Org: &config.BudgetLevelConfig{Limit: 10}}
			cfg.Video.Enabled = true // config-file budgets are shared then
			_, tracker := buildBudgetPlugin(cfg, tenant.NewStore(), redisstate.NewBudgetStore(client, prefix+"budget:"))
			if res, _ := tracker.ReserveBudget("", "", "", "m", nil, 1); !res.Allowed {
				t.Fatalf("the call is refused: %+v", res)
			}
			lives("a config-file budget")

			keys := auth.NewKeyStore(config.AuthConfig{Enabled: true, Keys: []config.AuthKeyConfig{
				{Name: "k1", Key: "sk-agentcc-long-call", KeyType: "managed", CreditBalance: 1}}})
			d := &wiringDeps{cfg: cfg, keyStore: keys, creditStore: redisstate.NewCreditStore(client, prefix+"credit:")}
			if err := initCredits(d); err != nil {
				t.Fatal(err)
			}
			rc := models.AcquireRequestContext()
			rc.Metadata["auth_key_id"], rc.Metadata["key_type"] = keys.List()[0].ID, "managed"
			if res := d.creditsPlugin.ProcessRequest(context.Background(), rc); res.Error != nil {
				t.Fatal(res.Error)
			}
			lives("a prepaid key")
		})
	}
}
