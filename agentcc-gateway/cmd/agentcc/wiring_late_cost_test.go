package main

import (
	"context"
	"slices"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing/finalcost"
	"github.com/futureagi/agentcc-gateway/internal/config"
	ks "github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	keyscopeplugin "github.com/futureagi/agentcc-gateway/internal/plugins/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/plugins/spendguard"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/server"
)

// The settings of stopped streams and every plugin that counts a call after credits
// reach the calls that wait for their cost.
func TestLateCostsAreWired(t *testing.T) {
	cfg := config.DefaultConfig()
	keys := auth.NewKeyStore(cfg.Auth)
	d := &wiringDeps{cfg: cfg, handlers: &server.Handlers{}, registry: &providers.Registry{}, plugins: []pipeline.Plugin{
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
