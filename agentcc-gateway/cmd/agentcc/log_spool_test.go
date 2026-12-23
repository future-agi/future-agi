package main

import (
	"encoding/json"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func spoolConfig(url string) *config.Config {
	cfg := seedConfig(url)
	cfg.Logging.RequestLogging.Enabled = true
	cfg.ControlPlane.WebhookSecret = "synthetic-webhook-secret"
	return cfg
}

func openRoot(t *testing.T, path string) *statedir.Root {
	t.Helper()
	root, err := statedir.Open(path, 1<<30)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { root.Close() })
	return root
}

// An install without Redis: the log of a paid call waited in memory when the
// gateway was killed, so the summary does not have its cost.
func TestSeedCountsWhatWaitedInAKilledGateway(t *testing.T) {
	path := t.TempDir()
	cfg := spoolConfig(controlPlane(t, true, 10))
	killed := openRoot(t, path)
	_, journal, _ := newLogSpool(cfg, nil, "", killed)
	entry, _ := json.Marshal(map[string]any{
		"request_id": "req-waited", "timestamp": time.Now().UTC(), "model": "m-1", "cost": 2.5,
		"metadata": map[string]string{"key_org_id": seedOrg},
	})
	journal.Add("req-waited", entry)
	killed.Close()

	for restart := 1; restart <= 2; restart++ { // it stays spooled until the control plane has it
		root := openRoot(t, path)
		spool, _, key := newLogSpool(cfg, nil, "", root)
		tenants := tenant.NewStore()
		plugin, tracker := buildBudgetPlugin(cfg, tenants, nil)
		seedBudgetSpend(cfg, tenants, plugin, tracker, nil, spool, key)
		if got, _ := tracker.GetSpend("org", seedOrg); got != 12.5 {
			t.Fatalf("restart %d: seeded org spend = %v, want 12.5 (the summary's 10 plus the 2.5 that waited)", restart, got)
		}
		root.Close()
	}
}

// Every reader compares the spool with nil, so an off spool must be a nil
// interface.
func TestTheSpoolIsNilWhenItIsOff(t *testing.T) {
	root := openRoot(t, t.TempDir())
	off := map[string]func(*config.Config) *statedir.Root{
		"no Redis and no folder": func(*config.Config) *statedir.Root { return nil },
		"no key": func(cfg *config.Config) *statedir.Root {
			cfg.ControlPlane.WebhookSecret = ""
			return root
		},
		"no request logs": func(cfg *config.Config) *statedir.Root {
			cfg.Logging.RequestLogging.Enabled = false
			return root
		},
	}
	for name, change := range off {
		cfg := spoolConfig("http://127.0.0.1:1")
		spool, journal, key := newLogSpool(cfg, nil, "", change(cfg))
		if spool != nil || journal != nil || key != nil {
			t.Errorf("%s: spool %v, journal %v, key of %d bytes", name, spool, journal, len(key))
		}
	}
	if spool, journal, key := newLogSpool(spoolConfig("http://127.0.0.1:1"), nil, "", root); spool == nil || journal == nil || len(key) == 0 {
		t.Error("the spool is off although there is a folder and a key")
	}
}
