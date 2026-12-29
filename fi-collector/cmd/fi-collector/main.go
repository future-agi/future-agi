// Command fi-collector — OTLP gRPC receiver → CH 25.3 spans writer.
//
// Operating modes:
//   - Standalone Docker (`docker-compose.standalone.yml`): runs as its own
//     service in front of a CH 25.3 cluster. The default.
//   - Embedded (planned): exposes a Go-API NewEmbedded() so the Django
//     `web` container can fork this in-process for single-binary deploys.
//     Out of scope for the first cut.
//
// Config priority (later overrides earlier):
//  1. Defaults coded into chwriter.New / server.New
//  2. YAML file path from --config (or /etc/fi-collector/config.yaml)
//  3. Environment overrides (FI_CH_URL, FI_GRPC_ADDR, FI_HTTP_ADDR,
//     FI_INGEST_BUDGET_MIB, FI_OTLP_MAX_BODY_MIB, FI_GRPC_MAX_RECV_MIB,
//     FI_OTLP_MAX_CONNECTIONS, FI_INGEST_MAX_WAIT, FI_INSERT_CONCURRENCY,
//     FI_INGEST_BATCH_SIZE, FI_SHUTDOWN_DRAIN_TIMEOUT, FI_DEAD_LETTER_FILE,
//     FI_ADMIN_ADDR, FI_PII_SCRUB, FI_PII_PHONE_MATCHER, ID_TOKEN_SECRET,
//     FI_REQUIRE_ID_TOKEN_SECRET, ...)
//
// Health surfaces (admin listener, default :9464):
//   - /healthz (HTTP 200 unless writer dead-letter rate > threshold)
//   - /metrics (Prometheus text: usage event counters, always HTTP 200)
//   - Structured logs on stderr (JSON lines)
package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"log/slog"
	"math"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"runtime"
	"runtime/debug"
	"runtime/metrics"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"github.com/future-agi/future-agi/fi-collector/pkg/chwriter"
	"github.com/future-agi/future-agi/fi-collector/pkg/observedcatalog"
	"github.com/future-agi/future-agi/fi-collector/pkg/pricing"
	"github.com/future-agi/future-agi/fi-collector/pkg/server"
	"github.com/future-agi/future-agi/fi-collector/pkg/traceavailable"
	"github.com/future-agi/future-agi/fi-collector/pkg/trajectory"
	"github.com/redis/go-redis/v9"
	"gopkg.in/yaml.v3"
)

type rootConfig struct {
	Writer     chwriter.Config               `yaml:"writer"`
	Server     server.Config                 `yaml:"server"`
	Auth       auth.Config                   `yaml:"auth"`
	Observed   observedcatalog.RuntimeConfig `yaml:"observed_catalog"`
	Trajectory trajectory.Config             `yaml:"trajectory"`
	Catalog    struct {
		Mode string `yaml:"mode"`
	} `yaml:"catalog"`
	PropertyCatalog struct {
		Mode string `yaml:"mode"`
	} `yaml:"property_catalog"`
	Admin struct {
		Addr string `yaml:"addr"`
	} `yaml:"admin"`
}

func resolveAdminAddr(cfg rootConfig) string {
	if addr := strings.TrimSpace(cfg.Admin.Addr); addr != "" {
		return addr
	}
	return ":9464"
}

