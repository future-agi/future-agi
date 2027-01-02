package redisstate

import (
	"context"
	"fmt"
	"log/slog"
	"strconv"
	"strings"
	"time"

	"github.com/redis/go-redis/v9"
)

// DurabilityStatus classifies whether a Redis state store preserves gateway
// state across memory pressure and restarts.
type DurabilityStatus string

const (
	// DurabilityDurable means maxmemory-policy is noeviction and AOF persistence is enabled.
	DurabilityDurable DurabilityStatus = "durable"
	// DurabilitySnapshotOnly means maxmemory-policy is noeviction with RDB snapshots only
	// (AOF disabled). Writes since the last snapshot can be lost on crash or restart.
	DurabilitySnapshotOnly DurabilityStatus = "snapshot_only"
	// DurabilityUnsafeEviction means Redis is configured with an evicting maxmemory-policy.
	DurabilityUnsafeEviction DurabilityStatus = "unsafe_eviction"
	// DurabilityNoPersistence means maxmemory-policy is noeviction, AOF is off, and RDB snapshots are off or failing.
	DurabilityNoPersistence DurabilityStatus = "no_persistence"
	// DurabilityUnknown means the probe could not determine eviction policy or persistence state.
	DurabilityUnknown DurabilityStatus = "unknown"
)

// DependentStores returns the gateway state stores that share the Redis client.
func DependentStores(videoEnabled bool) []string {
	return DependentStoresWithBundle(videoEnabled, false)
}

// DependentStoresWithBundle returns the gateway state stores that share the
// Redis client, including "bundle_quota" when OSS bundle admission is active.
func DependentStoresWithBundle(videoEnabled, bundleActive bool) []string {
	stores := []string{"budget", "credit", "rate_limit", "run_charge", "batch"}
	if videoEnabled {
		stores = append(stores, "video")
	}
	if bundleActive {
		stores = append(stores, "bundle_quota")
	}
	return stores
}

// DurabilityReport describes the result of probing the shared Redis state store.
type DurabilityReport struct {
	Durable                 bool             `json:"durable"`
	Status                  DurabilityStatus `json:"status"`
	Reason                  string           `json:"reason"`
	Stores                  []string         `json:"stores"`
	MaxMemory               int64            `json:"maxmemory"`
	MaxMemoryPolicy         string           `json:"maxmemory_policy,omitempty"`
	AOFEnabled              bool             `json:"aof_enabled"`
	RDBLastBGSaveStatus     string           `json:"rdb_last_bgsave_status,omitempty"`
	RDBChangesSinceLastSave int64            `json:"rdb_changes_since_last_save"`
	RDBLastSaveTime         int64            `json:"rdb_last_save_time"`
	ConfigDenied            bool             `json:"config_denied,omitempty"`
	ProbeSource             string           `json:"probe_source"`
	// ClusterMode is set when Redis says that it runs in cluster mode. The gateway does
	// not support that.
	ClusterMode bool `json:"-"`
}

// IsDurable reports true only when both noeviction and AOF persistence are confirmed.
// RDB-only snapshot configurations are never considered durable.
func (r DurabilityReport) IsDurable() bool {
	return r.Status == DurabilityDurable
}

// ProbeDurability inspects the shared Redis client once using INFO memory, INFO
// persistence and INFO cluster, supplemented by best-effort CONFIG GET (which managed
// Redis providers commonly deny). It talks to the underlying client directly so a
// denied CONFIG command never trips the state circuit breaker.
func ProbeDurability(ctx context.Context, client *Client, stores []string) DurabilityReport {
	if client == nil {
		return DurabilityReport{
			Status:      DurabilityUnknown,
			Reason:      "redis_client_nil",
			Stores:      copyStores(stores),
			ProbeSource: "none",
		}
	}
	return ProbeDurabilityClient(ctx, client.Redis(), stores)
}

