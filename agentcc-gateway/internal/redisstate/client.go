package redisstate

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Client wraps go-redis with a circuit breaker for failproof Redis access.
// When the circuit is open, all operations return errors immediately so
// callers can fall back to in-memory state without blocking.
type Client struct {
	rdb     redis.UniversalClient
	breaker *circuitBreaker
	closed  atomic.Bool
	timeout time.Duration
	// owner is set on a client made by WithOwnBreaker: the client whose
	// connection pool it uses, and which alone closes that pool.
	owner *Client
	// asking is set while this client's askRedis runs. A probe that ends while
	// it runs gets no PING; that needs a Redis timeout close to the cooldown or
	// longer. pings is used on the client that owns the pool: every askRedis on
	// that pool holds a read lock, and Close waits for them.
	asking atomic.Bool
	pings  sync.RWMutex
}

// poolOwner returns the client that closes c's connection pool.
func (c *Client) poolOwner() *Client {
	if c.owner != nil {
		return c.owner
	}
	return c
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
	return &Client{rdb: c.rdb, breaker: cb, timeout: c.timeout, owner: c.poolOwner()}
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
	rdb.AddHook(callerHook{timeout: cfg.Timeout})

	ctx, cancel := context.WithTimeout(context.Background(), cfg.Timeout)
	defer cancel()
	if err := rdb.Ping(ctx).Err(); err != nil {
		rdb.Close()
		return nil, fmt.Errorf("redis ping: %w", err)
	}

	return &Client{
		rdb:     rdb,
		breaker: newCircuitBreaker(3, 15*time.Second),
		timeout: cfg.Timeout,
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
	})
	rdb.AddHook(callerHook{timeout: cfg.Timeout})

	cb := newCircuitBreaker(3, 15*time.Second)
	ctx, cancel := context.WithTimeout(context.Background(), cfg.Timeout)
	defer cancel()
	if err := rdb.Ping(ctx).Err(); err != nil {
		cb.openNow()
		return &Client{rdb: rdb, breaker: cb, timeout: cfg.Timeout}, false, nil
	}

	return &Client{
		rdb:     rdb,
		breaker: cb,
		timeout: cfg.Timeout,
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
// A command that its own caller ended early says nothing about Redis
// (callerHook), so fn's error then counts as neither. When fn ran several
// commands, the error it returns decides, also when Redis answered the earlier
// ones. If that call was the probe of an open breaker, askRedis finishes it.
func (c *Client) Do(fn func(rdb redis.UniversalClient) error) error {
	probe, ok := c.breaker.take()
	if !ok {
		return ErrCircuitOpen
	}
	err := fn(c.rdb)
	var end commandEnd
	if !errors.As(err, &end) || !end.byCaller {
		c.breaker.record(err)
	} else if probe != 0 {
		c.askRedis(probe)
	}
	return err
}

// How long DoOnce waits before it calls fn again: this at first, then twice as
// long each time, up to the last wait.
const (
	onceFirstWait = 5 * time.Millisecond
	onceLastWait  = 40 * time.Millisecond
)

// DoOnce runs fn, one command that takes something out of a counter, so that Redis
// runs it at most once. The client's own way is to send a command again also when
// the connection ended before the answer, and Redis can have run it by then. So fn
// gets a client on the same connections that sends each command once, and is
// called again only when Redis did not run the command (neverRan). ctx is the
// context that fn uses.
//
// Nothing of it is recorded in the circuit breaker, which the limits, the credits
// and the key checks share: a count that stays is no reason to refuse calls. While
// the breaker is open nothing is sent.
func (c *Client) DoOnce(ctx context.Context, fn func(rdb redis.UniversalClient) error) error {
	if !c.Available() {
		return ErrCircuitOpen
	}
	rdb := c.rdb
	if client, ok := rdb.(*redis.Client); ok {
		once := client.WithTimeout(client.Options().ReadTimeout)
		once.Options().MaxRetries = 0 // of the copy
		rdb = once
	}
	for wait := onceFirstWait; ; wait *= 2 {
		err := fn(rdb)
		if err == nil || !neverRan(err) || wait > onceLastWait {
			return err
		}
		select {
		case <-ctx.Done():
			return err
		case <-time.After(wait):
		}
	}
}

// neverRan reports whether err means that Redis did not run the command: no
// connection was made, the command was not written, or Redis answered that it does
// not run it now. A connection that ended after the command was written can mean
// either.
func neverRan(err error) bool {
	if errors.Is(err, redis.ErrPoolTimeout) || errors.Is(err, redis.ErrPoolExhausted) {
		return true
	}
	var op *net.OpError
	if errors.As(err, &op) {
		return op.Op == "dial" || op.Op == "write"
	}
	if !isRedisReply(err) {
		return false
	}
	_, moved := redis.IsMovedError(err)
	_, ask := redis.IsAskError(err)
	return moved || ask || redis.IsReadOnlyError(err) || redis.IsLoadingError(err) ||
		redis.IsClusterDownError(err) || redis.IsTryAgainError(err) || redis.IsMasterDownError(err) ||
		redis.IsNoReplicasError(err) || redis.IsMaxClientsError(err) ||
		// Before version 7 the reply to a script has more words in front.
		strings.Contains(err.Error(), "READONLY You can't write")
}

// askRedis finishes a probe whose caller ended it: the breaker sends one PING
// on the client's own timeout, and its result counts like that of any command.
// It does not count once the breaker has closed or opened again since. A
// read-only replica answers PING too, so this can close a breaker that refused
// writes had opened; the next ones open it again.
func (c *Client) askRedis(probe int64) {
	pings := &c.poolOwner().pings
	if !pings.TryRLock() {
		return // the client is closing
	}
	if !c.asking.CompareAndSwap(false, true) {
		pings.RUnlock()
		return
	}
	go func() {
		defer pings.RUnlock()
		defer c.asking.Store(false)
		ctx, cancel := context.WithTimeout(context.Background(), c.timeout)
		defer cancel()
		err := c.rdb.Ping(ctx).Err()
		if c.breaker.openedAt.Load() == probe {
			c.breaker.record(err)
		}
	}()
}

// commandEnd marks the error of a command that its context ended. byCaller is
// the verdict of the outermost callerHook, the first one errors.As finds: a new
// connection's handshake runs through the hook too, inside the command.
type commandEnd struct {
	error
	byCaller bool
}

func (e commandEnd) Unwrap() error { return e.error }

// callerHook tells a command that its caller ended, because its client went
// away or its own time limit passed, from one that Redis did not answer in
// time. Redis had its time when the whole command, with the wait for a
// connection and go-redis's retries, ran for the client's timeout.
type callerHook struct{ timeout time.Duration }

func (h callerHook) mark(ctx context.Context, start time.Time, err error) error {
	byCaller := (errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) ||
		errors.Is(err, os.ErrDeadlineExceeded)) &&
		time.Since(start) < h.timeout && models.EndedByCallerWithin(ctx, 0)
	var inner commandEnd
	if !byCaller && !errors.As(err, &inner) {
		return err
	}
	return commandEnd{err, byCaller}
}

