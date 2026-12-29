package main

import (
	"bytes"
	"context"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	redisserver "github.com/alicebob/miniredis/v2/server"
	"github.com/future-agi/future-agi/fi-collector/pkg/chwriter"
	"github.com/future-agi/future-agi/fi-collector/pkg/trajectory"
	"github.com/redis/go-redis/v9"
	"gopkg.in/yaml.v3"
)

func noEnv(string) string { return "" }

// TestCollectorRedisFactoryCutsHungSocketOnDeadline exercises the exact Redis
// factory main() wires into auth.New. Without ContextTimeoutEnabled, the
// Redis command context does not bound a socket read and this call hangs.
func TestCollectorRedisFactoryCutsHungSocketOnDeadline(t *testing.T) {
	mr := miniredis.RunT(t)
	client, err := newRedisClient(mr.Addr(), "", noEnv)
	if err != nil {
		t.Fatal(err)
	}
	defer client.Close()

	release := make(chan struct{})
	var releaseOnce sync.Once
	t.Cleanup(func() { releaseOnce.Do(func() { close(release) }) })
	mr.Server().SetPreHook(func(_ *redisserver.Peer, _ string, _ ...string) bool {
		<-release
		return false
	})

	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()
	started := time.Now()
	done := make(chan error, 1)
	go func() { done <- client.Ping(ctx).Err() }()
	select {
	case err := <-done:
		releaseOnce.Do(func() { close(release) })
		if err == nil {
			t.Fatal("hung Redis command unexpectedly succeeded")
		}
		if elapsed := time.Since(started); elapsed > time.Second {
			t.Fatalf("Redis factory did not bound hung socket I/O: returned after %s", elapsed)
		}
	case <-time.After(time.Second):
		releaseOnce.Do(func() { close(release) })
		t.Fatal("Redis command did not return within one second of its context deadline")
	}
}

// guardedBuffer is a log sink safe for the gate's background goroutine.
type guardedBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *guardedBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *guardedBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

func TestRedisClientUsesTLSForRedissURL(t *testing.T) {
	c, err := newRedisClient("rediss://cache.example.internal:6380/0", "from-env", noEnv)
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	o := c.Options()
	if !o.ContextTimeoutEnabled {
		t.Fatal("collector Redis clients must apply context deadlines to socket I/O")
	}
	if o.TLSConfig == nil || o.TLSConfig.ServerName != "cache.example.internal" {
		t.Fatalf("rediss:// must connect with TLS for the URL's host: %+v", o.TLSConfig)
	}
	if o.Addr != "cache.example.internal:6380" || o.Password != "from-env" {
		t.Fatalf("addr %q, password from FI_AUTH_REDIS_PASSWORD expected", o.Addr)
	}
	// FI_REDIS_TLS=true with host:port does the same.
	c2, err := newRedisClient("cache.example.internal:6380", "", func(k string) string {
		if k == "FI_REDIS_TLS" {
			return "true"
		}
		return ""
	})
	if err != nil {
		t.Fatal(err)
	}
	defer c2.Close()
	if !c2.Options().ContextTimeoutEnabled {
		t.Fatal("FI_REDIS_TLS client must apply context deadlines to socket I/O")
	}
	if c2.Options().TLSConfig == nil || c2.Options().TLSConfig.ServerName != "cache.example.internal" {
		t.Fatal("FI_REDIS_TLS=true must enable TLS")
	}
}

func TestRedisClientPlainForRedisURL(t *testing.T) {
	for _, addr := range []string{"redis://cache:6379/0", "cache:6379"} {
		c, err := newRedisClient(addr, "", noEnv)
		if err != nil {
			t.Fatal(err)
		}
		if !c.Options().ContextTimeoutEnabled {
			t.Fatalf("%s: Redis client must apply context deadlines to socket I/O", addr)
		}
		if c.Options().TLSConfig != nil || c.Options().Addr != "cache:6379" {
			t.Fatalf("%s: plain Redis expected, got %+v", addr, c.Options())
		}
		c.Close()
	}
	// A URL password wins over the separate variable.
	c, err := newRedisClient("redis://:urlpass@cache:6379/0", "envpass", noEnv)
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	if c.Options().Password != "urlpass" {
		t.Fatal("the URL's password must win")
	}
}