// ProbeDurabilityClient probes a raw go-redis UniversalClient.
func ProbeDurabilityClient(ctx context.Context, rdb redis.UniversalClient, stores []string) DurabilityReport {
	report := DurabilityReport{
		Status:      DurabilityUnknown,
		Reason:      "probe_unavailable",
		Stores:      copyStores(stores),
		ProbeSource: "none",
	}
	if rdb == nil {
		return report
	}
	if ctx == nil {
		ctx = context.Background()
	}
	if _, hasDeadline := ctx.Deadline(); !hasDeadline {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, 5*time.Second)
		defer cancel()
	}

	memInfo := make(map[string]string)
	persistInfo := make(map[string]string)
	var hasInfo bool

	if raw, err := rdb.Info(ctx, "memory").Result(); err == nil {
		parseRedisInfo(raw, memInfo)
		hasInfo = true
	}
	if raw, err := rdb.Info(ctx, "persistence").Result(); err == nil {
		parseRedisInfo(raw, persistInfo)
		hasInfo = true
	}

	if raw, err := rdb.Info(ctx, "cluster").Result(); err == nil {
		clusterInfo := make(map[string]string)
		parseRedisInfo(raw, clusterInfo)
		report.ClusterMode = clusterInfo["cluster_enabled"] == "1"
	}

	// Best-effort CONFIG GET: managed Redis often disables or renames CONFIG.
	var hasConfig bool
	var configPolicy, configMaxMem, configAOF, configSave string
	var hasConfigSave bool

	if m, err := rdb.ConfigGet(ctx, "maxmemory-policy").Result(); err == nil {
		hasConfig = true
		configPolicy = strings.TrimSpace(m["maxmemory-policy"])
	} else if isConfigDeniedErr(err) {
		report.ConfigDenied = true
	}
	if !report.ConfigDenied {
		if m, err := rdb.ConfigGet(ctx, "maxmemory").Result(); err == nil {
			hasConfig = true
			configMaxMem = strings.TrimSpace(m["maxmemory"])
		} else if isConfigDeniedErr(err) {
			report.ConfigDenied = true
		}
	}
	if !report.ConfigDenied {
		if m, err := rdb.ConfigGet(ctx, "appendonly").Result(); err == nil {
			hasConfig = true
			configAOF = strings.TrimSpace(m["appendonly"])
		} else if isConfigDeniedErr(err) {
			report.ConfigDenied = true
		}
	}
	if !report.ConfigDenied {
		if m, err := rdb.ConfigGet(ctx, "save").Result(); err == nil {
			hasConfig = true
			if v, ok := m["save"]; ok {
				configSave = strings.TrimSpace(v)
				hasConfigSave = true
			}
		} else if isConfigDeniedErr(err) {
			report.ConfigDenied = true
		}
	}

	switch {
	case hasInfo && hasConfig:
		report.ProbeSource = "info+config"
	case hasInfo:
		report.ProbeSource = "info"
	case hasConfig:
		report.ProbeSource = "config"
	}

	// Populate fields, preferring INFO (works everywhere) and falling back to CONFIG GET.
	policy := strings.ToLower(strings.TrimSpace(memInfo["maxmemory_policy"]))
	if policy == "" {
		policy = strings.ToLower(configPolicy)
	}
	report.MaxMemoryPolicy = policy

	if v, ok := parseInt64(memInfo["maxmemory"]); ok {
		report.MaxMemory = v
	} else if v, ok := parseInt64(configMaxMem); ok {
		report.MaxMemory = v
	}

	aofKnown := false
	if v, ok := persistInfo["aof_enabled"]; ok {
		aofKnown = true
		report.AOFEnabled = strings.TrimSpace(v) == "1"
	} else if configAOF != "" {
		aofKnown = true
		report.AOFEnabled = strings.EqualFold(configAOF, "yes") || configAOF == "1"
	}

	report.RDBLastBGSaveStatus = strings.TrimSpace(persistInfo["rdb_last_bgsave_status"])
	if v, ok := parseInt64(persistInfo["rdb_changes_since_last_save"]); ok {
		report.RDBChangesSinceLastSave = v
	}
	if v, ok := parseInt64(persistInfo["rdb_last_save_time"]); ok {
		report.RDBLastSaveTime = v
	}
	rdbSaves, _ := parseInt64(persistInfo["rdb_saves"])

	// Classify durability.
	if policy == "" {
		report.Status = DurabilityUnknown
		report.Reason = "missing_maxmemory_policy"
		return report
	}
	if policy != "noeviction" {
		report.Status = DurabilityUnsafeEviction
		report.Reason = "eviction_policy_" + policy
		return report
	}
	if !aofKnown {
		report.Status = DurabilityUnknown
		report.Reason = "missing_persistence_info"
		return report
	}
	if report.AOFEnabled {
		report.Status = DurabilityDurable
		report.Reason = "noeviction_and_aof"
		report.Durable = true
		return report
	}

	// maxmemory_policy is noeviction, but AOF is disabled.
	if hasConfigSave && configSave == "" {
		report.Status = DurabilityNoPersistence
		report.Reason = "aof_and_rdb_disabled"
		return report
	}
	if strings.EqualFold(report.RDBLastBGSaveStatus, "err") {
		report.Status = DurabilityNoPersistence
		report.Reason = "rdb_bgsave_failed"
		return report
	}
	if !hasConfigSave && report.RDBLastSaveTime == 0 && rdbSaves == 0 {
		report.Status = DurabilityNoPersistence
		report.Reason = "aof_and_rdb_disabled"
		return report
	}

	// RDB snapshots without AOF: warn explicitly, never classify as durable/safe.
	report.Status = DurabilitySnapshotOnly
	report.Reason = "rdb_only_without_aof"
	return report
}

