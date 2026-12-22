package main

import (
	"context"
	"crypto/tls"
	"errors"
	"log/slog"
	"net"
	"net/url"
	"strconv"
	"strings"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"github.com/future-agi/future-agi/fi-collector/pkg/chwriter"
	"github.com/future-agi/future-agi/fi-collector/pkg/server"
	"github.com/future-agi/future-agi/fi-collector/pkg/trajectory"
	"github.com/redis/go-redis/v9"
)

// redisEnv names the variables one Redis client is configured from.
type redisEnv struct {
	addr, password, tls, db string
	matchAppRedisURLDB      bool
}

var (
	// collectorRedisEnv configures the collector's Redis: auth caches, quota,
	// metering, the usage stream with its billed claims, and the dedup gate.
	collectorRedisEnv = redisEnv{
		addr:               "FI_AUTH_REDIS_ADDR",
		password:           "FI_AUTH_REDIS_PASSWORD",
		tls:                "FI_REDIS_TLS",
		db:                 "FI_AUTH_REDIS_DB",
		matchAppRedisURLDB: true,
	}

	// seenRedisEnv optionally gives the trajectory seen store a Redis of its
	// own, so its growth never competes with metering and the usage stream.
	seenRedisEnv = redisEnv{
		addr:     "FI_TRAJECTORY_SEEN_REDIS_ADDR",
		password: "FI_TRAJECTORY_SEEN_REDIS_PASSWORD",
		tls:      "FI_TRAJECTORY_SEEN_REDIS_TLS",
	}
)

// newRedisClient builds the collector's Redis client from FI_AUTH_REDIS_ADDR,
// FI_AUTH_REDIS_PASSWORD, and optional FI_AUTH_REDIS_DB. The address is either
// host:port or a redis:// / rediss:// URL; rediss:// connects with TLS, as does
// host:port with FI_REDIS_TLS=true (system CA pool, server name from the host).
// A password or explicit database in the URL wins over FI_AUTH_REDIS_PASSWORD /
// FI_AUTH_REDIS_DB; a non-zero URL database that disagrees with FI_AUTH_REDIS_DB
// or a collector DB that disagrees with REDIS_URL fails fast. Errors never
// include the address, which may carry a password.
func newRedisClient(addr, password string, getenv func(string) string) (*redis.Client, error) {
	return newRedisClientFrom(collectorRedisEnv, addr, password, getenv)
}

// newRedisClientFrom is newRedisClient for the variables in env: its TLS flag
// is env.tls, and its errors name env.addr and env.tls.
func newRedisClientFrom(env redisEnv, addr, password string, getenv func(string) string) (*redis.Client, error) {
	addr = strings.TrimSpace(addr)
	var opts *redis.Options
	urlSpecifiesDB := false
	urlHadNonZeroDB := false
	if strings.HasPrefix(addr, "redis://") || strings.HasPrefix(addr, "rediss://") {
		parsed, err := redis.ParseURL(addr)
		if err != nil {
			return nil, errors.New(env.addr + " is not a valid redis:// or rediss:// URL (value not shown)")
		}
		opts = parsed
		if opts.Password == "" {
			opts.Password = password
		}
		if u, uerr := url.Parse(addr); uerr == nil {
			if strings.Trim(u.Path, "/") != "" || u.Query().Get("db") != "" {
				urlSpecifiesDB = true
			}
		}
		if opts.DB != 0 {
			urlHadNonZeroDB = true
		}
	} else {
		opts = &redis.Options{Addr: addr, Password: password}
	}
	if env.db != "" {
		if dbRaw := strings.TrimSpace(getenv(env.db)); dbRaw != "" {
			dbNum, err := strconv.Atoi(dbRaw)
			if err != nil || dbNum < 0 {
				return nil, errors.New(env.db + " must be a non-negative integer")
			}
			if urlHadNonZeroDB && opts.DB != dbNum {
				return nil, errors.New(env.db + " conflicts with Redis DB in " + env.addr)
			}
			if !urlSpecifiesDB {
				opts.DB = dbNum
			}
		}
	}
	// Startup guard: if REDIS_URL is also present in the process environment, fail
	// fast when its DB disagrees with the collector's selected Redis DB so usage
	// events are never written to a different DB than the consumer reads.
	if env.matchAppRedisURLDB {
		if redisURL := strings.TrimSpace(getenv("REDIS_URL")); redisURL != "" {
			if parsedApp, err := redis.ParseURL(redisURL); err == nil && parsedApp.DB != opts.DB {
				return nil, errors.New("collector Redis DB conflicts with REDIS_URL DB")
			}
		}
	}
	tlsFlag := strings.ToLower(strings.TrimSpace(getenv(env.tls)))
	switch tlsFlag {
	case "", "false", "0", "no", "off":
	case "true", "1", "yes", "on":
		if opts.TLSConfig == nil {
			host, _, err := net.SplitHostPort(opts.Addr)
			if err != nil {
				host = opts.Addr
			}
			opts.TLSConfig = &tls.Config{MinVersion: tls.VersionTLS12, ServerName: host}
		}
	default:
		return nil, errors.New(env.tls + " must be true or false")
	}
	if opts.TLSConfig != nil && opts.TLSConfig.MinVersion < tls.VersionTLS12 {
		opts.TLSConfig.MinVersion = tls.VersionTLS12
	}
	// Quota and billing deadlines must cancel socket I/O, not only Redis command context.
	opts.ContextTimeoutEnabled = true
	return redis.NewClient(opts), nil
}

