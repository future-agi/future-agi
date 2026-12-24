package redisstate

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"os"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/redis/go-redis/v9"
)

// Client wraps go-redis with a circuit breaker for failproof Redis access.
// When the circuit is open, all operations return errors immediately so
// callers can fall back to in-memory state without blocking.
type Client struct {
	rdb     redis.UniversalClient
	breaker *circuitBreaker
	closed  atomic.Bool
	// shared is set on a client made by WithOwnBreaker: it uses another
	// client's connection pool, which only that client closes.
	shared bool
}

// WithOwnBreaker returns a client on the same connection pool as c with a
// circuit breaker of its own, so failures in one group of callers do not open
// the breaker another group depends on. It starts open when c's breaker is
// open, so callers still fail closed during an outage seen at boot. Close on
// the returned client does not close the pool; close c for that.
func (c *Client) WithOwnBreaker() *Client {
	if c == nil {
		return nil
	}
	cb := newCircuitBreaker(int(c.breaker.threshold), c.breaker.cooldown)
	if c.breaker.open() {
		cb.openNow()
	}
	return &Client{rdb: c.rdb, breaker: cb, shared: true}
}

// Config holds Redis connection parameters.
type Config struct {
	Address  string
	Password string
	DB       int
	PoolSize int
	Timeout  time.Duration
}

// NewClient creates a Redis client with circuit breaker.
// Returns an error only if the initial ping fails.
func NewClient(cfg Config) (*Client, error) {
	if cfg.Address == "" {
		return nil, fmt.Errorf("redis address is empty")
	}
	if cfg.PoolSize <= 0 {
		cfg.PoolSize = 10
	}
	if cfg.Timeout <= 0 {
		cfg.Timeout = 2 * time.Second
	}

	rdb := redis.NewClient(&redis.Options{
		Addr:         cfg.Address,
		Password:     cfg.Password,
		DB:           cfg.DB,
		PoolSize:     cfg.PoolSize,
		DialTimeout:  cfg.Timeout,
		ReadTimeout:  cfg.Timeout,
		WriteTimeout: cfg.Timeout,
		// Auth revocation reads have a stricter per-call freshness deadline.
		ContextTimeoutEnabled: true,
	})

	ctx, cancel := context.WithTimeout(context.Background(), cfg.Timeout)
	defer cancel()
	if err := rdb.Ping(ctx).Err(); err != nil {
		rdb.Close()
		return nil, fmt.Errorf("redis ping: %w", err)
	}

	return &Client{
		rdb:     rdb,
		breaker: newCircuitBreaker(3, 15*time.Second),
	}, nil
}

// NewResilientClient creates a Redis client with circuit breaker that does NOT
// drop the client when Redis is unreachable at boot. If the initial ping fails,
// the circuit breaker starts open so callers fail closed until Redis recovers
// and reconnect automatically without a gateway restart.
// Returns (client, connectedAtBoot, err). Only configuration errors (such as an
// empty address) return a non-nil error.
func NewResilientClient(cfg Config) (*Client, bool, error) {
	if cfg.Address == "" {
		return nil, false, fmt.Errorf("redis address is empty")
	}
	if cfg.PoolSize <= 0 {
		cfg.PoolSize = 10
	}
	if cfg.Timeout <= 0 {
		cfg.Timeout = 2 * time.Second
	}

	rdb := redis.NewClient(&redis.Options{
		Addr:         cfg.Address,
		Password:     cfg.Password,
		DB:           cfg.DB,
		PoolSize:     cfg.PoolSize,
		DialTimeout:  cfg.Timeout,
		ReadTimeout:  cfg.Timeout,
		WriteTimeout: cfg.Timeout,
		// As in NewClient: a store's own time limit ends its call.
		ContextTimeoutEnabled: true,
	})

	cb := newCircuitBreaker(3, 15*time.Second)
	ctx, cancel := context.WithTimeout(context.Background(), cfg.Timeout)
	defer cancel()
	if err := rdb.Ping(ctx).Err(); err != nil {
		cb.openNow()
		return &Client{rdb: rdb, breaker: cb}, false, nil
	}

	return &Client{
		rdb:     rdb,
		breaker: cb,
	}, true, nil
}

// Ping checks Redis connectivity through the circuit breaker so readiness probes
// report unhealthy during an outage and trigger half-open recovery once the
// cooldown elapses.
func (c *Client) Ping(ctx context.Context) error {
	return c.Do(func(rdb redis.UniversalClient) error {
		return rdb.Ping(ctx).Err()
	})
}

// SetCooldown overrides the circuit breaker cooldown duration (used in tests).
func (c *Client) SetCooldown(d time.Duration) {
	if c != nil && c.breaker != nil && d > 0 {
		c.breaker.cooldown = d
	}
}

// Redis returns the underlying go-redis client for direct use.
func (c *Client) Redis() redis.UniversalClient { return c.rdb }

// Available reports whether the next Do may reach Redis: the breaker is closed,
// or its cooldown is over. Only Do takes the one probe that is let through
// then, so a caller that asks first does not use up its own probe.
func (c *Client) Available() bool { return !c.breaker.open() }

