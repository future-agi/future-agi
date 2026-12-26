package main

import (
	"context"
	"fmt"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing/finalcost"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	ks "github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	keyscopeplugin "github.com/futureagi/agentcc-gateway/internal/plugins/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/plugins/spendguard"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/server"
)

// The settings of stopped streams and every plugin that counts a call after credits
// reach the calls that wait for their cost.
func TestLateCostsAreWired(t *testing.T) {
	cfg := config.DefaultConfig()
	keys := auth.NewKeyStore(cfg.Auth)
	client, _, err := redisstate.NewResilientClient(redisstate.Config{Address: "127.0.0.1:1", PoolSize: 12})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { client.Close() })
	d := &wiringDeps{cfg: cfg, redis: client, handlers: &server.Handlers{}, registry: &providers.Registry{}, plugins: []pipeline.Plugin{
		creditsplugin.New(true, keys), keyscopeplugin.New(keys, ks.NewSpend(nil)),
		budgetplugin.New(nil, nil, false, nil), agentbudget.New(agentbudget.Deps{}), spendguard.New(nil, nil),
	}}
	late := lateCosts(d)
	s := cfg.Managed.StoppedStreams
	if late.Payer == nil || late.Log == nil {
		t.Error("the cost of a call that waited is not logged")
	}
	if late.Store == nil || !slices.Equal(late.Lookups, s.CostLookups) || len(late.Lookups) == 0 || late.MaxLookups != s.MaxLookups ||
		late.Limits != (finalcost.Limits{Pending: s.MaxPending, PendingPerOrg: s.MaxPendingPerOrg}) {
		t.Errorf("late costs %+v, want the settings %+v", late, s)
	}
	if late.Marks == nil || late.Connections != 12 {
		t.Errorf("marks %v with %d connections, want those of the client, 12", late.Marks, late.Connections)
	}
	var names []string
	for _, b := range late.Bookers {
		names = append(names, b.Name())
	}
	if !slices.Equal(names, []string{"keyscope", "budget", "agentbudget", "spendguard"}) {
		t.Errorf("counted by %v", names)
	}
	if _, err := late.Cost(context.Background(), finalcost.Record{Provider: "none"}); err == nil {
		t.Error("a provider that is not configured told a cost")
	}
}

// lateCommands counts the commands about calls that wait for their cost.
type lateCommands struct{ n atomic.Int64 }

func (l *lateCommands) DialHook(next redis.DialHook) redis.DialHook { return next }
func (l *lateCommands) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return next
}

func (l *lateCommands) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		if strings.Contains(fmt.Sprint(cmd.Args()), "final_cost") {
			l.n.Add(1)
			return redis.Nil // the test Redis is shared
		}
		return next(ctx, cmd)
	}
}

// A gateway that serves nothing on credits has no call that waits: it asks Redis nothing.
func TestLateCostWorkerNeedsAManagedProvider(t *testing.T) {
	for name, sources := range map[string][]catalog.Source{"no managed provider": nil, "a managed provider": {{ProviderID: "managed-or", Type: "openrouter"}}} {
		t.Run(name, func(t *testing.T) {
			client, _ := seedRedis(t)
			asked := &lateCommands{}
			client.Redis().AddHook(asked)
			ctx, stop := context.WithCancel(context.Background())
			defer stop()
			cfg := config.DefaultConfig()
			d := &wiringDeps{cfg: cfg, keyStore: auth.NewKeyStore(cfg.Auth), redis: client, registry: &providers.Registry{}, catalogSources: sources}
			if err := initCredits(d); err != nil {
				t.Fatal(err)
			}
			d.ctx, d.handlers = ctx, &server.Handlers{}
			if err := d.startServerWiring(); err != nil {
				t.Fatal(err)
			}
			d.creditsPlugin.StartLateCosts(ctx)
			want := len(sources) > 0
			for range 100 { // the worker asks at once when it starts
				if time.Sleep(5 * time.Millisecond); want && asked.n.Load() > 0 {
					break
				}
			}
			if runs := d.creditsPlugin.LateCostWorker() != nil; runs != want || (asked.n.Load() > 0) != want {
				t.Errorf("a worker: %v, and it asked Redis %d times; want a worker: %v", runs, asked.n.Load(), want)
			}
		})
	}
}
