package tenant

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/metrics"
)

// resetSyncStats clears the sync metrics and stops their clock at at.
func resetSyncStats(t *testing.T, at time.Time) {
	t.Helper()
	clear := func() {
		for _, s := range syncStats {
			s.failures.Store(0)
			s.lastSuccess.Store(0)
		}
	}
	clear()
	savedNow := syncNow
	syncNow = func() time.Time { return at }
	t.Cleanup(func() {
		syncNow = savedNow
		clear()
	})
}

func renderSyncMetrics() string {
	reg := metrics.NewRegistry()
	reg.SetCollector("control_plane_sync", ControlPlaneSyncMetrics)
	return reg.Render()
}

func requireSyncMetric(t *testing.T, out, line string) {
	t.Helper()
	if !strings.Contains(out, line+"\n") {
		var kept []string
		for _, l := range strings.Split(out, "\n") {
			if strings.Contains(l, "agentcc_control_plane_sync") {
				kept = append(kept, l)
			}
		}
		t.Fatalf("missing %s in:\n%s", line, strings.Join(kept, "\n"))
	}
}

// Before any sync the failure counters are 0 and the last good sync is 0, so
// a gateway that never loaded its config shows on a scrape.
func TestControlPlaneSyncMetrics_ZeroBeforeAnySync(t *testing.T) {
	resetSyncStats(t, time.Unix(1_800_000_000, 0))
	out := renderSyncMetrics()
	requireSyncMetric(t, out, "# TYPE agentcc_control_plane_sync_failures_total counter")
	requireSyncMetric(t, out, "# TYPE agentcc_control_plane_sync_last_success_timestamp_seconds gauge")
	for _, kind := range []string{"orgs", "keys"} {
		requireSyncMetric(t, out, `agentcc_control_plane_sync_failures_total{kind="`+kind+`"} 0`)
		requireSyncMetric(t, out, `agentcc_control_plane_sync_last_success_timestamp_seconds{kind="`+kind+`"} 0`)
	}
}

// Each failed startup attempt counts, per half, and the good sync that ends
// it stamps the time.
func TestControlPlaneSyncMetrics_StartupFailuresThenSuccess(t *testing.T) {
	at := time.Unix(1_800_000_000, 0)
	resetSyncStats(t, at)
	recordLogs(t)
	shortenStartupSync(t, time.Millisecond, 4*time.Millisecond, time.Hour, time.Hour)
	var cp *fakeControlPlane
	cp = newFakeControlPlane(t, downFor(3, &cp))
	store, ks := NewStore(), auth.NewKeyStore(config.AuthConfig{})

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if !syncOnStartup(ctx, cp.URL, "token", store, ks, &syncLoaded{}) {
		t.Fatal("syncOnStartup gave up")
	}

	out := renderSyncMetrics()
	requireSyncMetric(t, out, `agentcc_control_plane_sync_failures_total{kind="orgs"} 3`)
	requireSyncMetric(t, out, `agentcc_control_plane_sync_failures_total{kind="keys"} 3`)
	requireSyncMetric(t, out, `agentcc_control_plane_sync_last_success_timestamp_seconds{kind="orgs"} 1800000000`)
	requireSyncMetric(t, out, `agentcc_control_plane_sync_last_success_timestamp_seconds{kind="keys"} 1800000000`)
}

// The periodic re-sync counts its failures too: a half that keeps failing
// counts up and keeps no last good sync, while the other half's moves.
func TestControlPlaneSyncMetrics_PeriodicFailuresCount(t *testing.T) {
	at := time.Unix(1_800_000_000, 0)
	resetSyncStats(t, at)
	recordLogs(t)
	cp := newFakeControlPlane(t, func() bool { return false })
	cp.keysBroken.Store(true)
	store, ks := NewStore(), auth.NewKeyStore(config.AuthConfig{})

	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		StartPeriodicSync(ctx, 5*time.Millisecond, cp.URL, "token", store, ks)
		close(done)
	}()
	waitFor(t, "periodic key sync failures and an org sync", func() bool {
		return syncStats[syncKindKeys].failures.Load() >= 2 && syncStats[syncKindOrgs].lastSuccess.Load() != 0
	})
	cancel()
	<-done

	if n := syncStats[syncKindOrgs].failures.Load(); n != 0 {
		t.Fatalf("org sync failures = %d, want 0", n)
	}
	if got := syncStats[syncKindOrgs].lastSuccess.Load(); got != at.Unix() {
		t.Fatalf("org last success = %d, want %d", got, at.Unix())
	}
	if got := syncStats[syncKindKeys].lastSuccess.Load(); got != 0 {
		t.Fatalf("key last success = %d, want 0 while keys never loaded", got)
	}
}

// A sync cut off by shutdown did not fail and is not counted.
func TestControlPlaneSyncMetrics_ShutdownIsNotAFailure(t *testing.T) {
	resetSyncStats(t, time.Unix(1_800_000_000, 0))
	recordLogs(t)
	cp := newFakeControlPlane(t, func() bool { return false })
	cp.orgsHang.Store(true)
	cp.noKeys.Store(true)
	store, ks := NewStore(), auth.NewKeyStore(config.AuthConfig{})

	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan bool)
	go func() { done <- syncOnStartup(ctx, cp.URL, "token", store, ks, &syncLoaded{}) }()
	waitFor(t, "the org request to hang", func() bool { return cp.orgsHanging.Load() >= 1 })
	cancel()
	if <-done {
		t.Fatal("syncOnStartup reported success after shutdown")
	}
	if n := syncStats[syncKindOrgs].failures.Load(); n != 0 {
		t.Fatalf("org sync failures = %d after a shutdown, want 0", n)
	}
}