func TestRedisClientAuthRedisDB(t *testing.T) {
	envDB4 := func(k string) string {
		if k == "FI_AUTH_REDIS_DB" {
			return "4"
		}
		return ""
	}
	// host:port picks up FI_AUTH_REDIS_DB.
	c, err := newRedisClient("127.0.0.1:6380", "", envDB4)
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	if c.Options().DB != 4 {
		t.Fatalf("expected DB 4 from FI_AUTH_REDIS_DB, got %d", c.Options().DB)
	}

	// redis:// without a DB path also picks up FI_AUTH_REDIS_DB.
	cURLNoDB, err := newRedisClient("redis://cache:6380", "", envDB4)
	if err != nil {
		t.Fatal(err)
	}
	defer cURLNoDB.Close()
	if cURLNoDB.Options().DB != 4 {
		t.Fatalf("expected DB 4 for URL without path, got %d", cURLNoDB.Options().DB)
	}

	// An explicit DB in the URL wins over FI_AUTH_REDIS_DB (even /0).
	cURLDB0, err := newRedisClient("redis://cache:6380/0", "", envDB4)
	if err != nil {
		t.Fatal(err)
	}
	defer cURLDB0.Close()
	if cURLDB0.Options().DB != 0 {
		t.Fatalf("expected URL DB 0 to win over FI_AUTH_REDIS_DB, got %d", cURLDB0.Options().DB)
	}

	// Invalid or negative DB values fail closed.
	for _, bad := range []string{"-1", "abc", "4.5"} {
		if _, err := newRedisClient("127.0.0.1:6380", "", func(k string) string {
			if k == "FI_AUTH_REDIS_DB" {
				return bad
			}
			return ""
		}); err == nil {
			t.Fatalf("expected error for invalid FI_AUTH_REDIS_DB=%q", bad)
		}
	}
}

func TestRedisClientErrorsNeverEchoTheAddress(t *testing.T) {
	_, err := newRedisClient("rediss://:sup3rsecret@cache:notaport/x", "", noEnv)
	if err == nil || strings.Contains(err.Error(), "sup3rsecret") {
		t.Fatalf("invalid URL error must not include the value: %v", err)
	}
	if _, err := newRedisClient("cache:6379", "", func(k string) string {
		if k == "FI_REDIS_TLS" {
			return "sometimes"
		}
		return ""
	}); err == nil {
		t.Fatal("an invalid FI_REDIS_TLS must be rejected")
	}
	for _, bad := range []string{"-1", "abc", "1.5"} {
		if _, err := newRedisClient("cache:6379", "", func(k string) string {
			if k == "FI_AUTH_REDIS_DB" {
				return bad
			}
			return ""
		}); err == nil {
			t.Fatalf("invalid FI_AUTH_REDIS_DB %q must be rejected", bad)
		}
	}
}

func TestRedisClientSelectsDatabaseFromEnvOrURL(t *testing.T) {
	c, err := newRedisClient("cache:6379", "", func(k string) string {
		if k == "FI_AUTH_REDIS_DB" {
			return "4"
		}
		return ""
	})
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	if c.Options().DB != 4 {
		t.Fatalf("expected DB 4 from FI_AUTH_REDIS_DB, got %d", c.Options().DB)
	}

	cURL, err := newRedisClient("redis://cache:6379/3", "", noEnv)
	if err != nil {
		t.Fatal(err)
	}
	defer cURL.Close()
	if cURL.Options().DB != 3 {
		t.Fatalf("expected DB 3 from redis URL, got %d", cURL.Options().DB)
	}

	cDefault, err := newRedisClient("cache:6379", "", noEnv)
	if err != nil {
		t.Fatal(err)
	}
	defer cDefault.Close()
	if cDefault.Options().DB != 0 {
		t.Fatalf("expected default DB 0, got %d", cDefault.Options().DB)
	}

	// Startup Redis-DB mismatch guard: conflicting FI_AUTH_REDIS_ADDR URL DB vs FI_AUTH_REDIS_DB
	if _, err := newRedisClient("redis://cache:6379/3", "", func(k string) string {
		if k == "FI_AUTH_REDIS_DB" {
			return "4"
		}
		return ""
	}); err == nil {
		t.Fatal("mismatched FI_AUTH_REDIS_DB vs FI_AUTH_REDIS_ADDR URL DB must fail startup")
	}

	// Startup Redis-DB mismatch guard: conflicting REDIS_URL DB vs collector Redis DB
	if _, err := newRedisClient("cache:6379", "", func(k string) string {
		if k == "FI_AUTH_REDIS_DB" {
			return "7"
		}
		if k == "REDIS_URL" {
			return "redis://cache:6379/0"
		}
		return ""
	}); err == nil {
		t.Fatal("mismatched collector Redis DB vs REDIS_URL DB must fail startup")
	}

	// Matching REDIS_URL DB and FI_AUTH_REDIS_DB succeeds
	cMatch, err := newRedisClient("cache:6379", "", func(k string) string {
		if k == "FI_AUTH_REDIS_DB" {
			return "4"
		}
		if k == "REDIS_URL" {
			return "redis://cache:6379/4"
		}
		return ""
	})
	if err != nil {
		t.Fatalf("matching collector Redis DB and REDIS_URL DB should succeed: %v", err)
	}
	defer cMatch.Close()
	if cMatch.Options().DB != 4 {
		t.Fatalf("expected DB 4, got %d", cMatch.Options().DB)
	}
}

