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

// newRedisClient builds the collector's Redis client from FI_AUTH_REDIS_ADDR,
// FI_AUTH_REDIS_PASSWORD, and optional FI_AUTH_REDIS_DB. The address is either
// host:port or a redis:// / rediss:// URL; rediss:// connects with TLS, as does
// host:port with FI_REDIS_TLS=true (system CA pool, server name from the host).
// A password or explicit database in the URL wins over FI_AUTH_REDIS_PASSWORD /
// FI_AUTH_REDIS_DB; a non-zero URL database that disagrees with FI_AUTH_REDIS_DB
// or a collector DB that disagrees with REDIS_URL fails fast. Errors never
// include the address, which may carry a
// password.
func newRedisClient(addr, password string, getenv func(string) string) (*redis.Client, error) {
	addr = strings.TrimSpace(addr)
	var opts *redis.Options
	urlSpecifiesDB := false
	urlHadNonZeroDB := false
	if strings.HasPrefix(addr, "redis://") || strings.HasPrefix(addr, "rediss://") {
		parsed, err := redis.ParseURL(addr)
		if err != nil {
			return nil, errors.New("FI_AUTH_REDIS_ADDR is not a valid redis:// or rediss:// URL (value not shown)")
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
	if dbRaw := strings.TrimSpace(getenv("FI_AUTH_REDIS_DB")); dbRaw != "" {
		dbNum, err := strconv.Atoi(dbRaw)
		if err != nil || dbNum < 0 {
			return nil, errors.New("FI_AUTH_REDIS_DB must be a non-negative integer")
		}
		if urlHadNonZeroDB && opts.DB != dbNum {
			return nil, errors.New("FI_AUTH_REDIS_DB conflicts with Redis DB in FI_AUTH_REDIS_ADDR")
		}
		if !urlSpecifiesDB {
			opts.DB = dbNum
		}
	}
	// Startup guard: if REDIS_URL is also present in the process environment, fail
	// fast when its DB disagrees with the collector's selected Redis DB so usage
	// events are never written to a different DB than the consumer reads.
	if redisURL := strings.TrimSpace(getenv("REDIS_URL")); redisURL != "" {
		if parsedApp, err := redis.ParseURL(redisURL); err == nil && parsedApp.DB != opts.DB {
			return nil, errors.New("collector Redis DB conflicts with REDIS_URL DB")
		}
	}
	tlsFlag := strings.ToLower(strings.TrimSpace(getenv("FI_REDIS_TLS")))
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
		return nil, errors.New("FI_REDIS_TLS must be true or false")
	}
	if opts.TLSConfig != nil && opts.TLSConfig.MinVersion < tls.VersionTLS12 {
		opts.TLSConfig.MinVersion = tls.VersionTLS12
	}
	// Quota and billing deadlines must cancel socket I/O, not only Redis command context.
	opts.ContextTimeoutEnabled = true
	return redis.NewClient(opts), nil
}

// trajectoryOptions wires trajectory dedup only when it can run for some
// project. With dedup off nothing is built: no seen store, no gate, no
// metadata queries and no reads of the gate key, so the collector behaves
// exactly as without the feature. The billing flag alone wires nothing.
func trajectoryOptions(ctx context.Context, log *slog.Logger, cfg trajectory.Config, writer *chwriter.Writer, rdb *redis.Client, authenticator *auth.Authenticator) []server.Option {
	if !cfg.Active() {
		return nil
	}
	seen := trajectory.NewSeenStoreFor(cfg, rdb)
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
