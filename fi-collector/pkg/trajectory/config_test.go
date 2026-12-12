package trajectory

import (
	"context"
	"math"
	"strings"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
)

func envOf(m map[string]string) func(string) string { return func(k string) string { return m[k] } }

// Normalize used to write CanaryProjectList into the receiver's map, which the
// server shares across requests.
func TestNormalizeDoesNotMutateReceiver(t *testing.T) {
	shared := map[string]struct{}{"aaaa": {}}
	cfg := Config{Mode: ModeCanary, CanaryProjects: shared, CanaryProjectList: []string{"BBBB", " cccc "}}
	n := cfg.Normalize()
	if len(shared) != 1 {
		t.Fatalf("Normalize wrote into the receiver's map: %v", shared)
	}
	if _, ok := shared["bbbb"]; ok {
		t.Fatal("Normalize wrote into the receiver's map")
	}
	for _, p := range []string{"aaaa", "bbbb", "cccc"} {
		if !n.EnabledForProject(p) {
			t.Fatalf("normalized config lost project %s: %v", p, n.CanaryProjects)
		}
	}
	n.CanaryProjects["dddd"] = struct{}{}
	if _, ok := shared["dddd"]; ok {
		t.Fatal("normalized map aliases the receiver's map")
	}
	if !n.Normalized() || cfg.Normalized() {
		t.Fatal("only the returned config is marked normalized")
	}
	again := n.Normalize()
	if !again.Normalized() || len(again.CanaryProjects) != len(n.CanaryProjects) {
		t.Fatal("Normalize of a normalized config must be a no-op")
	}
}

func TestConfigFromEnvProjectsReplaceYAML(t *testing.T) {
	yamlCfg := Config{Mode: ModeCanary, CanaryProjectList: []string{"aaaa"}}
	cfg, err := ConfigFromEnv(yamlCfg, envOf(map[string]string{"FI_TRAJECTORY_DEDUP_PROJECTS": "BBBB"}))
	if err != nil {
		t.Fatal(err)
	}
	if cfg.EnabledForProject("aaaa") {
		t.Fatal("FI_TRAJECTORY_DEDUP_PROJECTS must replace the YAML list, not merge into it")
	}
	if !cfg.EnabledForProject("bbbb") {
		t.Fatal("env project missing")
	}
	// Without the env the YAML list is kept.
	cfg, err = ConfigFromEnv(yamlCfg, envOf(nil))
	if err != nil || !cfg.EnabledForProject("aaaa") {
		t.Fatalf("YAML list lost: %v %v", cfg.CanaryProjects, err)
	}
}

func TestConfigRejectsCompactWithoutDedup(t *testing.T) {
	for _, mode := range []string{"off", "canary", "on", ""} {
		_, err := ConfigFromEnv(Config{}, envOf(map[string]string{"FI_COMPACT_SPAN_ATTRS": "true", "FI_TRAJECTORY_DEDUP_MODE": mode}))
		if err == nil || !strings.Contains(err.Error(), "no longer supported") {
			t.Fatalf("mode %q: FI_COMPACT_SPAN_ATTRS=true must be rejected, got %v", mode, err)
		}
		if err := (Config{CompactSpanAttrs: true, Mode: Mode(mode)}).Validate(); err == nil {
			t.Fatalf("mode %q: compact_span_attrs=true in YAML must be rejected", mode)
		}
	}
	if _, err := ConfigFromEnv(Config{}, envOf(map[string]string{"FI_COMPACT_SPAN_ATTRS": "false"})); err != nil {
		t.Fatalf("an explicit false stays accepted: %v", err)
	}
}

func TestConfigBillDefaultsOnWithDedup(t *testing.T) {
	f, tr := false, true
	for _, tc := range []struct {
		name string
		mode string
		env  string
		yaml *bool
		want bool
	}{
		{"on/unset", "on", "", nil, true},
		{"on/env true", "on", "true", nil, true},
		{"on/env false", "on", "false", nil, false},
		{"on/yaml false", "on", "", &f, false},
		{"on/yaml true", "on", "", &tr, true},
		{"on/env false over yaml true", "on", "false", &tr, false},
		{"canary/unset", "canary", "", nil, true},
		{"canary/env true", "canary", "true", nil, true},
		{"canary/env false", "canary", "false", nil, false},
		{"canary/yaml false", "canary", "", &f, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			env := map[string]string{"FI_TRAJECTORY_DEDUP_MODE": tc.mode, "FI_TRAJECTORY_DEDUP_PROJECTS": "aaaa"}
			if tc.env != "" {
				env["FI_BILL_DEDUPED_BYTES"] = tc.env
			}
			cfg, err := ConfigFromEnv(Config{BillDedupedBytes: tc.yaml}, envOf(env))
			if err != nil {
				t.Fatal(err)
			}
			if got := cfg.BillsDedupedBytes(); got != tc.want {
				t.Fatalf("BillsDedupedBytes = %v, want %v", got, tc.want)
			}
		})
	}
}