func main() {
	var configPath string
	flag.StringVar(&configPath, "config", "/etc/fi-collector/config.yaml", "path to YAML config")
	flag.Parse()

	log := slog.New(slog.NewJSONHandler(os.Stderr, &slog.HandlerOptions{Level: slog.LevelInfo}))

	applyContainerMemoryLimit(log, os.Getenv("GOMEMLIMIT"), cgroupRoot)
	cfg := loadConfig(log, configPath)
	if err := applyEnvOverrides(log, &cfg); err != nil {
		log.Error("invalid environment override", "err", err)
		os.Exit(1)
	}

	cfg.Writer.Logger = log
	writer, err := chwriter.New(cfg.Writer)
	if err != nil {
		log.Error("chwriter init failed", "err", err)
		os.Exit(1)
	}
	defer writer.Close()

	authEnabled := cfg.Auth.IsEnabled()
	piiOption, err := server.StartupPIIScrubOption(log, authEnabled, os.Getenv)
	if err != nil {
		log.Error("invalid PII scrub configuration", "err", err)
		os.Exit(1)
	}
	if !authEnabled {
		log.Error("PostgreSQL auth configuration is required (auth.pg_write, FI_PG_WRITE, or FI_PG_WRITE_{HOST,PORT,DATABASE,USER}) — without it the collector cannot resolve API keys or project IDs")
		os.Exit(1)
	}

	var rdb *redis.Client
	if cfg.Auth.RedisAddr != "" {
		rdb, err = newRedisClient(cfg.Auth.RedisAddr, cfg.Auth.RedisPass, os.Getenv)
		if err != nil {
			log.Error("invalid Redis configuration", "err", err)
			os.Exit(1)
		}
		defer rdb.Close()
	} else {
		log.Warn("FI_AUTH_REDIS_ADDR not set — quota enforcement, usage metering, key-revocation and project-delete cache invalidation are disabled; auth cache entries only expire via TTL")
	}

	authenticator, err := auth.New(context.Background(), cfg.Auth, rdb, log)
	if err != nil {
		log.Error("auth init failed", "err", err)
		os.Exit(1)
	}
	defer authenticator.Close()

	var bufferedUsage *auth.UsageEmitter
	var usageEmitter server.UsageEmitter = server.NoopUsageEmitter{}
	var metering server.Metering = server.NoopMetering{}
	if rdb != nil {
		if cfg.Auth.UsageEventsOn() {
			bufferedUsage = auth.NewBufferedUsageEmitter(rdb, authenticator.PGRead(), log, cfg.Auth.UsageEventsMaxLen)
			usageEmitter = bufferedUsage
		} else {
			log.Info("usage events off (USAGE_EVENTS_ENABLED=false): nothing writes the usage:events stream")
		}
		metering = auth.NewMetering(rdb, authenticator.PGRead(), log)
	}

	priceTable := loadPriceTable(log, os.Getenv("FI_PRICING_JSON"))
	var pricer *pricing.Pricer
	var custom *pricing.CustomPricing
	if priceTable != nil {
		if authenticator != nil && authenticator.PGRead() != nil {
			custom = pricing.NewCustomPricing(authenticator.PGRead(), 10*time.Minute, log)
		}
		pricer = pricing.New(priceTable, custom)
	}

	ctx, cancel := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer cancel()

	if custom != nil && rdb != nil {
		go custom.WatchInvalidations(ctx, rdb)
	}

	// Sync a newer price table in the background; boot never waits on it.
	if pricer != nil {
		url, interval := catalogueSyncSettings(log, os.LookupEnv)
		if syncer := pricing.NewSyncer(pricer, priceTable, url, interval, log); syncer != nil {
			go syncer.Run(ctx)
		} else {
			log.Info("pricing catalogue sync off; pricing from the loaded table")
		}
	}

	opts := []server.Option{server.WithLogger(log), piiOption}
	if pricer != nil {
		opts = append(opts, server.WithPricer(pricer))
	}
	seenRdb, err := seenRedisFrom(cfg.Trajectory, os.Getenv)
	if err != nil {
		log.Error("invalid trajectory seen-store Redis configuration", "err", err)
		os.Exit(1)
	}
	if seenRdb != nil {
		defer seenRdb.Close()
	}
	opts = append(opts, trajectoryOptions(ctx, log, cfg.Trajectory, writer, rdb, seenRdb, authenticator)...)
	var replayDone chan struct{}
	var finalReplay func(context.Context) (int, error)
	if cfg.Observed.Mode != "disabled" {
		catalog, err := observedcatalog.NewWriter(cfg.Observed.Spool, cfg.Observed.Limits)
		if err != nil {
			log.Error("observed catalog spool init failed", "err", err)
			os.Exit(1)
		}
		defer catalog.Close()
		var publisher observedcatalog.Publisher
		replay := catalog.Replay
		if cfg.Observed.Mode == "kafka" {
			producer, err := observedcatalog.NewProducer(cfg.Observed.Kafka)
			if err != nil {
				log.Error("observed catalog producer init failed", "err", err)
				os.Exit(1)
			}
			defer producer.Close()
			publisher = producer
		} else {
			// direct: no Kafka; replay writes the index with the consumer's sink.
			sink, err := observedcatalog.NewClickHouseSink(cfg.Observed.ClickHouse)
			if err != nil {
				log.Error("observed catalog ClickHouse sink init failed", "err", err)
				os.Exit(1)
			}
			replay, publisher = catalog.ReplayMerged, sink
		}
		opts = append(opts, server.WithPropertyCatalogWriter(catalog))
		replayDone = make(chan struct{})
		go func() {
			defer close(replayDone)
			runObservedReplay(ctx, replay, publisher, cfg.Observed.ReplayInterval, log)
		}()
		finalReplay = func(ctx context.Context) (int, error) { return replay(ctx, publisher) }
	}
	traceNotifications, err := traceavailable.FromEnv(log)
	if err != nil {
		log.Error("Error Feed notification configuration failed", "error", err)
		os.Exit(1)
	}
	if traceNotifications != nil {
		if cfg.Writer.AsyncInsert {
			log.Error("Error Feed stored-root notifications require synchronous ClickHouse inserts")
			os.Exit(1)
		}
		opts = append(opts, server.WithTraceNotifier(traceNotifications))
	}
	opts = append(opts, server.WithDeletedTraceLookup(writer))
	srv := server.New(cfg.Server, writer, authenticator, usageEmitter, metering, opts...)

	// Admin HTTP server — internal only: /healthz and /metrics.
	// A disabled emitter has no worker or counters to report.
	usageStats, _ := usageEmitter.(usageReporter)
	go runAdmin(resolveAdminAddr(cfg), writer, authenticator, srv, usageStats, log)

	startAuthWatchers(ctx, authenticator)

	logStarting(log, cfg)
	runErr := srv.Run(ctx)
	bufferedUsage.Close()
	if traceNotifications != nil {
		drainCtx, stopDrain := context.WithTimeout(context.Background(), 10*time.Second)
		if err := traceNotifications.Shutdown(drainCtx); err != nil {
			log.Warn("Error Feed notification shutdown left a gap", "error", err)
		}
		stopDrain()
	}
	unexpectedExit := runErr != nil && ctx.Err() == nil
	if unexpectedExit {
		log.Error("server exited with error; draining catalog lifecycle", "err", runErr)
	}
	// Server.Run has completed its final canonical drain and synchronous spool
	// handoff. Unpublished observations remain durable for the next startup.
	cancel()
	if replayDone != nil {
		<-replayDone
		// One bounded attempt at the final drain's observations: a Kubernetes
		// emptyDir spool does not outlive the pod.
		final, stopFinal := context.WithTimeout(context.Background(), 5*time.Second)
		if count, err := finalReplay(final); err != nil {
			log.Warn("observed catalog final replay incomplete; spool retained", "delivered", count, "err", err)
		}
		stopFinal()
	}
	log.Info("shutdown complete", "stats", writer.Snapshot())
	if unexpectedExit {
		os.Exit(1)
	}
}

