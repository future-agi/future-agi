package redisstate

import (
	"cmp"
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
	order *connOrder // of the connections in that pool
	// address and prefix are Config's.
	address, prefix string
	// asking is set while a question of this client runs (mayTry). A probe that is taken
	// while it runs asks none; that needs a Redis timeout close to the cooldown or longer.
	// questions is used on the client that owns the pool: every question on that pool
	// holds a read lock, and Close waits for them.
	asking    atomic.Bool
	questions sync.RWMutex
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
	cb := newCircuitBreaker(int(c.breaker.threshold), c.breaker.first)
	cb.longest = c.breaker.longest
	if c.breaker.open() {
		cb.openNow()
		cb.replica.Store(c.breaker.replica.Load())
	}
	return &Client{rdb: c.rdb, breaker: cb, timeout: c.timeout, owner: c.poolOwner(), order: c.order, address: c.address, prefix: c.prefix}
}

// Config holds Redis connection parameters.
type Config struct {
	Address  string
	Password string
	DB       int
	PoolSize int
	Timeout  time.Duration
	// Prefix begins the keys of the gateway, "agentcc:" when it is empty. The Redis user
	// may have the right to those only.
	Prefix string
}

const defaultPrefix = "agentcc:"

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
	order := &connOrder{}
	rdb.AddHook(callerHook{timeout: cfg.Timeout, order: order})

	ctx, cancel := context.WithTimeout(context.Background(), cfg.Timeout)
	defer cancel()
	if err := rdb.Ping(ctx).Err(); err != nil {
		rdb.Close()
		return nil, fmt.Errorf("redis ping: %w", err)
	}

	return &Client{
		rdb:     rdb,
		breaker: newRedisBreaker(),
		timeout: cfg.Timeout,
		order:   order,
		address: cfg.Address,
		prefix:  cfg.Prefix,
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
	order := &connOrder{}
	rdb.AddHook(callerHook{timeout: cfg.Timeout, order: order})

	cb := newRedisBreaker()
	ctx, cancel := context.WithTimeout(context.Background(), cfg.Timeout)
	defer cancel()
	if err := rdb.Ping(ctx).Err(); err != nil {
		cb.openNow()
		return &Client{rdb: rdb, breaker: cb, timeout: cfg.Timeout, order: order, address: cfg.Address, prefix: cfg.Prefix}, false, nil
	}

	return &Client{
		rdb:     rdb,
		breaker: cb,
		timeout: cfg.Timeout,
		order:   order,
		address: cfg.Address,
		prefix:  cfg.Prefix,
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

// SetCooldown makes every cooldown of the circuit breaker d long (used in tests).
func (c *Client) SetCooldown(d time.Duration) {
	if c != nil && c.breaker != nil && d > 0 {
		c.breaker.first, c.breaker.longest = d, d
		c.breaker.cooldown.Store(int64(d))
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
// ones.
//
// The probe of an open breaker asks the server first what it is (mayTry). When its
// caller ends it after that, the answer closes the breaker.
func (c *Client) Do(fn func(rdb redis.UniversalClient) error) error {
	probe, ok := c.breaker.take()
	if !ok {
		return ErrCircuitOpen
	}
	if probe != 0 {
		if !c.mayTry(probe) {
			return ErrCircuitOpen
		}
		if !c.breaker.tripped() {
			probe = 0 // this is a call like any other
		}
	}
	err := fn(c.rdb)
	if isReplicaRefusal(err) && c.breaker.failures.Load() >= c.breaker.threshold-1 {
		c.warnReplica() // the breaker opens now
	}
	var end commandEnd
	if !errors.As(err, &end) || !end.byCaller {
		c.breaker.probeEnded(probe, c.breaker.recordOf(err, probe != 0))
	} else if probe != 0 && c.breaker.openedAt.Load() == probe {
		c.breaker.probeEnded(probe, c.breaker.recordOf(nil, true)) // the server has said what it is
	}
	return err
}

// writeCheckKey is written, after the prefix, to see whether a Redis takes writes. It is
// gone after a minute.
const writeCheckKey = "breaker:write-check"

// questionWait is how long a call waits for the server to say what it is. After that the
// call is refused, and the answer decides about the breaker without it.
const questionWait = 250 * time.Millisecond

// mayTry asks the server what it is, for the probe of an open breaker, and reports whether
// the call that is the probe may go to it.
func (c *Client) mayTry(probe int64) bool {
	questions := &c.poolOwner().questions
	if !questions.TryRLock() {
		return false // the client is closing
	}
	if !c.asking.CompareAndSwap(false, true) {
		questions.RUnlock()
		c.breaker.probeEnded(probe, false)
		return false
	}
	var decided atomic.Bool // whether the call goes on, or the breaker closes without it
	answer := make(chan bool, 1)
	go func() {
		defer questions.RUnlock()
		defer c.asking.Store(false)
		ok := c.ask(probe)
		if ok && !decided.CompareAndSwap(false, true) {
			c.breaker.probeEnded(probe, c.breaker.recordOf(nil, true))
		}
		answer <- ok
	}()
	wait := time.NewTimer(questionWait)
	defer wait.Stop()
	select {
	case ok := <-answer:
		return ok
	case <-wait.C:
		if decided.CompareAndSwap(false, true) {
			return false
		}
		return <-answer
	}
}

// ask reports whether the server takes calls again, and ends the probe when it does not.
//
// After a handover the old primary can come back at the same address as a read-only
// replica. It answers reads, and while it does not hear from the new primary they can be
// out of date. So the answer counts, whatever opened the breaker:
//
//   - a primary: the call goes on. When a replica had opened the breaker, a write must be
//     accepted first, and closes it.
//   - a replica whose link to its primary is up: the call goes on. Its reads are right, and
//     its writes fail and open the breaker again.
//   - a replica whose link is down: the breaker stays open.
//   - a server that does not say: the call goes on, but not without that write when a
//     replica had opened the breaker.
//
// It counts for nothing once the breaker has closed or opened again since.
func (c *Client) ask(probe int64) bool {
	ctx, cancel := context.WithTimeout(context.Background(), cmp.Or(c.timeout, time.Second))
	defer cancel()
	kind, err := c.serverKind(ctx)
	// An idle connection can lead to the old primary while the address leads to the new
	// one. It is not used again (orderedConn), so the next question goes elsewhere.
	for asked := 1; asked < 4 && (kind == cutOffReplica || kind == followingReplica); asked++ {
		kind, err = c.serverKind(ctx)
	}
	if c.breaker.openedAt.Load() != probe {
		return false
	}
	switch {
	case err != nil:
		c.breaker.probeEnded(probe, c.breaker.recordOf(err, true))
		return false
	case kind == cutOffReplica:
		c.warnReplica()
		c.breaker.replica.Store(true)
		c.breaker.probeEnded(probe, true)
		return false
	case kind == followingReplica:
		c.warnReplica()
		c.breaker.replica.Store(false)
	case kind == primary:
		c.order.primaryFound() // before the first call goes on
	}
	if !c.breaker.replica.Load() {
		return true
	}
	err = c.rdb.Set(ctx, cmp.Or(c.prefix, defaultPrefix)+writeCheckKey, 1, time.Minute).Err()
	if err == nil || isRedisReply(err) && !isReplicaRefusal(err) {
		c.order.primaryFound()
		c.breaker.replica.Store(false)
	}
	c.breaker.probeEnded(probe, c.breaker.recordOf(err, true))
	return !c.breaker.tripped()
}

type serverKind int

const (
	unknownServer serverKind = iota
	primary
	followingReplica // its link to the primary is up
	cutOffReplica
)

// serverKind asks Redis for its role, and for its replication status when the user may
// not ask for the role. The error is that of a server which did not answer.
func (c *Client) serverKind(ctx context.Context) (serverKind, error) {
	ask := redis.NewSliceCmd(ctx, "role")
	err := c.rdb.Process(ctx, ask)
	role := ask.Val()
	if err == nil && len(role) > 3 && role[0] == "slave" {
		if role[3] == "connected" {
			return followingReplica, nil
		}
		return cutOffReplica, nil
	}
	if err == nil && len(role) > 0 && role[0] == "master" {
		return primary, nil
	}
	if isTransportError(err) {
		return unknownServer, err
	}
	info, err := c.rdb.Info(ctx, "replication").Result()
	switch {
	case isTransportError(err):
		return unknownServer, err
	case strings.Contains(info, "role:master"):
		return primary, nil
	case strings.Contains(info, "master_link_status:up"):
		return followingReplica, nil
	case strings.Contains(info, "role:slave"):
		return cutOffReplica, nil
	}
	return unknownServer, nil
}

var lastReplicaWarn atomic.Int64

// warnReplica says why the breaker is open, or will be again, at most once a minute.
func (c *Client) warnReplica() {
	if oncePerMinute(&lastReplicaWarn) {
		slog.Warn("redis at this address is a read-only replica: writes fail, and calls with an API key are refused while it stays one", "address", c.address)
	}
}

// DoAside is Do for a command whose failure is no reason to refuse calls, such as a
// count that is given back. Nothing of it is recorded in the circuit breaker, which
// the limits, the credits and the key checks share. While the breaker is open nothing
// is sent.
func (c *Client) DoAside(fn func(rdb redis.UniversalClient) error) error {
	if !c.Available() {
		return ErrCircuitOpen
	}
	return fn(c.rdb)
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
type callerHook struct {
	timeout time.Duration
	order   *connOrder
}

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

func (h callerHook) DialHook(next redis.DialHook) redis.DialHook { return h.order.dialHook(next) }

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

// oncePerMinute reports whether a minute has passed since it did so for last.
func oncePerMinute(last *atomic.Int64) bool {
	now, before := time.Now().UnixNano(), last.Load()
	return now-before >= int64(time.Minute) && last.CompareAndSwap(before, now)
}

var lastStoreFullWarn atomic.Int64

// warnStoreFull logs, at most once a minute, that the store refused a write
// at its memory cap (the breaker no longer reports this by opening).
func warnStoreFull() {
	if !oncePerMinute(&lastStoreFullWarn) {
		return
	}
	slog.Warn("redis refused a write at its maxmemory cap (OOM); budget and credit writes fail closed until memory is freed")
}

// isReplicaRefusal reports whether err is what a replica says to a write, or to any
// command while it has no primary.
func isReplicaRefusal(err error) bool {
	return redis.IsReadOnlyError(err) || redis.IsMasterDownError(err)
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
// client it was made from. Either way it waits for the questions of probes on the
// pool. Closing the pool first ends those that wait for an answer; one that
// waits for a connection, or that finds the pool still open, ends on its own
// timeout.
func (c *Client) Close() error {
	c.closed.Store(true)
	var err error
	if c.owner == nil {
		err = c.rdb.Close()
	}
	questions := &c.poolOwner().questions
	questions.Lock()
	defer questions.Unlock()
	return err
}

// ErrCircuitOpen is returned when the circuit breaker is open.
var ErrCircuitOpen = fmt.Errorf("redis circuit breaker open")

// ---------------------------------------------------------------------------
// Circuit breaker: closed -> open -> half-open -> closed
// ---------------------------------------------------------------------------

// While the breaker is open, calls with an API key are refused. So it asks Redis
// again after a short cooldown, and one twice as long follows only when Redis still
// does not answer: 1, 2, 4 and then 8 seconds.
const (
	firstCooldown   = time.Second
	longestCooldown = 8 * time.Second
)

type circuitBreaker struct {
	failures       atomic.Int64
	threshold      int64
	first, longest time.Duration
	cooldown       atomic.Int64 // the present one, a time.Duration
	openedAt       atomic.Int64 // unix nano: when it opened, or its last probe began or ended; 0 = closed
	probe          atomic.Int64 // openedAt of the last probe; equal to openedAt while it runs
	closedAt       atomic.Int64 // unix nano
	closedByProbe  atomic.Bool  // not by the late answer of a call that was sent before it opened
	replica        atomic.Bool  // a read-only replica refused one of the calls that failed
}

// newCircuitBreaker returns a breaker whose cooldowns are all equally long.
func newCircuitBreaker(threshold int, cooldown time.Duration) *circuitBreaker {
	cb := &circuitBreaker{threshold: int64(threshold), first: cooldown, longest: cooldown}
	cb.cooldown.Store(int64(cooldown))
	return cb
}

func newRedisBreaker() *circuitBreaker {
	cb := newCircuitBreaker(3, firstCooldown)
	cb.longest = longestCooldown
	return cb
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
	if !cb.resting(opened) {
		// Half-open: allow exactly ONE probe using CAS.
		// If another goroutine already advanced openedAt, this CAS fails
		// and the second goroutine is rejected — preventing double probes.
		probe = time.Now().UnixNano()
		if cb.openedAt.CompareAndSwap(opened, probe) {
			cb.probe.Store(probe)
			return probe, true
		}
		return 0, false // another goroutine already took the probe slot
	}
	return 0, false // open
}

// resting reports whether an open breaker lets nothing through: in its cooldown,
// and while a probe runs. One that does not end within the longest cooldown, as when
// its caller panicked, no longer keeps others from trying.
func (cb *circuitBreaker) resting(opened int64) bool {
	rest := time.Duration(cb.cooldown.Load())
	if opened != 0 && opened == cb.probe.Load() {
		rest = cb.longest
	}
	return time.Since(time.Unix(0, opened)) < rest
}

// probeEnded begins the cooldown after a probe that did not close the breaker, a
// longer one when it failed. It does nothing for a call that was no probe (0), and
// when the breaker has closed or opened again since.
func (cb *circuitBreaker) probeEnded(probe int64, failed bool) {
	if probe == 0 || !cb.openedAt.CompareAndSwap(probe, time.Now().UnixNano()) {
		return
	}
	if failed {
		cb.longerCooldown()
	}
}

func (cb *circuitBreaker) longerCooldown() {
	next := cb.longest
	if now := time.Duration(cb.cooldown.Load()); now < cb.longest/2 {
		next = 2 * now
	}
	cb.cooldown.Store(int64(next))
}

// nextCooldown sets the cooldown of a breaker that opens: the first one, or a longer
// one when a probe had closed it less than the longest cooldown before. An overloaded
// Redis answers a probe and not the calls that follow, and they need a second or two
// each to notice. If one answer were enough to begin anew, such a Redis would never get a
// longer rest. The late answer of a call that was sent before the breaker opened closes
// it too, and says nothing about the cooldown: that stays as it was.
func (cb *circuitBreaker) nextCooldown() {
	switch closed := cb.closedAt.Load(); {
	case closed == 0 || time.Since(time.Unix(0, closed)) >= cb.longest:
		cb.cooldown.Store(int64(cb.first))
	case cb.closedByProbe.Load():
		cb.longerCooldown()
	}
}

// tripped reports whether the breaker is open, in its cooldown or not.
func (cb *circuitBreaker) tripped() bool { return cb.failures.Load() >= cb.threshold }

// open reports whether the breaker is open and still inside its cooldown
// window. Unlike take, it is read-only and never consumes the half-open slot.
func (cb *circuitBreaker) open() bool {
	if cb == nil || cb.failures.Load() < cb.threshold {
		return false
	}
	// Without an opening time (0) no cooldown runs yet: the next take starts it.
	return cb.resting(cb.openedAt.Load())
}

// record counts err, the result of a call to Redis, and reports whether it is a
// failure.
//
// Only transport failures (timeouts, refused or reset connections, EOF, a
// closed or exhausted pool) count against the breaker. A Redis error reply
// (OOM at a noeviction cap, WRONGTYPE, NOSCRIPT, a nil reply) proves the server
// answered: it is returned to the caller, whose own fail-closed handling still
// applies to that write, but it never opens the breaker for every other read.
// READONLY and MASTERDOWN replies are the exception: they count as failures.
func (cb *circuitBreaker) record(err error) (failed bool) { return cb.recordOf(err, false) }

// recordOf is record for the result of the breaker's probe, when byProbe is set.
func (cb *circuitBreaker) recordOf(err error, byProbe bool) (failed bool) {
	switch {
	case err == nil:
		if cb.recordSuccess() {
			cb.closedByProbe.Store(byProbe)
		}
	case isReplicaRefusal(err):
		// The address is not a writable, in-sync primary: its reads may be
		// stale, so revocation freshness must fail closed like an outage.
		cb.replica.Store(true)
		cb.recordFailure()
		return true
	case isRedisReply(err):
		if redis.IsOOMError(err) {
			warnStoreFull()
		}
		if cb.recordSuccess() {
			cb.closedByProbe.Store(byProbe)
		}
	case isTransportError(err):
		cb.recordFailure()
		return true
	}
	return false
}

// recordSuccess reports whether it closed the breaker.
func (cb *circuitBreaker) recordSuccess() (closed bool) {
	failures := cb.failures.Load()
	if failures == 0 {
		return false
	}
	if closed = failures >= cb.threshold; closed {
		if cb.replica.Load() {
			return false // a replica answers reads: mayTry decides
		}
		cb.closedAt.Store(time.Now().UnixNano())
	}
	cb.replica.Store(false)
	cb.failures.Store(0)
	cb.openedAt.Store(0)
	slog.Info("redis circuit breaker closed")
	return closed
}

func (cb *circuitBreaker) openNow() {
	cb.nextCooldown()
	cb.failures.Store(cb.threshold)
	cb.openedAt.Store(time.Now().UnixNano())
}

func (cb *circuitBreaker) recordFailure() {
	n := cb.failures.Add(1)
	if n == cb.threshold {
		cb.nextCooldown()
		cb.openedAt.Store(time.Now().UnixNano())
		slog.Warn("redis circuit breaker opened", "consecutive_failures", n, "cooldown", time.Duration(cb.cooldown.Load()))
	}
}

// MaxMemoryPolicy reads the server's maxmemory-policy (CONFIG GET). Managed
// Redis often denies CONFIG, which is an error the caller treats as unknown.
func (c *Client) MaxMemoryPolicy(ctx context.Context) (string, error) {
	policy, err := c.rdb.ConfigGet(ctx, "maxmemory-policy").Result()
	return policy["maxmemory-policy"], err
}