// clusterModeWarning is the start-up warning for a Redis in cluster mode.
const clusterModeWarning = "The Redis at redis.address runs in cluster mode, which the gateway does not support there: " +
	"each gateway can then count some budgets and limits alone. Use a Redis without cluster mode there."

// LogDurability emits one structured startup log naming every dependent store, and one
// more when Redis runs in cluster mode.
func LogDurability(report DurabilityReport) {
	if report.ClusterMode {
		slog.Warn(clusterModeWarning)
	}
	attrs := []any{
		"status", string(report.Status),
		"reason", report.Reason,
		"stores", strings.Join(report.Stores, ","),
		"maxmemory_policy", report.MaxMemoryPolicy,
		"maxmemory", report.MaxMemory,
		"aof_enabled", report.AOFEnabled,
		"rdb_last_bgsave_status", report.RDBLastBGSaveStatus,
		"rdb_changes_since_last_save", report.RDBChangesSinceLastSave,
		"rdb_last_save_time", report.RDBLastSaveTime,
		"probe_source", report.ProbeSource,
	}
	if report.ConfigDenied {
		attrs = append(attrs, "config_denied", true)
	}
	switch report.Status {
	case DurabilityDurable:
		slog.Info("redis state store durability check passed", attrs...)
	case DurabilitySnapshotOnly:
		slog.Warn("redis state store uses RDB snapshots without AOF; writes since the last save can be lost on crash or restart (enable appendonly yes with maxmemory-policy noeviction)", attrs...)
	case DurabilityUnsafeEviction:
		slog.Warn("redis state store uses an evicting maxmemory policy; configure maxmemory-policy noeviction and appendonly yes", attrs...)
	case DurabilityNoPersistence:
		slog.Warn("redis state store has persistence disabled; configure appendonly yes and maxmemory-policy noeviction", attrs...)
	default:
		slog.Warn("redis state store durability could not be verified", attrs...)
	}
}

// EnforceDurability returns a non-nil error only when requireDurable is true
// and the probed Redis state store is not classified as durable.
func EnforceDurability(report DurabilityReport, requireDurable bool) error {
	if !requireDurable || report.IsDurable() {
		return nil
	}
	return fmt.Errorf(
		"durable Redis state store required for [%s]: status=%s reason=%s (maxmemory_policy=%q, aof_enabled=%t); configure maxmemory-policy noeviction and appendonly yes",
		strings.Join(report.Stores, ","),
		report.Status,
		report.Reason,
		report.MaxMemoryPolicy,
		report.AOFEnabled,
	)
}

func parseRedisInfo(raw string, out map[string]string) {
	for _, line := range strings.Split(raw, "\n") {
		line = strings.TrimSpace(line)
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		k, v, ok := strings.Cut(line, ":")
		if !ok {
			continue
		}
		out[strings.TrimSpace(k)] = strings.TrimSpace(v)
	}
}

func parseInt64(raw string) (int64, bool) {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return 0, false
	}
	v, err := strconv.ParseInt(raw, 10, 64)
	if err != nil {
		return 0, false
	}
	return v, true
}

func isConfigDeniedErr(err error) bool {
	if err == nil {
		return false
	}
	msg := strings.ToLower(err.Error())
	return strings.Contains(msg, "unknown command") ||
		strings.Contains(msg, "noperm") ||
		strings.Contains(msg, "not allowed") ||
		strings.Contains(msg, "disabled") ||
		strings.Contains(msg, "permission")
}

func copyStores(stores []string) []string {
	if len(stores) == 0 {
		return DependentStores(false)
	}
	out := make([]string, len(stores))
	copy(out, stores)
	return out
}