// loadPriceTable resolves the token-pricing table. FI_PRICING_JSON is
// best-effort: a bad override file must not silently disable pricing for
// every span, so a failed override load falls back to the embedded snapshot
// (with a warn log — pricing still works — rather than an error log) rather
// than returning nil. Only a failure of the embedded snapshot itself
// (near-impossible — it's compiled in) leaves pricing disabled and logs at
// Error.
func loadPriceTable(log *slog.Logger, path string) *pricing.Table {
	table, err := pricing.LoadTable(path)
	if err != nil && path != "" {
		// Pricing still works on this path — the embedded snapshot load
		// below succeeds — so Warn, not Error; Error is reserved for the
		// double-failure case below.
		log.Warn("FI_PRICING_JSON override load failed; falling back to embedded pricing snapshot",
			"env", "FI_PRICING_JSON", "path", path, "err", err)
		table, err = pricing.LoadTable("")
	}
	if err != nil {
		log.Error("pricing table load failed; token-based cost disabled", "err", err)
	}
	if table != nil && table.Skipped > 0 {
		log.Warn("pricing table loaded with skipped entries", "skipped", table.Skipped)
	}
	return table
}

// catalogueSyncSettings reads FI_PRICING_CATALOGUE_URL and
// FI_PRICING_SYNC_INTERVAL. An unset URL syncs from pricing.DefaultCatalogueURL,
// unless FI_PRICING_JSON pins a file, which the sync would otherwise replace.
// A URL set to "" turns the sync off.
func catalogueSyncSettings(log *slog.Logger, lookup func(string) (string, bool)) (string, time.Duration) {
	url, set := lookup("FI_PRICING_CATALOGUE_URL")
	if !set {
		if pinned, _ := lookup("FI_PRICING_JSON"); pinned != "" {
			url = ""
		} else {
			url = pricing.DefaultCatalogueURL
		}
	}
	var interval time.Duration
	if v, _ := lookup("FI_PRICING_SYNC_INTERVAL"); v != "" {
		d, err := time.ParseDuration(v)
		if err != nil {
			log.Warn("FI_PRICING_SYNC_INTERVAL is not a duration; using the default", "value", v, "err", err)
		}
		interval = d
	}
	return url, interval
}