func TestConfigBillIgnoredWhenDedupOff(t *testing.T) {
	for _, env := range []map[string]string{
		{"FI_BILL_DEDUPED_BYTES": "true"},
		{"FI_BILL_DEDUPED_BYTES": "true", "FI_TRAJECTORY_DEDUP_MODE": "off"},
		{},
	} {
		cfg, err := ConfigFromEnv(Config{}, envOf(env))
		if err != nil {
			t.Fatal(err)
		}
		if cfg.BillsDedupedBytes() || cfg.Active() {
			t.Fatalf("%v: billing flag must be ignored with dedup off", env)
		}
	}
}

func TestConfigRejectsMaxReuseAgeAboveCap(t *testing.T) {
	for _, bad := range []map[string]string{
		{"FI_TRAJECTORY_MAX_REUSE_AGE": "49h"},
		{"FI_TRAJECTORY_MAX_REUSE_AGE": "30m"},
		{"FI_TRAJECTORY_MAX_REUSE_AGE": "soon"},
	} {
		if _, err := ConfigFromEnv(Config{}, envOf(bad)); err == nil {
			t.Fatalf("%v must be rejected", bad)
		}
	}
	for _, bad := range []Config{{SessionTTL: MaxReuseAgeCap + time.Second}, {ProjectTTL: 7 * 24 * time.Hour}} {
		if err := bad.Validate(); err == nil {
			t.Fatalf("%+v: a seen TTL above the cap must be rejected", bad)
		}
	}
	cfg, err := ConfigFromEnv(Config{}, envOf(map[string]string{"FI_TRAJECTORY_MAX_REUSE_AGE": "48h"}))
	if err != nil || cfg.MaxReuseAge != MaxReuseAgeCap {
		t.Fatalf("the cap itself is allowed: %v %v", cfg.MaxReuseAge, err)
	}
	cfg = Config{}.Normalize()
	if cfg.MaxReuseAge != DefaultMaxReuseAge || cfg.ProjectTTL > MaxReuseAgeCap || cfg.SessionTTL > MaxReuseAgeCap {
		t.Fatalf("defaults out of bounds: %+v", cfg)
	}
}

func TestConfigItemsInsertKnobs(t *testing.T) {
	cfg := Config{}.Normalize()
	if cfg.ItemsMaxRetries != DefaultItemsMaxRetries || cfg.ItemsInsertTimeout != DefaultItemsInsertTimeout {
		t.Fatalf("defaults: %d %s", cfg.ItemsMaxRetries, cfg.ItemsInsertTimeout)
	}
	cfg, err := ConfigFromEnv(Config{}, envOf(map[string]string{"FI_TRAJECTORY_ITEMS_MAX_RETRIES": "3", "FI_TRAJECTORY_ITEMS_INSERT_TIMEOUT": "8s"}))
	if err != nil || cfg.ItemsMaxRetries != 3 || cfg.ItemsInsertTimeout != 8*time.Second {
		t.Fatalf("env knobs: %+v %v", cfg, err)
	}
	for _, bad := range []map[string]string{
		{"FI_TRAJECTORY_ITEMS_MAX_RETRIES": "9"},
		{"FI_TRAJECTORY_ITEMS_MAX_RETRIES": "-1"},
		{"FI_TRAJECTORY_ITEMS_INSERT_TIMEOUT": "500ms"},
		{"FI_TRAJECTORY_ITEMS_INSERT_TIMEOUT": "2m"},
		{"FI_TRAJECTORY_SEEN_REDIS": "maybe"},
		{"FI_TRAJECTORY_SEEN_REDIS_MAX_MB": "-1"},
	} {
		if _, err := ConfigFromEnv(Config{}, envOf(bad)); err == nil {
			t.Fatalf("%v must be rejected", bad)
		}
	}
}