// seenRedisFrom builds the trajectory seen store's own Redis client from
// FI_TRAJECTORY_SEEN_REDIS_ADDR, with FI_TRAJECTORY_SEEN_REDIS_PASSWORD and
// FI_TRAJECTORY_SEEN_REDIS_TLS (never the collector Redis's password or TLS
// flag). It returns nil, and the store uses the collector's Redis, when the
// address is unset or dedup is not active, so dormant dedup builds and checks
// nothing. With dedup active, an address set while the shared store is off
// (FI_TRAJECTORY_SEEN_REDIS=off) contradicts itself and refuses startup.
func seenRedisFrom(cfg trajectory.Config, getenv func(string) string) (*redis.Client, error) {
	addr := strings.TrimSpace(getenv(seenRedisEnv.addr))
	if addr == "" || !cfg.Active() {
		return nil, nil
	}
	if !cfg.SeenRedisEnabled() {
		return nil, errors.New(seenRedisEnv.addr + " is set but FI_TRAJECTORY_SEEN_REDIS is off: unset one of them")
	}
	return newRedisClientFrom(seenRedisEnv, addr, getenv(seenRedisEnv.password), getenv)
}

// newSeenStore builds the seen store on its own Redis (seenRdb) when it has
// one, else on the collector's (rdb), and has it name that Redis, by its id
// and with no address, on rdb next to the gate key, so the backend's reset
// and gate commands refuse a seen store the collectors do not use.
func newSeenStore(cfg trajectory.Config, rdb, seenRdb *redis.Client) *trajectory.SeenStore {
	store := rdb
	if seenRdb != nil {
		store = seenRdb
	}
	seen := trajectory.NewSeenStoreFor(cfg, store)
	if rdb != nil {
		seen.PublishLocationTo(rdb)
	}
	return seen
}

// buildSeenStore is the constructor trajectoryOptions uses, a variable so a
// test can see the store it builds.
var buildSeenStore = newSeenStore

// trajectoryOptions wires trajectory dedup only when it can run for some
// project. With dedup off nothing is built: no seen store, no gate, no
// metadata queries and no reads of the gate key, so the collector behaves
// exactly as without the feature. The billing flag alone wires nothing.
//
// seenRdb, when not nil, is the seen store's own Redis (seenRedisFrom): the
// store's keys (entries, epoch, reservation ledger, reuse contract, store id)
// and its memory checks go there. The gate key and the store location stay
// on rdb, with metering, the usage stream and its billed claims.
func trajectoryOptions(ctx context.Context, log *slog.Logger, cfg trajectory.Config, writer *chwriter.Writer, rdb, seenRdb *redis.Client, authenticator *auth.Authenticator) []server.Option {
	if !cfg.Active() {
		return nil
	}
	if seenRdb != nil {
		log.Info("trajectory seen store uses its own Redis (FI_TRAJECTORY_SEEN_REDIS_ADDR); the dedup gate key stays on FI_AUTH_REDIS_ADDR",
			"event", "trajectory_seen_redis_separate")
	}
	seen := buildSeenStore(cfg, rdb, seenRdb)
	if err := seen.CheckRedisBudgetAtStartup(ctx, log); err != nil {
		log.Warn("trajectory Redis memory budget prevents dedup from starting",
			"event", "trajectory_dedup_gate_closed", "reason", err.Error())
		return nil
	}
	if authenticator != nil {
		authenticator.OnProjectInvalidate(func(projectID string) {
			seen.InvalidateProject(projectID)
		})
	}
	gate := trajectory.NewGate(gateConfigFor(log, cfg, writer, rdb))
	go gate.Run(ctx)
	return []server.Option{server.WithTrajectory(cfg, seen), server.WithTrajectoryGate(gate)}
}

// gateConfigFor builds the dedup gate's configuration. The writer is the
// prober: it reports column defaults (trajectory.DefinitionProber) and reads
// every replica of FI_TRAJECTORY_GATE_CLUSTER (trajectory.ClusterProber).
func gateConfigFor(log *slog.Logger, cfg trajectory.Config, writer *chwriter.Writer, rdb *redis.Client) trajectory.GateConfig {
	gateCfg := trajectory.GateConfig{
		Cluster:            cfg.GateCluster,
		ItemsInsertTimeout: cfg.ItemsInsertTimeout,
		Log:                log,
	}
	if writer != nil {
		gateCfg.Prober = writer
		gateCfg.SpansTable = writer.Policy().Table
	}
	if rdb != nil {
		gateCfg.Redis = rdb
	} else {
		log.Warn("trajectory dedup configured without Redis (FI_AUTH_REDIS_ADDR): the dedup gate key cannot be read, so dedup stays off",
			"event", "trajectory_dedup_gate_closed", "reason", "redis_not_configured")
	}
	return gateCfg
}