func loadConfig(log *slog.Logger, path string) rootConfig {
	cfg := rootConfig{}
	b, err := os.ReadFile(path)
	if err != nil {
		if os.IsNotExist(err) {
			log.Warn("config file not found — using defaults + env overrides", "path", path)
			return cfg
		}
		log.Error("read config failed", "path", path, "err", err)
		os.Exit(1)
	}
	if err := yaml.Unmarshal(b, &cfg); err != nil {
		log.Error("parse config failed", "err", err)
		os.Exit(1)
	}
	return cfg
}

// logStarting masks a password in FI_CH_URL (http://user:pass@host works:
// Go's HTTP client sends it as basic auth) so it never reaches the logs.
func logStarting(log *slog.Logger, cfg rootConfig) {
	chURL := "<unparseable>"
	if u, err := url.Parse(cfg.Writer.URL); err == nil {
		chURL = u.Redacted()
	}
	log.Info("starting",
		"grpc_addr", cfg.Server.GRPCAddr,
		"http_addr", cfg.Server.HTTPAddr,
		"admin_addr", resolveAdminAddr(cfg),
		"ch_url", chURL,
		"trajectory_mode", cfg.Trajectory.Mode,
		"bill_deduped_bytes", cfg.Trajectory.BillsDedupedBytes(),
	)
}