// TestConfigSeenRedisOffUsesLocalOnly: seen_redis=off builds a pod-local seen
// store; nothing is written to Redis even when a client is available.
func TestConfigSeenRedisOffUsesLocalOnly(t *testing.T) {
	cfg, err := ConfigFromEnv(Config{}, envOf(map[string]string{"FI_TRAJECTORY_DEDUP_MODE": "on", "FI_TRAJECTORY_SEEN_REDIS": "off"}))
	if err != nil {
		t.Fatal(err)
	}
	if cfg.SeenRedisEnabled() {
		t.Fatal("seen_redis=off must disable the shared seen store")
	}
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	defer rdb.Close()
	store := NewSeenStoreFor(cfg, rdb)
	items := []Item{{ProjectID: "11111111-1111-4111-8111-111111111111", ScopeID: "s", ItemHash: strings.Repeat("a", 32), Content: "x"}}
	store.MarkCommitted(context.Background(), items)
	if keys := mr.Keys(); len(keys) != 0 {
		t.Fatalf("seen_redis=off wrote Redis keys: %v", keys)
	}
	if newItems, reused, _ := store.CheckNew(context.Background(), items); len(newItems) != 0 || reused != 1 {
		t.Fatal("the pod-local LRU must still remember committed items")
	}
	on, _ := ConfigFromEnv(Config{}, envOf(map[string]string{"FI_TRAJECTORY_DEDUP_MODE": "on"}))
	shared := NewSeenStoreFor(on, rdb)
	shared.memProbe = seenTestMemoryProbe
	shared.MarkCommitted(context.Background(), items)
	for _, key := range mr.Keys() {
		if strings.HasPrefix(key, seenKeyPrefix) {
			return
		}
	}
	t.Fatal("seen_redis on (default) must share through Redis, or the test above is vacuous")
}

// From 2^43 MiB up, seen_redis_max_mb wraps negative when shifted to bytes,
// and a negative byte cap means no absolute cap. Such values are rejected,
// and the conversion saturates for a config that skipped Validate.
func TestConfigSeenRedisMaxMBOverflow(t *testing.T) {
	const top = "8796093022207" // 2^43 - 1
	cfg, err := ConfigFromEnv(Config{}, envOf(map[string]string{"FI_TRAJECTORY_SEEN_REDIS_MAX_MB": top}))
	if err != nil {
		t.Fatalf("largest representable cap rejected: %v", err)
	}
	if got := NewSeenStoreFor(cfg, nil).maxBytes; got != maxSeenRedisMaxMB<<20 || got <= 0 {
		t.Fatalf("largest cap = %d bytes", got)
	}
	for _, v := range []string{"8796093022208", "9223372036854775807"} {
		if _, err := ConfigFromEnv(Config{}, envOf(map[string]string{"FI_TRAJECTORY_SEEN_REDIS_MAX_MB": v})); err == nil {
			t.Fatalf("seen_redis_max_mb %s must be rejected", v)
		}
	}
	over64 := maxSeenRedisMaxMB + 1
	over := int(over64)
	if err := (Config{SeenRedisMaxMB: over}).Validate(); err == nil {
		t.Fatal("Validate accepted a cap that wraps when shifted to bytes")
	}
	if got := NewSeenStoreFor(Config{SeenRedisMaxMB: over}, nil).maxBytes; got != math.MaxInt64 {
		t.Fatalf("unvalidated overflowing cap = %d bytes, want saturation", got)
	}
}

func TestRequireDormantAcceptsDefaultsAndKillSwitch(t *testing.T) {
	f := false
	for _, ok := range []Config{{}, {Mode: ModeOff}, {BillDedupedBytes: &f}, Config{}.Normalize()} {
		if err := ok.RequireDormant(); err != nil {
			t.Fatalf("%+v must be dormant-compatible: %v", ok, err)
		}
	}
	tr := true
	for _, bad := range []Config{{Mode: ModeOn}, {Mode: ModeCanary}, {BillDedupedBytes: &tr}, {CanaryProjectList: []string{"a"}}, {CompactSpanAttrs: true}} {
		if err := bad.RequireDormant(); err == nil {
			t.Fatalf("%+v must be refused while dormant", bad)
		}
	}
}

// TestConfigGateCluster: FI_TRAJECTORY_GATE_CLUSTER replaces gate_cluster,
// both are trimmed, the default is empty (writer endpoint only), and a
// cluster alone is not an enable setting (it only adds checks).
func TestConfigGateCluster(t *testing.T) {
	cfg, err := ConfigFromEnv(Config{}, envOf(nil))
	if err != nil || cfg.GateCluster != "" {
		t.Fatalf("default gate cluster %q %v", cfg.GateCluster, err)
	}
	cfg, err = ConfigFromEnv(Config{GateCluster: "yaml_cluster"}, envOf(map[string]string{"FI_TRAJECTORY_GATE_CLUSTER": " env_cluster "}))
	if err != nil || cfg.GateCluster != "env_cluster" {
		t.Fatalf("env gate cluster %q %v", cfg.GateCluster, err)
	}
	cfg, err = ConfigFromEnv(Config{GateCluster: " yaml_cluster "}, envOf(map[string]string{"FI_TRAJECTORY_GATE_CLUSTER": "  "}))
	if err != nil || cfg.GateCluster != "yaml_cluster" {
		t.Fatalf("a blank env keeps the trimmed YAML cluster: %q %v", cfg.GateCluster, err)
	}
	if err := cfg.RequireDormant(); err != nil {
		t.Fatalf("gate_cluster alone must stay dormant-compatible: %v", err)
	}
}

