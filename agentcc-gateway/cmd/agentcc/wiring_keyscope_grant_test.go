package main

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	ks "github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/models"
	keyscopeplugin "github.com/futureagi/agentcc-gateway/internal/plugins/keyscope"
)

// FA-3: a replica whose configured Redis failed its start-up check cannot read
// a grant's whole-life spend, so its grants refuse rather than count from
// zero; a monthly key still counts on the replica, as before.
func TestKeyScopeWithConfiguredRedisDownRefusesGrants(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Redis.Enabled = true
	cfg.Redis.Address = "127.0.0.1:1"
	md := func(period string) map[string]string {
		return map[string]string{"org_id": "org-1", ks.MetaBudgetLimitUSD: "5", ks.MetaBudgetPeriod: period}
	}
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Name: "grant", Key: "sk-agentcc-wiring-grant-000000000001", Metadata: md("grant")},
		{Name: "monthly", Key: "sk-agentcc-wiring-monthly-00000000001", Metadata: md("monthly")},
	}
	store := auth.NewKeyStore(cfg.Auth)
	d := &wiringDeps{cfg: cfg, keyStore: store} // redis nil: the check failed
	if err := initKeyScope(d); err != nil {
		t.Fatal(err)
	}
	var plugin *keyscopeplugin.Plugin
	for _, p := range d.plugins {
		if kp, ok := p.(*keyscopeplugin.Plugin); ok {
			plugin = kp
		}
	}
	if plugin == nil {
		t.Fatal("no keyscope plugin wired")
	}
	call := func(raw string) *models.APIError {
		rc := models.AcquireRequestContext()
		rc.Metadata["auth_key_id"] = store.Lookup(raw).ID
		rc.Model, rc.EndpointType = "gpt-4o", "chat"
		return plugin.ProcessRequest(context.Background(), rc).Error
	}
	if err := call("sk-agentcc-wiring-grant-000000000001"); err == nil || err.Code != ks.CodeBudgetExhausted {
		t.Fatalf("a grant on a replica whose Redis is down: %v, want %s", err, ks.CodeBudgetExhausted)
	}
	if err := call("sk-agentcc-wiring-monthly-00000000001"); err != nil {
		t.Fatalf("a monthly key on a replica whose Redis is down was refused: %v", err)
	}
}