// applyEnvOverrides — surgical, only the fields ops most often need to
// override at runtime without baking a new image.
func applyEnvOverrides(log *slog.Logger, c *rootConfig) error {
	if v := os.Getenv("FI_CH_URL"); v != "" {
		c.Writer.URL = v
	}
	if v := os.Getenv("FI_CH_DATABASE"); v != "" {
		c.Writer.Database = v
	}
	if v := os.Getenv("FI_CH_USERNAME"); v != "" {
		c.Writer.Username = v
	}
	if v := os.Getenv("FI_CH_PASSWORD"); v != "" {
		c.Writer.Password = v
	}
	if v := os.Getenv("FI_CH_AUTH_MODE"); v != "" {
		c.Writer.AuthMode = v
	}
	if v := os.Getenv("FI_CH_TOKEN_FILE"); v != "" {
		c.Writer.TokenFile = v
	}
	if v := os.Getenv("FI_CH_CA_CERT_FILE"); v != "" {
		c.Writer.CACertFile = v
	}
	if v := strings.TrimSpace(os.Getenv("FI_CH_ALLOW_INSECURE_HTTP")); v != "" {
		if b, err := strconv.ParseBool(v); err == nil {
			c.Writer.AllowInsecureHTTP = b
		} else {
			log.Warn("ignoring invalid FI_CH_ALLOW_INSECURE_HTTP", "value", v)
		}
	}
	for _, o := range []struct {
		env    string
		target *int
	}{
		{"FI_INGEST_BUDGET_MIB", &c.Server.IngestBudgetMiB},
		{"FI_OTLP_MAX_BODY_MIB", &c.Server.MaxBodyMiB},
		{"FI_OTLP_MAX_CONNECTIONS", &c.Server.MaxConnections},
		{"FI_INSERT_CONCURRENCY", &c.Server.InsertConcurrency},
		{"FI_INGEST_BATCH_SIZE", &c.Server.BatchMaxRows},
	} {
		if v := os.Getenv(o.env); v != "" {
			if n, err := strconv.Atoi(v); err == nil && n > 0 {
				*o.target = n
			} else {
				log.Warn("ignoring invalid "+o.env, "value", v)
			}
		}
	}
	// FI_INGEST_MAX_WAIT: a Go duration ("2s", "1500ms"), the longest a
	// request waits for the ingest budget before it is refused as busy.
	if v := os.Getenv("FI_INGEST_MAX_WAIT"); v != "" {
		if d, err := time.ParseDuration(v); err == nil && d > 0 {
			c.Server.IngestMaxWait = d
		} else {
			log.Warn("ignoring invalid FI_INGEST_MAX_WAIT (want a duration such as 2s)", "value", v)
		}
	}
	// FI_SHUTDOWN_DRAIN_TIMEOUT: a Go duration ("5s"), how long shutdown
	// waits on calls and ClickHouse before the rest is dead-lettered.
	if v := os.Getenv("FI_SHUTDOWN_DRAIN_TIMEOUT"); v != "" {
		if d, err := time.ParseDuration(v); err == nil && d > 0 {
			c.Server.ShutdownDrainTimeout = d
		} else {
			log.Warn("ignoring invalid FI_SHUTDOWN_DRAIN_TIMEOUT (want a duration such as 5s)", "value", v)
		}
	}
	// FI_BATCH_MAX_AGE: a Go duration ("200ms", "5s"), how long an unfilled
	// batch waits before flushing to ClickHouse. Production default stays 5s.
	if v := os.Getenv("FI_BATCH_MAX_AGE"); v != "" {
		if d, err := time.ParseDuration(v); err == nil && d > 0 {
			c.Server.BatchMaxAge = d
		} else {
			log.Warn("ignoring invalid FI_BATCH_MAX_AGE (want a duration such as 5s)", "value", v)
		}
	}
	// FI_GZIP_INFLIGHT_MIB bounded gzip requests only. One budget now bounds
	// every OTLP request, so it is not read: setting it to a gzip-sized value
	// would otherwise shrink the whole budget.
	if v := os.Getenv("FI_GZIP_INFLIGHT_MIB"); v != "" {
		log.Warn("FI_GZIP_INFLIGHT_MIB is no longer read; the ingest budget for every OTLP request is FI_INGEST_BUDGET_MIB", "value", v)
	}
	if v := strings.TrimSpace(os.Getenv("FI_ADMIN_ADDR")); v != "" {
		c.Admin.Addr = v
	}
	if v := os.Getenv("FI_GRPC_ADDR"); v != "" {
		c.Server.GRPCAddr = v
	}
	if v := os.Getenv("FI_HTTP_ADDR"); v != "" {
		// `FI_HTTP_ADDR=disable` (or `off`) turns the OTLP/HTTP listener
		// off entirely. Useful when deploying behind an external HTTP
		// gateway that strips OTLP/HTTP at the edge. The string `disable`
		// is more obvious in compose env lines than an empty value, which
		// docker compose silently swallows.
		switch v {
		case "disable", "off":
			c.Server.HTTPAddr = ""
		default:
			c.Server.HTTPAddr = v
		}
	}
	if v := os.Getenv("FI_GRPC_MAX_RECV_MIB"); v != "" {
		if n, err := strconv.Atoi(v); err == nil && n > 0 {
			c.Server.GRPCMaxRecvMiB = n
		} else {
			// Silent fallback here would reproduce the silent-loss failure
			// mode this knob exists to fix — an operator must see it.
			log.Warn("ignoring invalid FI_GRPC_MAX_RECV_MIB", "value", v)
		}
	}
	if os.Getenv("FI_MAX_PENDING_ROWS") != "" || c.Server.ObsoleteMaxPendingRows != nil {
		return fmt.Errorf("FI_MAX_PENDING_ROWS / server.max_pending_rows is obsolete; use FI_INGEST_BUDGET_MIB (byte admission), not a row cap")
	}
	if v := os.Getenv("FI_DEAD_LETTER_FILE"); v != "" {
		c.Writer.DeadLetterFile = v
	}
	// Explicit connection strings keep their TLS/options and take precedence
	// over separate fields. Still reject partial fields so a typo cannot silently
	// select another database via URI/YAML fallback. Errors contain names only.
	for _, endpoint := range []struct {
		prefix string
		target *string
	}{
		{"FI_PG_WRITE", &c.Auth.PGWrite},
		{"FI_PG_READ", &c.Auth.PGRead},
	} {
		fields, err := auth.EndpointFromEnv(os.Getenv, endpoint.prefix)
		if err != nil {
			return err
		}
		if uri := os.Getenv(endpoint.prefix); uri != "" {
			*endpoint.target = uri
		} else if fields != "" {
			*endpoint.target = fields
		}
	}
	if v := os.Getenv("FI_AUTH_REDIS_ADDR"); v != "" {
		c.Auth.RedisAddr = v
	}
	if v := os.Getenv("FI_AUTH_REDIS_PASSWORD"); v != "" {
		c.Auth.RedisPass = v
	}
	// Same variables as the Django emitter (tfc/settings/settings.py).
	if v := os.Getenv("USAGE_EVENTS_ENABLED"); v != "" {
		on := false
		switch strings.ToLower(strings.TrimSpace(v)) {
		case "true", "1", "yes", "on":
			on = true
		}
		c.Auth.UsageEvents = &on
	}
	if v := strings.TrimSpace(os.Getenv("USAGE_EVENTS_MAX_LEN")); v != "" {
		n, err := strconv.ParseInt(v, 10, 64)
		if err != nil || n <= 0 {
			return fmt.Errorf("USAGE_EVENTS_MAX_LEN must be a positive integer")
		}
		c.Auth.UsageEventsMaxLen = n
	}
	if v := strings.TrimSpace(os.Getenv("FI_MAX_PROJECT_VERSION_KEYS")); v != "" {
		n, err := strconv.Atoi(v)
		if err != nil {
			return fmt.Errorf("FI_MAX_PROJECT_VERSION_KEYS must be an integer")
		}
		c.Auth.MaxProjectVersionKeys = n // 0 or below means the default
	}
	if v, ok := os.LookupEnv("FI_API_SECRET_PEPPER"); ok {
		c.Auth.APISecretPepper = v
	}
	if v, ok := os.LookupEnv("FI_API_SECRET_PEPPERS_RETIRED"); ok {
		c.Auth.APISecretPeppersRetired = v
	}
	if err := c.Auth.ValidateAPISecretPeppers(); err != nil {
		return err
	}
	if (c.Catalog.Mode != "" && c.Catalog.Mode != "disabled") || (c.PropertyCatalog.Mode != "" && c.PropertyCatalog.Mode != "disabled") {
		return fmt.Errorf("legacy catalog YAML mode is obsolete; configure observed_catalog")
	}
	var err error
	c.Observed, err = observedcatalog.RuntimeFromEnv(c.Observed, os.Getenv)
	if err != nil {
		return err
	}
	if c.Observed.Mode != "disabled" && c.Writer.AsyncInsert {
		return fmt.Errorf("observed catalog requires confirmed canonical inserts; async_insert without wait is unsupported")
	}
	c.Trajectory, err = trajectory.ConfigFromEnv(c.Trajectory, os.Getenv)
	if err != nil {
		return err
	}
	if c.Trajectory.Mode != trajectory.ModeOff && c.Writer.AsyncInsert {
		// Pointer rows must be confirmed (and refused synchronously when a
		// column is missing); async_insert without wait gives neither.
		return fmt.Errorf("trajectory dedup requires synchronous ClickHouse inserts; async_insert is unsupported with FI_TRAJECTORY_DEDUP_MODE=%s", c.Trajectory.Mode)
	}
	// The store ships dormant: every enable setting stops the collector. The
	// gate and the rest of the enable path stay wired (trajectoryOptions) for
	// the release that lifts this.
	return c.Trajectory.RequireDormant()
}

