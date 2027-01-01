package main

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/capabilities"
	"github.com/futureagi/agentcc-gateway/internal/capability"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A capability call on credits stops while the platform has paused the
// organization's credits, as a model call and a managed tool call do, and only then.
func TestCapabilityCallsStopWhileTheCreditsArePaused(t *testing.T) {
	t.Cleanup(capabilities.SetToolSource(nil))
	previous := capability.Installed()
	t.Cleanup(func() { capability.Install(previous) })

	var sent atomic.Int32
	vendor := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		sent.Add(1)
		_, _ = io.Copy(w, r.Body)
	}))
	t.Cleanup(vendor.Close)
	currentMonth := time.Now().UTC().Format("2006-01")
	address := startTestRedis(t, map[int]map[string]string{0: {
		"pause:org-1:managed_spend": currentMonth,
		"pause:org-2:total_spend":   currentMonth,
	}})
	shared, err := redisstate.NewClient(redisstate.Config{Address: address, Password: quotaTestPassword, DB: 4})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = shared.Close() })

	cfg := config.DefaultConfig()
	cfg.Redis.QuotaURL = quotaURL(address, 0)
	cfg.Tools.Enabled = true
	cfg.Tools.CatalogDir = filepath.Join("..", "..", "scripts", "scenarios", "fixtures", "V5", "tools")
	cfg.Capabilities.PerCapability = map[string]config.CapabilityConfig{"echo": {}}
	cfg.Providers["echo-a"] = config.ProviderConfig{BaseURL: vendor.URL, Managed: true, APIKey: "synthetic-vendor-key"}
	quota, err := newQuotaPlugin(cfg, shared)
	if err != nil {
		t.Fatal(err)
	}
	ledger := billing.NewMemoryLedger()
	d := &wiringDeps{cfg: cfg, redis: shared, quota: quota, orgLedger: creditsplugin.NewOrgLedger(ledger)}
	for _, init := range []func(*wiringDeps) error{initSpendGuard, initCapability} {
		if err := init(d); err != nil {
			t.Fatal(err)
		}
	}

	on := true
	org := &tenant.OrgConfig{
		Tools: &tenant.ToolsConfig{Capabilities: map[string]*tenant.ToolsCapabilityConfig{"echo": {Enabled: &on, Providers: []string{"echo-a"}}}},
		MCP:   &tenant.MCPOrgConfig{ManagedTools: &tenant.MCPManagedToolsConfig{Enabled: &on, Allow: []string{"echo/*"}}},
	}
	for _, tc := range []struct{ org, code string }{
		{"org-1", "managed_spend_paused"},
		{"org-2", "managed_spend_paused"},
		{"org-3", ""},
	} {
		if _, err := ledger.Grant(context.Background(), tc.org, billing.GrantPush{GrantedTotalMicros: 100_000, Version: 1}); err != nil {
			t.Fatal(err)
		}
		before := sent.Load()
		rc := models.AcquireRequestContext()
		rc.RequestID = "req-" + tc.org
		rc.Metadata["org_id"] = tc.org
		_, err := capability.Do(context.Background(), rc, "echo", capability.Request{Org: org, Body: json.RawMessage(`{"q":"hi"}`)})
		rc.Release()
		refusal, _ := err.(*models.APIError)
		calls := sent.Load() - before
		if tc.code == "" {
			if err != nil || calls != 1 {
				t.Errorf("%s: %v after %d calls, want an answer", tc.org, err, calls)
			}
			continue
		}
		if refusal == nil || refusal.Code != tc.code || calls != 0 {
			t.Errorf("%s: %v after %d calls, want %s before any", tc.org, err, calls, tc.code)
		}
		if acct, err := ledger.Account(context.Background(), tc.org); err != nil || acct.SpentMicros != 0 || acct.HeldMicros != 0 {
			t.Errorf("%s: account %+v, %v; want nothing spent or held", tc.org, acct, err)
		}
	}
}