func TestDedupRejectedWithAsyncInsert(t *testing.T) {
	for _, mode := range []string{"on", "canary"} {
		t.Setenv("FI_TRAJECTORY_DEDUP_MODE", mode)
		cfg := rootConfig{}
		cfg.Writer.AsyncInsert = true
		cfg.Observed.Mode = "disabled"
		err := applyEnvOverrides(slog.New(slog.NewTextHandler(io.Discard, nil)), &cfg)
		if err == nil || !strings.Contains(err.Error(), "synchronous") {
			t.Fatalf("mode %s with async_insert must be rejected, got %v", mode, err)
		}
	}
	t.Setenv("FI_TRAJECTORY_DEDUP_MODE", "off")
	cfg := rootConfig{}
	cfg.Writer.AsyncInsert = true
	cfg.Observed.Mode = "disabled"
	if err := applyEnvOverrides(slog.New(slog.NewTextHandler(io.Discard, nil)), &cfg); err != nil {
		t.Fatalf("async_insert with dedup off stays allowed: %v", err)
	}
}

// TestTrajectoryOptionsDormantBuildsNothing: with dedup off (the default),
// or with only the billing flag set, nothing trajectory-related is wired: no
// seen store, no gate, so no metadata queries and no gate-key reads.
func TestTrajectoryOptionsDormantBuildsNothing(t *testing.T) {
	logs := &guardedBuffer{}
	log := slog.New(slog.NewJSONHandler(logs, nil))
	for _, env := range []map[string]string{
		{},
		{"FI_BILL_DEDUPED_BYTES": "true"},
		{"FI_TRAJECTORY_DEDUP_MODE": "canary"}, // canary with no project
		{"FI_TRAJECTORY_DEDUP_MODE": "off", "FI_TRAJECTORY_DEDUP_PROJECTS": "11111111-1111-4111-8111-111111111111"},
	} {
		cfg, err := trajectory.ConfigFromEnv(trajectory.Config{}, func(k string) string { return env[k] })
		if err != nil {
			t.Fatal(err)
		}
		if opts := trajectoryOptions(context.Background(), log, cfg, nil, nil, nil, nil); opts != nil {
			t.Fatalf("%v: dedup off must wire nothing, got %d options", env, len(opts))
		}
	}
	if logs.String() != "" {
		t.Fatalf("dormant wiring must not log: %s", logs.String())
	}
	// Active dedup does wire the store and the gate (the gate cannot open
	// without Redis, which is logged).
	cfg, err := trajectory.ConfigFromEnv(trajectory.Config{}, func(k string) string {
		return map[string]string{"FI_TRAJECTORY_DEDUP_MODE": "on"}[k]
	})
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	if opts := trajectoryOptions(ctx, log, cfg, nil, nil, nil, nil); len(opts) != 2 {
		t.Fatalf("active dedup wires the store and the gate, got %d options", len(opts))
	}
	if !strings.Contains(logs.String(), "redis_not_configured") {
		t.Fatalf("dedup without Redis must say the gate stays closed: %s", logs.String())
	}
}