// authWatchers is the part of the authenticator that runs in the background.
type authWatchers interface {
	WatchRevocations(context.Context)
	WatchPIISettings(context.Context)
	WatchRoutingColumns(context.Context)
}

// startAuthWatchers runs the loops that keep the authenticator current until
// ctx is cancelled: cache eviction on revocation, the refresh of project PII
// redaction settings, and the check for the columns sandbox-key routing
// needs. Without the last, no sandbox key is ever routed.
func startAuthWatchers(ctx context.Context, a authWatchers) {
	go a.WatchRevocations(ctx)
	go a.WatchPIISettings(ctx)
	go a.WatchRoutingColumns(ctx)
}

// routingReporter is the part of the authenticator /healthz reads.
type routingReporter interface {
	RoutingSnapshot() auth.RoutingSnapshot
}

// healthBody is the /healthz body. The simulation routing counters are in the
// body only; they never change the status code. Nor does lost span data: while
// RowsLost or DeadLetterWriteFailures is non-zero the body adds
// "degraded": true and "degraded_reasons", and the status code stays what
// healthStatus decides.
func healthBody(status string, stats chwriter.Stats, router routingReporter) map[string]any {
	body := map[string]any{"status": status, "stats": stats}
	if router != nil {
		body["simulation_routing"] = router.RoutingSnapshot().Body()
	}
	if reasons := degradedReasons(stats); len(reasons) > 0 {
		body["degraded"] = true
		body["degraded_reasons"] = reasons
	}
	return body
}