// TestConfigFromEnvOnNormalizedBase: env overrides on an already normalized
// base still take effect after Normalize (FI_TRAJECTORY_DEDUP_PROJECTS was
// dropped when Normalize returned the base's stale canary set).
func TestConfigFromEnvOnNormalizedBase(t *testing.T) {
	base := Config{Mode: ModeCanary, CanaryProjectList: []string{"aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"}}.Normalize()
	env := map[string]string{"FI_TRAJECTORY_DEDUP_PROJECTS": "BBBBBBBB-bbbb-4bbb-8bbb-bbbbbbbbbbbb"}
	cfg, err := ConfigFromEnv(base, func(k string) string { return env[k] })
	if err != nil {
		t.Fatal(err)
	}
	cfg = cfg.Normalize()
	if !cfg.EnabledForProject("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb") {
		t.Fatal("the env canary project must be enabled")
	}
	if cfg.EnabledForProject("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa") {
		t.Fatal("the env list replaces the base list")
	}
}

// TestNewSeenStoreForAppliesReuseAgeAndRedisCap: the validated max_reuse_age
// and seen_redis_max_mb reach the seen store. session_ttl / project_ttl can
// only lower the reuse age of their scope.
func TestNewSeenStoreForAppliesReuseAgeAndRedisCap(t *testing.T) {
	def, err := ConfigFromEnv(Config{}, envOf(map[string]string{"FI_TRAJECTORY_DEDUP_MODE": "on"}))
	if err != nil {
		t.Fatal(err)
	}
	// Default: no absolute cap (0); only the fraction of Redis maxmemory
	// bounds the reservations. The instance's whole used_memory is compared
	// only with the separate instance stop (default 90% of maxmemory).
	if s := NewSeenStoreFor(def, nil); s.MaxReuseAge() != DefaultMaxReuseAge || s.maxBytes != 0 || s.maxFrac != SeenDefaultRedisMaxFraction || s.stopFrac != SeenDefaultRedisStopFraction {
		t.Fatalf("defaults: MaxReuseAge=%s maxBytes=%d maxFrac=%v stopFrac=%v", s.MaxReuseAge(), s.maxBytes, s.maxFrac, s.stopFrac)
	}

	cfg, err := ConfigFromEnv(Config{ProjectTTL: 2 * time.Hour}, envOf(map[string]string{
		"FI_TRAJECTORY_DEDUP_MODE":        "on",
		"FI_TRAJECTORY_MAX_REUSE_AGE":     "6h",
		"FI_TRAJECTORY_SEEN_REDIS_MAX_MB": "128",
	}))
	if err != nil {
		t.Fatal(err)
	}
	s := NewSeenStoreFor(cfg, nil)
	if s.rSession != 3*time.Hour || s.rProject != time.Hour || s.MaxReuseAge() != 6*time.Hour {
		t.Fatalf("reuse age: rSession=%s rProject=%s max=%s, want 3h/1h/6h", s.rSession, s.rProject, s.MaxReuseAge())
	}
	if s.maxBytes != 128<<20 {
		t.Fatalf("maxBytes=%d, want %d", s.maxBytes, 128<<20)
	}

	// A copy committed 7h ago is past the 6h bound: it is written again, not
	// reused (with the old 24h default it would still be reused).
	t0 := time.Unix(43200*40000, 0)
	now := t0
	s.nowFn = func() time.Time { return now }
	items := []Item{{ProjectID: "11111111-1111-4111-8111-111111111111", ScopeID: "sess", ItemHash: strings.Repeat("b", 32), Content: "x"}}
	s.MarkCommitted(context.Background(), items)
	if newItems, reused, _ := s.CheckNew(context.Background(), items); len(newItems) != 0 || reused != 1 {
		t.Fatalf("right after commit: new=%d reused=%d, want 0/1", len(newItems), reused)
	}
	now = t0.Add(7 * time.Hour)
	if newItems, reused, _ := s.CheckNew(context.Background(), items); len(newItems) != 1 || reused != 0 {
		t.Fatalf("7h later: new=%d reused=%d, want 1/0 (max_reuse_age=6h)", len(newItems), reused)
	}
}
