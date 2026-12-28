package tenant

import (
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/metrics"
)

// Control-plane sync metrics. A gateway that cannot load its org configs or
// API keys from the control plane still answers its health checks, so these
// are how a scrape tells it apart from a healthy one: failures count up, and
// the time of the last good sync stops moving (0 until the first one).
const (
	MetricControlPlaneSyncFailures    = "agentcc_control_plane_sync_failures_total"
	MetricControlPlaneSyncLastSuccess = "agentcc_control_plane_sync_last_success_timestamp_seconds"
)

// The halves of the control-plane sync, the kind label of its metrics.
const (
	syncKindOrgs = "orgs"
	syncKindKeys = "keys"
)

// syncKindStats is one half's sync record.
type syncKindStats struct {
	failures    atomic.Int64
	lastSuccess atomic.Int64 // unix seconds, 0 until the first good sync
}

// syncStats holds both halves' records, for the startup and the periodic
// sync alike. One process runs one control-plane sync.
var syncStats = map[string]*syncKindStats{
	syncKindOrgs: {},
	syncKindKeys: {},
}

// syncNow is the clock good syncs are stamped with. Tests stop it.
var syncNow = time.Now

// recordSyncFailure counts a failed sync of kind. A sync cut off by shutdown
// did not fail; the caller does not record it.
func recordSyncFailure(kind string) {
	if s := syncStats[kind]; s != nil {
		s.failures.Add(1)
	}
}

// recordSyncSuccess stamps a good sync of kind.
func recordSyncSuccess(kind string) {
	if s := syncStats[kind]; s != nil {
		s.lastSuccess.Store(syncNow().Unix())
	}
}

// ControlPlaneSyncMetrics is the metrics.Collector of the control-plane
// sync: failed syncs and the time of the last good one, per half (kind
// "orgs" or "keys").
func ControlPlaneSyncMetrics() []metrics.Family {
	failures := metrics.Family{Name: MetricControlPlaneSyncFailures, Type: "counter",
		Help: "Failed control-plane syncs (startup and periodic), per kind (orgs, keys)"}
	last := metrics.Family{Name: MetricControlPlaneSyncLastSuccess, Type: "gauge",
		Help: "Unix time of the last successful control-plane sync per kind (orgs, keys); 0 until the first"}
	for _, kind := range []string{syncKindKeys, syncKindOrgs} {
		s := syncStats[kind]
		lbl := map[string]string{"kind": kind}
		failures.Samples = append(failures.Samples, metrics.Sample{Labels: lbl, Value: float64(s.failures.Load())})
		last.Samples = append(last.Samples, metrics.Sample{Labels: lbl, Value: float64(s.lastSuccess.Load())})
	}
	return []metrics.Family{failures, last}
}