// degradedReasons names the writer loss counters that are non-zero, or is nil
// when none is. The counters are totals since the process started.
func degradedReasons(stats chwriter.Stats) []string {
	var reasons []string
	if stats.RowsLost > 0 {
		reasons = append(reasons, "rows_lost")
	}
	if stats.DeadLetterWriteFailures > 0 {
		reasons = append(reasons, "dead_letter_write_failures")
	}
	return reasons
}

// healthStatus is the /healthz status code and status: 503 "unhealthy" once
// more than 100 span batches finished and more than half of them failed, else
// 200 "ok". Lost rows do not make it 503: that would take the pod out of
// service during a ClickHouse outage and refuse more data, not less. Callers
// pass Writer.HealthSnapshot, which excludes batches whose dead-letter writes
// failed from this readiness ratio while the full Snapshot remains observable.
func healthStatus(s chwriter.Stats) (int, string) {
	denom := s.BatchesInserted + s.BatchesFailed
	if denom > 100 && s.BatchesFailed*2 > denom {
		return 503, "unhealthy"
	}
	return 200, "ok"
}

// ingestReporter is the part of the server /healthz reads.
type ingestReporter interface {
	IngestStats() server.IngestStats
}

// withIngest adds the ingest budget's use and the refused OTLP requests to a
// /healthz body.
func withIngest(body map[string]any, ingest ingestReporter) map[string]any {
	if ingest != nil {
		body["ingest"] = ingest.IngestStats()
	}
	return body
}

// buildInfo identifies the running binary so a benchmark report can name the
// revision it measured. The VCS fields are present only when the binary was built
// from a git checkout with VCS stamping; a container build without .git sets
// FI_BUILD_REVISION instead. Nothing here is secret.
func buildInfo(getenv func(string) string) map[string]any {
	info := map[string]any{"go_version": runtime.Version()}
	if bi, ok := debug.ReadBuildInfo(); ok {
		if bi.Main.Path != "" {
			info["module"] = bi.Main.Path
		}
		for _, setting := range bi.Settings {
			switch setting.Key {
			case "vcs.revision":
				info["vcs_revision"] = setting.Value
			case "vcs.time":
				info["vcs_time"] = setting.Value
			case "vcs.modified":
				info["vcs_modified"] = setting.Value
			}
		}
	}
	if v := getenv("FI_BUILD_REVISION"); v != "" {
		info["configured_revision"] = v
	}
	return info
}

// runtimeInfo is the CPU and memory the collector process may use, so a
// benchmark report records the hardware the measured collector ran with.
// go_memory_limit_bytes is present only when a Go memory limit (GOMEMLIMIT) is
// set.
func runtimeInfo() map[string]any {
	info := map[string]any{"num_cpu": runtime.NumCPU(), "gomaxprocs": runtime.GOMAXPROCS(0), "os": runtime.GOOS, "arch": runtime.GOARCH}
	if limit := debug.SetMemoryLimit(-1); limit != math.MaxInt64 {
		info["go_memory_limit_bytes"] = limit
	}
	return info
}

// admissionReporter is the part of the server /healthz reads: the admission
// limits in force and the current backlog.
type admissionReporter interface {
	piiReporter
	IngestStats() server.IngestStats
	Limits() server.Limits
	Admission() server.Admission
}

// trajectoryReporter is the part of the server the /healthz trajectory
// section reads.
type trajectoryReporter interface {
	TrajectoryStats() (server.TrajectoryStats, bool)
}

