package main

import (
	"crypto/tls"
	"errors"
	"net"
	"net/url"
	"strconv"
	"strings"

	"github.com/redis/go-redis/v9"
)

// redisEnv names the variables one Redis client is configured from.
type redisEnv struct {
	addr, password, tls, db string
	matchAppRedisURLDB      bool
}

// collectorRedisEnv configures the collector's Redis: auth caches, quota,
// metering, and the usage stream.
var collectorRedisEnv = redisEnv{
	addr:               "FI_AUTH_REDIS_ADDR",
	password:           "FI_AUTH_REDIS_PASSWORD",
	tls:                "FI_REDIS_TLS",
	db:                 "FI_AUTH_REDIS_DB",
	matchAppRedisURLDB: true,
}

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