// TestGateConfigWiresClusterAndDefinitionProber: FI_TRAJECTORY_GATE_CLUSTER
// (or gate_cluster) reaches GateConfig.Cluster, and the writer the gate probes
// through reports column defaults and reads every replica, so the production
// gate never takes the types-only comparison or the cluster_probe_unsupported
// refusal.
func TestGateConfigWiresClusterAndDefinitionProber(t *testing.T) {
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	w, err := chwriter.New(chwriter.Config{URL: "http://127.0.0.1:1", Table: "spans_local",
		DeadLetterFile: filepath.Join(t.TempDir(), "dead.jsonl")})
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	rdb := redis.NewClient(&redis.Options{Addr: "127.0.0.1:1"})
	defer rdb.Close()

	cfg, err := trajectory.ConfigFromEnv(trajectory.Config{}, func(k string) string {
		return map[string]string{"FI_TRAJECTORY_DEDUP_MODE": "on", "FI_TRAJECTORY_GATE_CLUSTER": " fi_cluster "}[k]
	})
	if err != nil {
		t.Fatal(err)
	}
	gateCfg := gateConfigFor(log, cfg, w, rdb)
	if gateCfg.Cluster != "fi_cluster" || gateCfg.SpansTable != "spans_local" || gateCfg.Redis == nil {
		t.Fatalf("gate config: cluster %q, spans table %q, redis %v", gateCfg.Cluster, gateCfg.SpansTable, gateCfg.Redis)
	}
	if gateCfg.ItemsInsertTimeout != trajectory.DefaultItemsInsertTimeout {
		t.Fatalf("items insert timeout %s", gateCfg.ItemsInsertTimeout)
	}
	if _, ok := gateCfg.Prober.(trajectory.DefinitionProber); !ok {
		t.Fatal("the gate's prober must report column defaults (DefinitionProber)")
	}
	if _, ok := gateCfg.Prober.(trajectory.ClusterProber); !ok {
		t.Fatal("the gate's prober must read every replica (ClusterProber)")
	}

	// Without the setting the gate checks the writer's endpoint only.
	cfg, err = trajectory.ConfigFromEnv(trajectory.Config{}, func(k string) string {
		return map[string]string{"FI_TRAJECTORY_DEDUP_MODE": "on"}[k]
	})
	if err != nil {
		t.Fatal(err)
	}
	if c := gateConfigFor(log, cfg, w, rdb).Cluster; c != "" {
		t.Fatalf("cluster %q without FI_TRAJECTORY_GATE_CLUSTER", c)
	}

	// The YAML key works too, and the env replaces it.
	var yamlCfg trajectory.Config
	if err := yaml.Unmarshal([]byte("dedup_mode: \"on\"\ngate_cluster: yaml_cluster\n"), &yamlCfg); err != nil {
		t.Fatal(err)
	}
	cfg, err = trajectory.ConfigFromEnv(yamlCfg, noEnv)
	if err != nil || gateConfigFor(log, cfg, w, rdb).Cluster != "yaml_cluster" {
		t.Fatalf("gate_cluster from YAML: %q %v", cfg.GateCluster, err)
	}
	cfg, err = trajectory.ConfigFromEnv(yamlCfg, func(k string) string {
		return map[string]string{"FI_TRAJECTORY_GATE_CLUSTER": "env_cluster"}[k]
	})
	if err != nil || gateConfigFor(log, cfg, w, rdb).Cluster != "env_cluster" {
		t.Fatalf("FI_TRAJECTORY_GATE_CLUSTER must replace gate_cluster: %q %v", cfg.GateCluster, err)
	}
}

// TestShippedCollectorYAMLTrajectoryDefaults: the shipped config leaves dedup
// off and the billing flag unset, so turning dedup on later bills stored
// bytes unless an operator sets the kill switch explicitly.
func TestShippedCollectorYAMLTrajectoryDefaults(t *testing.T) {
	raw, err := os.ReadFile("../../config/collector.yaml")
	if err != nil {
		t.Fatal(err)
	}
	var cfg rootConfig
	if err := yaml.Unmarshal(raw, &cfg); err != nil {
		t.Fatal(err)
	}
	if err := cfg.Trajectory.Validate(); err != nil {
		t.Fatalf("shipped trajectory config is invalid: %v", err)
	}
	if cfg.Trajectory.BillDedupedBytes != nil {
		t.Fatal("bill_deduped_bytes must be left unset in the shipped config: an explicit false is the kill switch")
	}
	if cfg.Trajectory.CompactSpanAttrs || cfg.Trajectory.Normalize().Active() {
		t.Fatal("the shipped config must keep trajectory dedup off")
	}
	if cfg.Trajectory.SeenRedisMaxMB != 0 {
		t.Fatalf("seen_redis_max_mb must be 0 in the shipped config (got %d): by default only the fraction of Redis maxmemory bounds the shared seen store's reservations", cfg.Trajectory.SeenRedisMaxMB)
	}
	n := cfg.Trajectory.Normalize()
	if n.ItemsMaxRetries != trajectory.DefaultItemsMaxRetries || n.ItemsInsertTimeout != trajectory.DefaultItemsInsertTimeout ||
		n.MaxReuseAge != trajectory.DefaultMaxReuseAge || !n.SeenRedisEnabled() {
		t.Fatalf("shipped knobs differ from the defaults: %+v", n)
	}
}