func (h callerHook) DialHook(next redis.DialHook) redis.DialHook { return next }

func (h callerHook) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		start := time.Now()
		return h.mark(ctx, start, next(ctx, cmd))
	}
}

func (h callerHook) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return func(ctx context.Context, cmds []redis.Cmder) error {
		start := time.Now()
		err := next(ctx, cmds)
		for _, cmd := range cmds {
			cmd.SetErr(h.mark(ctx, start, cmd.Err()))
		}
		return h.mark(ctx, start, err)
	}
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
// client it was made from. Either way it waits for the PINGs of askRedis on the
// pool. Closing the pool first ends those that wait for an answer; one that
// waits for a connection, or that finds the pool still open, ends on its own
// timeout.
func (c *Client) Close() error {
	c.closed.Store(true)
	var err error
	if c.owner == nil {
		err = c.rdb.Close()
	}
	pings := &c.poolOwner().pings
	pings.Lock()
	defer pings.Unlock()
	return err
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

// take reports whether a call may go to Redis. probe is the opening time that
// this call set when it took the one probe of an open breaker, 0 for others.
func (cb *circuitBreaker) take() (probe int64, ok bool) {
	if cb.failures.Load() < cb.threshold {
		return 0, true // closed
	}
	opened := cb.openedAt.Load()
	if opened == 0 {
		// Race: failures crossed threshold but openedAt not yet written.
		// Set it now so the half-open timer starts; return false this time.
		cb.openedAt.CompareAndSwap(0, time.Now().UnixNano())
		return 0, false
	}
	if time.Since(time.Unix(0, opened)) >= cb.cooldown {
		// Half-open: allow exactly ONE probe using CAS.
		// If another goroutine already advanced openedAt, this CAS fails
		// and the second goroutine is rejected — preventing double probes.
		probe = time.Now().UnixNano()
		if cb.openedAt.CompareAndSwap(opened, probe) {
			return probe, true
		}
		return 0, false // another goroutine already took the probe slot
	}
	return 0, false // open
}

// open reports whether the breaker is open and still inside its cooldown
// window. Unlike take, it is read-only and never consumes the half-open slot.
func (cb *circuitBreaker) open() bool {
	if cb == nil || cb.failures.Load() < cb.threshold {
		return false
	}
	// Without an opening time (0) no cooldown runs yet: the next take starts it.
	opened := cb.openedAt.Load()
	return time.Since(time.Unix(0, opened)) < cb.cooldown
}

// record counts err, the result of a call to Redis.
//
// Only transport failures (timeouts, refused or reset connections, EOF, a
// closed or exhausted pool) count against the breaker. A Redis error reply
// (OOM at a noeviction cap, WRONGTYPE, NOSCRIPT, a nil reply) proves the server
// answered: it is returned to the caller, whose own fail-closed handling still
// applies to that write, but it never opens the breaker for every other read.
// READONLY and MASTERDOWN replies are the exception: they count as failures.
func (cb *circuitBreaker) record(err error) {
	switch {
	case err == nil:
		cb.recordSuccess()
	case redis.IsReadOnlyError(err) || redis.IsMasterDownError(err):
		// The address is not a writable, in-sync primary: its reads may be
		// stale, so revocation freshness must fail closed like an outage.
		cb.recordFailure()
	case isRedisReply(err):
		if redis.IsOOMError(err) {
			warnStoreFull()
		}
		cb.recordSuccess()
	case isTransportError(err):
		cb.recordFailure()
	}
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