// Do executes fn, recording success/failure in the circuit breaker.
// Returns ErrCircuitOpen if the breaker is open.
//
// Only transport failures (timeouts, refused or reset connections, EOF, a
// closed or exhausted pool) count against the breaker. A Redis error reply
// (OOM at a noeviction cap, WRONGTYPE, NOSCRIPT, a nil reply) proves the server
// answered: it is returned to the caller, whose own fail-closed handling still
// applies to that write, but it never opens the breaker for every other read.
// READONLY and MASTERDOWN replies are the exception: they count as failures.
func (c *Client) Do(fn func(rdb redis.UniversalClient) error) error {
	if !c.breaker.allow() {
		return ErrCircuitOpen
	}
	err := fn(c.rdb)
	switch {
	case err == nil:
		c.breaker.recordSuccess()
	case redis.IsReadOnlyError(err) || redis.IsMasterDownError(err):
		// The address is not a writable, in-sync primary: its reads may be
		// stale, so revocation freshness must fail closed like an outage.
		c.breaker.recordFailure()
	case isRedisReply(err):
		if redis.IsOOMError(err) {
			warnStoreFull()
		}
		c.breaker.recordSuccess()
	case isTransportError(err):
		c.breaker.recordFailure()
	}
	return err
}

var lastStoreFullWarn atomic.Int64

// warnStoreFull logs, at most once a minute, that the store refused a write
// at its memory cap (the breaker no longer reports this by opening).
func warnStoreFull() {
	now := time.Now().UnixNano()
	last := lastStoreFullWarn.Load()
	if now-last < int64(time.Minute) || !lastStoreFullWarn.CompareAndSwap(last, now) {
		return
	}
	slog.Warn("redis refused a write at its maxmemory cap (OOM); budget and credit writes fail closed until memory is freed")
}

// isRedisReply reports whether err is an error reply sent by the server.
func isRedisReply(err error) bool {
	var reply redis.Error
	return errors.As(err, &reply)
}

// isTransportError reports whether err means the server could not be reached
// or did not answer in time. Errors raised by the caller's own code (parsing,
// validation) and a caller's cancellation are neither success nor failure.
func isTransportError(err error) bool {
	if errors.Is(err, context.Canceled) {
		return false
	}
	var netErr net.Error
	return errors.As(err, &netErr) ||
		errors.Is(err, context.DeadlineExceeded) ||
		errors.Is(err, os.ErrDeadlineExceeded) ||
		errors.Is(err, io.EOF) ||
		errors.Is(err, io.ErrUnexpectedEOF) ||
		errors.Is(err, syscall.ECONNREFUSED) ||
		errors.Is(err, syscall.ECONNRESET) ||
		errors.Is(err, syscall.EPIPE) ||
		errors.Is(err, redis.ErrClosed) ||
		errors.Is(err, redis.ErrPoolTimeout) ||
		errors.Is(err, redis.ErrPoolExhausted)
}

// Close closes the underlying Redis connection. On a client made by
// WithOwnBreaker it only marks the client closed: the pool belongs to the
// client it was made from.
func (c *Client) Close() error {
	c.closed.Store(true)
	if c.shared {
		return nil
	}
	return c.rdb.Close()
}

// ErrCircuitOpen is returned when the circuit breaker is open.
var ErrCircuitOpen = fmt.Errorf("redis circuit breaker open")

// ---------------------------------------------------------------------------
// Circuit breaker: closed -> open -> half-open -> closed
// ---------------------------------------------------------------------------

type circuitBreaker struct {
	failures  atomic.Int64
	threshold int64
	cooldown  time.Duration
	openedAt  atomic.Int64 // unix nano; 0 = closed
}

func newCircuitBreaker(threshold int, cooldown time.Duration) *circuitBreaker {
	return &circuitBreaker{
		threshold: int64(threshold),
		cooldown:  cooldown,
	}
}

func (cb *circuitBreaker) allow() bool {
	if cb.failures.Load() < cb.threshold {
		return true // closed
	}
	opened := cb.openedAt.Load()
	if opened == 0 {
		// Race: failures crossed threshold but openedAt not yet written.
		// Set it now so the half-open timer starts; return false this time.
		cb.openedAt.CompareAndSwap(0, time.Now().UnixNano())
		return false
	}
	if time.Since(time.Unix(0, opened)) >= cb.cooldown {
		// Half-open: allow exactly ONE probe using CAS.
		// If another goroutine already advanced openedAt, this CAS fails
		// and the second goroutine is rejected — preventing double probes.
		if cb.openedAt.CompareAndSwap(opened, time.Now().UnixNano()) {
			return true
		}
		return false // another goroutine already took the probe slot
	}
	return false // open
}

// open reports whether the breaker is open and still inside its cooldown
// window. Unlike allow, it is read-only and never consumes the half-open slot.
func (cb *circuitBreaker) open() bool {
	if cb == nil || cb.failures.Load() < cb.threshold {
		return false
	}
	// Without an opening time (0) no cooldown runs yet: the next allow starts it.
	opened := cb.openedAt.Load()
	return time.Since(time.Unix(0, opened)) < cb.cooldown
}

func (cb *circuitBreaker) recordSuccess() {
	if cb.failures.Load() > 0 {
		cb.failures.Store(0)
		cb.openedAt.Store(0)
		slog.Info("redis circuit breaker closed")
	}
}

func (cb *circuitBreaker) openNow() {
	cb.failures.Store(cb.threshold)
	cb.openedAt.Store(time.Now().UnixNano())
}

func (cb *circuitBreaker) recordFailure() {
	n := cb.failures.Add(1)
	if n == cb.threshold {
		cb.openedAt.Store(time.Now().UnixNano())
		slog.Warn("redis circuit breaker opened", "consecutive_failures", n, "cooldown", cb.cooldown)
	}
}

// MaxMemoryPolicy reads the server's maxmemory-policy (CONFIG GET). Managed
// Redis often denies CONFIG, which is an error the caller treats as unknown.
func (c *Client) MaxMemoryPolicy(ctx context.Context) (string, error) {
	policy, err := c.rdb.ConfigGet(ctx, "maxmemory-policy").Result()
	return policy["maxmemory-policy"], err
}