func TestTrajectoryOptionsRedisBudget(t *testing.T) {
	for _, tc := range []struct {
		name, cap, policy, refused string
		maxmemory                  int
	}{
		{name: "unbounded", cap: "0", policy: "noeviction", refused: "redis_maxmemory_unset"},
		{name: "fraction only", cap: "0", policy: "noeviction", maxmemory: 128 << 20},
		{name: "absolute only", cap: "64", policy: "noeviction"},
		{name: "allkeys", cap: "0", policy: "allkeys-lru", maxmemory: 128 << 20, refused: "redis_allkeys_eviction"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			mr := miniredis.RunT(t)
			if err := mr.Server().Register("CONFIG", func(peer *redisserver.Peer, _ string, args []string) {
				if len(args) != 2 || args[0] != "get" || args[1] != "maxmemory*" {
					peer.WriteError("ERR unexpected CONFIG command")
					return
				}
				peer.WriteStrings([]string{"maxmemory", strconv.Itoa(tc.maxmemory), "maxmemory-policy", tc.policy})
			}); err != nil {
				t.Fatal(err)
			}
			rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
			defer rdb.Close()
			cfg, err := trajectory.ConfigFromEnv(trajectory.Config{Mode: trajectory.ModeOn, SeenRedisMaxMB: 99}, func(key string) string {
				if key == "FI_TRAJECTORY_SEEN_REDIS_MAX_MB" {
					return tc.cap
				}
				return ""
			})
			if err != nil {
				t.Fatal(err)
			}
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			logs := &guardedBuffer{}
			log := slog.New(slog.NewJSONHandler(logs, nil))
			opts := trajectoryOptions(ctx, log, cfg, nil, rdb, nil, nil)
			if tc.refused == "" {
				if len(opts) != 2 {
					t.Fatalf("expected to wire dedup, got %d options: %s", len(opts), logs.String())
				}
			} else if len(opts) != 0 || !strings.Contains(logs.String(), tc.refused) {
				t.Fatalf("expected dedup to stay off with reason %q, got %d options: %s", tc.refused, len(opts), logs.String())
			}
		})
	}
}

func getenvOf(env map[string]string) func(string) string {
	return func(k string) string { return env[k] }
}

func dedupOn(t *testing.T, env map[string]string) trajectory.Config {
	t.Helper()
	cfg, err := trajectory.ConfigFromEnv(trajectory.Config{}, func(k string) string {
		if k == "FI_TRAJECTORY_DEDUP_MODE" {
			return "on"
		}
		return env[k]
	})
	if err != nil {
		t.Fatal(err)
	}
	return cfg
}

