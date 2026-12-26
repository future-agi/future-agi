package main

import (
	"context"
	"log/slog"
	"strings"
	"time"

	"github.com/redis/go-redis/v9"

	ks "github.com/futureagi/agentcc-gateway/internal/keyscope"
	keyscopeplugin "github.com/futureagi/agentcc-gateway/internal/plugins/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// initKeyScope wires scoped keys' pipeline half (CN22c): the keyscope plugin
// (pre 21, right after auth; post 2, right after the cost plugin), which
// refuses a scoped key the key gate did not admit and holds each budgeted
// key's spend budget. With Redis the spend is one counter per key and period
// that every replica shares (<prefix>budget:<org>:agent_key:<key id>:<period
// start>); without it each replica counts its own. Once the server is built
// the plugin reports its refusals through the server's reporter, as the key
// gate does. Request auth off: no key is ever scoped, so nothing is wired.
func initKeyScope(d *wiringDeps) error {
	if !d.cfg.Auth.Enabled || d.keyStore == nil {
		return nil
	}
	var shared ks.SharedSpend
	if d.redis != nil {
		prefix := d.cfg.Redis.Prefix
		if prefix == "" {
			prefix = "agentcc:"
		}
		shared = redisstate.NewBudgetStore(d.redis, prefix+"budget:")
		warnEvictableGrantCounters(d.redis)
	} else if d.cfg.Redis.Enabled {
		// Redis is configured but failed its start-up check: a grant's
		// whole-life spend cannot be read here, so grants refuse; resetting
		// budgets count on this replica, as they do while Redis is down.
		shared = ks.UnreachableSpend{}
		slog.Warn("scoped key budgets cannot reach Redis: grant budgets refuse, others count on this replica")
	} else {
		slog.Warn("scoped key budgets have no Redis: each replica counts a key's spend on its own")
	}
	spend := ks.NewSpend(shared)
	d.keyScopeSpend = spend
	plugin := keyscopeplugin.New(d.keyStore, spend)
	d.plugins = append(d.plugins, plugin)
	d.afterServer(func() error {
		plugin.SetReporter(d.server.KeyScopeReporter())
		d.server.SetKeyScopeSpend(spend)
		return nil
	})
	return nil
}

// grantCountersEvictable reports whether a Redis maxmemory-policy may evict a
// key that has no TTL. A grant's whole-life counter has none, so an allkeys-*
// policy can drop it under memory pressure and the grant then reads zero
// spend. noeviction and volatile-* (which evict only keys with a TTL) keep it.
func grantCountersEvictable(policy string) bool {
	return strings.HasPrefix(policy, "allkeys-")
}

// warnEvictableGrantCounters warns at start-up when the budget Redis evicts
// keys without a TTL. CONFIG may be denied by a managed Redis: only a
// confirmed evicting policy warns, and start-up never needs admin rights.
func warnEvictableGrantCounters(c *redisstate.Client) {
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	var policy map[string]string
	_ = c.Do(func(r redis.UniversalClient) error {
		var err error
		policy, err = r.ConfigGet(ctx, "maxmemory-policy").Result()
		return err
	})
	if p := policy["maxmemory-policy"]; grantCountersEvictable(p) {
		slog.Warn("scoped key budgets: Redis maxmemory-policy can evict grant counters, which have no TTL; an evicted grant starts again from zero spend. Use noeviction or a volatile-* policy, with persistence (AOF or RDB)",
			"maxmemory_policy", p)
	}
}