// trajectoryHealth is the /healthz "trajectory" section: the store's
// cumulative counters, the Go runtime's mapped memory next to its limit, and
// the dead-letter file's size. wired is false while the store is not wired
// (dedup off), and the section is then left out, so the body is unchanged.
func trajectoryHealth(traj trajectoryReporter, w *chwriter.Writer) (section map[string]any, wired bool) {
	stats, ok := traj.TrajectoryStats()
	if !ok {
		return nil, false
	}
	section = map[string]any{
		"stats":                 stats,
		"process_start_unix":    processStart.Unix(),
		"go_memory_total_bytes": goMappedMemoryBytes(),
		"dead_letter_bytes":     w.DeadLetterBytes(),
	}
	if limit := debug.SetMemoryLimit(-1); limit != math.MaxInt64 {
		section["go_memory_limit_bytes"] = limit
	}
	return section, true
}

// goMappedMemoryBytes is the memory the Go runtime has mapped and not
// returned to the OS: what GOMEMLIMIT bounds, and close to the RSS of a
// collector, which has no cgo.
func goMappedMemoryBytes() int64 {
	samples := []metrics.Sample{
		{Name: "/memory/classes/total:bytes"},
		{Name: "/memory/classes/heap/released:bytes"},
	}
	metrics.Read(samples)
	if samples[0].Value.Kind() != metrics.KindUint64 || samples[1].Value.Kind() != metrics.KindUint64 {
		return -1
	}
	return int64(samples[0].Value.Uint64() - samples[1].Value.Uint64())
}

type usageReporter interface {
	UsageSnapshot() auth.UsageSnapshot
}

// authReporter is the part of the authenticator /metrics reads: the auth
// refusal counters. *auth.Authenticator answers it even when nil (auth
// disabled).
type authReporter interface {
	AuthSnapshot() auth.AuthSnapshot
}

func writeFullHealthz(rw http.ResponseWriter, w *chwriter.Writer, router routingReporter, admission admissionReporter, usage usageReporter) {
	s := w.Snapshot()
	code, status := healthStatus(w.HealthSnapshot())
	body := withIngest(healthBody(status, s, router), admission)
	body["build"] = buildInfo(os.Getenv)
	body["runtime"] = runtimeInfo()
	body["writer"] = w.Policy()
	if usage != nil {
		body["usage"] = usage.UsageSnapshot()
	}
	if admission != nil {
		body["limits"] = admission.Limits()
		body["admission"] = admission.Admission()
	}
	if traj, ok := admission.(trajectoryReporter); ok {
		if section, wired := trajectoryHealth(traj, w); wired {
			body["trajectory"] = section
		}
	}
	rw.WriteHeader(code)
	_ = json.NewEncoder(rw).Encode(body)
}

// newAdminMux enforces Bearer token authentication on /metrics and detailed
// /healthz output, returning minimal probe status for unauthenticated /healthz
// checks so container and Kubernetes probes keep working without credentials.
func newAdminMux(w *chwriter.Writer, router routingReporter, admission admissionReporter, usage usageReporter, token string) http.Handler {
	authStats, _ := router.(authReporter)
	mux := http.NewServeMux()
	mux.HandleFunc("/healthz", func(rw http.ResponseWriter, r *http.Request) {
		if isAdminAuthorized(r, token) {
			writeFullHealthz(rw, w, router, admission, usage)
			return
		}
		code, status := healthStatus(w.HealthSnapshot())
		rw.Header().Set("Content-Type", "application/json")
		rw.WriteHeader(code)
		_ = json.NewEncoder(rw).Encode(map[string]string{"status": status})
	})
	mux.Handle("/metrics", withAdminAuth(metricsHandler(w, authStats, usage, admission), token))
	return mux
}

// runAdmin serves /healthz for container health checks and /metrics for
// scrapes.
func runAdmin(addr string, w *chwriter.Writer, router routingReporter, admission admissionReporter, usage usageReporter, log *slog.Logger) {
	mux := newAdminMux(w, router, admission, usage, os.Getenv(adminTokenEnv))
	srv := &http.Server{Addr: addr, Handler: mux, ReadHeaderTimeout: 5 * time.Second}
	if err := srv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
		log.Warn("admin server stopped", "err", err)
	}
}