func TestSeenRedisFromBuildsOnlyForActiveDedupWithAnAddress(t *testing.T) {
	active := dedupOn(t, nil)
	dormant, err := trajectory.ConfigFromEnv(trajectory.Config{}, noEnv)
	if err != nil {
		t.Fatal(err)
	}
	// No address: the store uses the collector's Redis.
	if c, err := seenRedisFrom(active, noEnv); c != nil || err != nil {
		t.Fatalf("no address must build nothing: %v %v", c, err)
	}
	// Dormant dedup builds and checks nothing, whatever the address (even
	// with the shared store off).
	addr := getenvOf(map[string]string{"FI_TRAJECTORY_SEEN_REDIS_ADDR": "seen:6379"})
	if c, err := seenRedisFrom(dormant, addr); c != nil || err != nil {
		t.Fatalf("dormant dedup must build nothing: %v %v", c, err)
	}
	dormantOff, err := trajectory.ConfigFromEnv(trajectory.Config{}, getenvOf(map[string]string{"FI_TRAJECTORY_SEEN_REDIS": "off"}))
	if err != nil {
		t.Fatal(err)
	}
	if c, err := seenRedisFrom(dormantOff, addr); c != nil || err != nil {
		t.Fatalf("dormant dedup must not refuse its seen Redis settings: %v %v", c, err)
	}
	// The store's own Redis takes its own password and TLS flag, never the
	// collector Redis's.
	c, err := seenRedisFrom(active, getenvOf(map[string]string{
		"FI_TRAJECTORY_SEEN_REDIS_ADDR":     "seen.example.internal:6380",
		"FI_TRAJECTORY_SEEN_REDIS_PASSWORD": "seenpass",
		"FI_AUTH_REDIS_PASSWORD":            "authpass",
		"FI_REDIS_TLS":                      "true",
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	if o := c.Options(); o.Addr != "seen.example.internal:6380" || o.Password != "seenpass" || o.TLSConfig != nil {
		t.Fatalf("the seen client must use its own address, password and TLS flag (addr %s, TLS %v)", o.Addr, o.TLSConfig != nil)
	}
	secure, err := seenRedisFrom(active, getenvOf(map[string]string{
		"FI_TRAJECTORY_SEEN_REDIS_ADDR": "seen.example.internal:6380",
		"FI_TRAJECTORY_SEEN_REDIS_TLS":  "true",
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer secure.Close()
	if o := secure.Options(); o.TLSConfig == nil || o.TLSConfig.ServerName != "seen.example.internal" {
		t.Fatal("FI_TRAJECTORY_SEEN_REDIS_TLS=true must connect the seen client with TLS")
	}
}

func TestSeenRedisFromRefusesWithoutShowingTheAddress(t *testing.T) {
	secret := "redis://:sup3rsecret@seen:6379/0"
	off := dedupOn(t, map[string]string{"FI_TRAJECTORY_SEEN_REDIS": "off"})
	_, err := seenRedisFrom(off, getenvOf(map[string]string{"FI_TRAJECTORY_SEEN_REDIS_ADDR": secret}))
	if err == nil || !strings.Contains(err.Error(), "FI_TRAJECTORY_SEEN_REDIS is off") || strings.Contains(err.Error(), "sup3rsecret") {
		t.Fatalf("an address with the shared store off must refuse, without the value: %v", err)
	}
	active := dedupOn(t, nil)
	bad := getenvOf(map[string]string{"FI_TRAJECTORY_SEEN_REDIS_ADDR": "rediss://:sup3rsecret@seen:notaport/x"})
	_, err = seenRedisFrom(active, bad)
	if err == nil || !strings.Contains(err.Error(), "FI_TRAJECTORY_SEEN_REDIS_ADDR") || strings.Contains(err.Error(), "sup3rsecret") {
		t.Fatalf("an invalid seen address must be named, never shown: %v", err)
	}
	_, err = seenRedisFrom(active, getenvOf(map[string]string{
		"FI_TRAJECTORY_SEEN_REDIS_ADDR": "seen:6379",
		"FI_TRAJECTORY_SEEN_REDIS_TLS":  "sometimes",
	}))
	if err == nil || !strings.Contains(err.Error(), "FI_TRAJECTORY_SEEN_REDIS_TLS") {
		t.Fatalf("an invalid seen TLS flag must be named: %v", err)
	}
}

// keyCommands counts the commands one client sends that name key.
type keyCommands struct {
	key string
	n   atomic.Int64
}

func (h *keyCommands) DialHook(next redis.DialHook) redis.DialHook { return next }

func (h *keyCommands) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		for _, arg := range cmd.Args()[1:] {
			if arg == h.key {
				h.n.Add(1)
			}
		}
		return next(ctx, cmd)
	}
}

func (h *keyCommands) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return next
}

// TestNewSeenStoreNamesItsRedisNextToTheGateKey: the store keeps its id on
// the Redis it uses and names that id on the collector's Redis, so the
// backend can tell which Redis to reset.
func TestNewSeenStoreNamesItsRedisNextToTheGateKey(t *testing.T) {
	cfg := dedupOn(t, nil)
	for _, separate := range []bool{true, false} {
		collector, own := miniredis.RunT(t), miniredis.RunT(t)
		rdb := redis.NewClient(&redis.Options{Addr: collector.Addr()})
		defer rdb.Close()
		var seenRdb *redis.Client
		storeMr := collector
		if separate {
			seenRdb = redis.NewClient(&redis.Options{Addr: own.Addr()})
			defer seenRdb.Close()
			storeMr = own
		}
		if err := newSeenStore(cfg, rdb, seenRdb).WriteLocation(context.Background()); err != nil {
			t.Fatal(err)
		}
		id, err := storeMr.Get(trajectory.SeenStoreIDKey)
		if err != nil || id == "" {
			t.Fatalf("separate=%v: the store's Redis must hold its id: %v", separate, err)
		}
		if last, _ := collector.Get(trajectory.SeenStoreLastKey); last != id {
			t.Fatalf("separate=%v: the collector's Redis must name the store id: %q, want %q", separate, last, id)
		}
		if separate && collector.Exists(trajectory.SeenStoreIDKey) {
			t.Fatal("a separate store's id must not land on the collector's Redis")
		}
	}
}

// TestTrajectoryOptionsBuildsAStoreThatNamesItsRedis: the store
// trajectoryOptions wires keeps its id on its own Redis and names it on the
// collector's.
func TestTrajectoryOptionsBuildsAStoreThatNamesItsRedis(t *testing.T) {
	var built *trajectory.SeenStore
	orig := buildSeenStore
	buildSeenStore = func(cfg trajectory.Config, rdb, seenRdb *redis.Client) *trajectory.SeenStore {
		built = orig(cfg, rdb, seenRdb)
		return built
	}
	t.Cleanup(func() { buildSeenStore = orig })
	collector, own := miniredis.RunT(t), miniredis.RunT(t)
	if err := own.Server().Register("CONFIG", func(peer *redisserver.Peer, _ string, _ []string) {
		peer.WriteStrings([]string{"maxmemory", strconv.Itoa(128 << 20), "maxmemory-policy", "noeviction"})
	}); err != nil {
		t.Fatal(err)
	}
	rdb := redis.NewClient(&redis.Options{Addr: collector.Addr()})
	defer rdb.Close()
	seenRdb := redis.NewClient(&redis.Options{Addr: own.Addr()})
	defer seenRdb.Close()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	log := slog.New(slog.NewJSONHandler(io.Discard, nil))
	if opts := trajectoryOptions(ctx, log, dedupOn(t, nil), nil, rdb, seenRdb, nil); len(opts) != 2 || built == nil {
		t.Fatalf("dedup must be wired through buildSeenStore: %d options", len(opts))
	}
	if err := built.WriteLocation(ctx); err != nil {
		t.Fatal(err)
	}
	id, err := own.Get(trajectory.SeenStoreIDKey)
	if err != nil || id == "" {
		t.Fatalf("the store's own Redis must hold its id: %v", err)
	}
	if last, _ := collector.Get(trajectory.SeenStoreLastKey); last != id {
		t.Fatalf("the collector's Redis must name the store id: %q, want %q", last, id)
	}
}

// TestTrajectoryOptionsSeenStoreChecksItsOwnRedis: with a separate seen
// Redis, the startup memory check reads that Redis and not the collector's,
// and the gate still reads its key on the collector's Redis.
func TestTrajectoryOptionsSeenStoreChecksItsOwnRedis(t *testing.T) {
	memory := func(t *testing.T, mr *miniredis.Miniredis, maxmemory int) {
		t.Helper()
		if err := mr.Server().Register("CONFIG", func(peer *redisserver.Peer, _ string, args []string) {
			if len(args) != 2 || args[0] != "get" || args[1] != "maxmemory*" {
				peer.WriteError("ERR unexpected CONFIG command")
				return
			}
			peer.WriteStrings([]string{"maxmemory", strconv.Itoa(maxmemory), "maxmemory-policy", "noeviction"})
		}); err != nil {
			t.Fatal(err)
		}
	}
	cfg := dedupOn(t, nil)
	for _, tc := range []struct {
		name                  string
		collectorMax, seenMax int
		wired                 bool
	}{
		{name: "seen bounded, collector unbounded", seenMax: 128 << 20, wired: true},
		{name: "seen unbounded, collector bounded", collectorMax: 128 << 20},
	} {
		t.Run(tc.name, func(t *testing.T) {
			collector, seen := miniredis.RunT(t), miniredis.RunT(t)
			memory(t, collector, tc.collectorMax)
			memory(t, seen, tc.seenMax)
			rdb := redis.NewClient(&redis.Options{Addr: collector.Addr()})
			defer rdb.Close()
			seenRdb := redis.NewClient(&redis.Options{Addr: seen.Addr()})
			defer seenRdb.Close()
			collectorGate := &keyCommands{key: trajectory.DefaultGateKey}
			seenGate := &keyCommands{key: trajectory.DefaultGateKey}
			rdb.AddHook(collectorGate)
			seenRdb.AddHook(seenGate)
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			logs := &guardedBuffer{}
			log := slog.New(slog.NewJSONHandler(logs, nil))
			opts := trajectoryOptions(ctx, log, cfg, nil, rdb, seenRdb, nil)
			if wired := len(opts) == 2; wired != tc.wired {
				t.Fatalf("wired %v, want %v: %s", wired, tc.wired, logs.String())
			}
			if !strings.Contains(logs.String(), "trajectory_seen_redis_separate") {
				t.Fatalf("a separate seen Redis must be logged: %s", logs.String())
			}
			if !tc.wired {
				return
			}
			// The gate's first check reads its key at once, on the
			// collector's Redis only.
			deadline := time.Now().Add(5 * time.Second)
			for collectorGate.n.Load() == 0 && time.Now().Before(deadline) {
				time.Sleep(10 * time.Millisecond)
			}
			if collectorGate.n.Load() == 0 || seenGate.n.Load() != 0 {
				t.Fatalf("gate key reads: collector %d, seen %d", collectorGate.n.Load(), seenGate.n.Load())
			}
		})
	}
}

// Even retry-friendly URL settings on the shipping auth client cannot turn a
// failed INFO into admission. Only a new refresh may observe recovery.
func TestSeenPolicyShippingClient(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb, err := newRedisClient("redis://"+mr.Addr()+"/0?max_retries=5&read_timeout=5s", "", noEnv)
	if err != nil {
		t.Fatal(err)
	}
	defer rdb.Close()
	var probes atomic.Int64
	release := make(chan struct{})
	mr.Server().SetPreHook(func(p *redisserver.Peer, cmd string, _ ...string) bool {
		if !strings.EqualFold(cmd, "INFO") {
			return false
		}
		switch probes.Add(1) {
		case 1:
			p.WriteError("LOADING synthetic temporary failure")
			return true
		case 2:
			select {
			case <-release:
			case <-time.After(time.Second):
			}
		}
		p.WriteBulk("used_memory:1\r\nmaxmemory:67108864\r\nmaxmemory_policy:noeviction\r\n")
		return true
	})
	now := time.Now()
	s := trajectory.NewSeenStoreWithOptions(rdb, trajectory.SeenOptions{Now: func() time.Time { return now }})
	items := []trajectory.Item{{ProjectID: "11111111-1111-4111-8111-111111111111", ScopeID: "session", ItemHash: strings.Repeat("a", 64)}}
	stamp := trajectory.SeenStamp{Committer: trajectory.SeenCommitterToken("trace")}
	ctx := context.Background()
	s.Commit(ctx, items, stamp)
	if probes.Load() != 1 || s.Stats().BudgetSkips != 1 {
		t.Fatalf("failed probe retried/admitted: calls=%d stats=%+v", probes.Load(), s.Stats())
	}
	now = now.Add(time.Minute)
	short, cancel := context.WithTimeout(ctx, 100*time.Millisecond)
	start := time.Now()
	s.Commit(short, items, stamp)
	elapsed := time.Since(start)
	cancel()
	close(release)
	if elapsed > 400*time.Millisecond || probes.Load() != 2 || s.Stats().BudgetSkips != 2 {
		t.Fatalf("short socket deadline elapsed=%v calls=%d stats=%+v", elapsed, probes.Load(), s.Stats())
	}
	other := trajectory.NewSeenStoreFor(trajectory.Config{}, rdb)
	if d := other.Check(ctx, items, trajectory.SeenCommitterToken("remote")).Decisions; len(d) != 1 || d[0].Class != trajectory.SeenNew {
		t.Fatalf("unusable sample admitted: %v", d)
	}
	now = now.Add(time.Minute)
	s.Commit(ctx, items, stamp)
	if probes.Load() != 3 || s.Stats().BudgetSkips != 2 {
		t.Fatalf("fresh refresh failed: calls=%d stats=%+v", probes.Load(), s.Stats())
	}
	if d := trajectory.NewSeenStoreFor(trajectory.Config{}, rdb).Check(ctx, items, trajectory.SeenCommitterToken("remote")).Decisions; len(d) != 1 || d[0].Class != trajectory.SeenReuseOther {
		t.Fatalf("fresh response did not restore remote reuse: %v", d)
	}
}
