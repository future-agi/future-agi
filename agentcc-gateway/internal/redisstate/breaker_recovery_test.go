package redisstate

import (
	"context"
	"errors"
	"fmt"
	"net"
	"os"
	"strconv"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/billing"
)

// redisSwitch is a TCP proxy in front of the test Redis that can be taken down
// (every connection is closed) or made silent (commands get no answer).
type redisSwitch struct {
	ln     net.Listener
	silent atomic.Bool

	mu    sync.Mutex
	down  bool
	conns map[net.Conn]struct{}
}

func newRedisSwitch(t *testing.T) *redisSwitch {
	t.Helper()
	if os.Getenv("TEST_REDIS_ADDR") == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	s := &redisSwitch{ln: ln, conns: map[net.Conn]struct{}{}}
	t.Cleanup(func() { ln.Close(); s.setDown(true) })
	go func() {
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			go s.serve(conn)
		}
	}()
	return s
}

func (s *redisSwitch) setDown(down bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.down = down
	if down {
		for c := range s.conns {
			c.Close()
		}
	}
}

func (s *redisSwitch) serve(client net.Conn) {
	defer client.Close()
	s.mu.Lock()
	if s.down {
		s.mu.Unlock()
		return
	}
	s.conns[client] = struct{}{}
	s.mu.Unlock()
	defer func() {
		s.mu.Lock()
		delete(s.conns, client)
		s.mu.Unlock()
	}()
	server, err := net.Dial("tcp", redisAddr())
	if err != nil {
		return
	}
	defer server.Close()
	go func() {
		defer client.Close()
		s.pipe(client, server)
	}()
	s.pipe(server, client)
}

func (s *redisSwitch) pipe(dst, src net.Conn) {
	buf := make([]byte, 1<<16)
	for {
		n, err := src.Read(buf)
		if err != nil {
			return
		}
		if s.silent.Load() {
			continue
		}
		if _, err := dst.Write(buf[:n]); err != nil {
			return
		}
	}
}

func (s *redisSwitch) config() Config {
	db, _ := strconv.Atoi(os.Getenv("TEST_REDIS_DB"))
	return Config{Address: s.ln.Addr().String(), DB: db, Timeout: 2 * time.Second}
}

// endCooldown moves an open breaker to the end of its cooldown.
func endCooldown(c *Client) {
	c.breaker.openedAt.Store(time.Now().Add(-c.breaker.cooldown).UnixNano())
}

// fallbackLimiter counts the calls the local limiter answers instead of Redis.
type fallbackLimiter struct{ calls atomic.Int32 }

func (l *fallbackLimiter) Allow(string, int) (bool, int, int)       { l.calls.Add(1); return true, 1, 1 }
func (l *fallbackLimiter) AllowTokens(string, int) (bool, int, int) { return true, 1, 1 }
func (l *fallbackLimiter) AddTokens(string, int)                    {}
func (l *fallbackLimiter) Stop()                                    {}

var errStoreDidNotAnswer = errors.New("the store took its way without Redis")

func answered(ok bool) error {
	if !ok {
		return errStoreDidNotAnswer
	}
	return nil
}

// sharedStoreOps is one call per store that shares the client's breaker. Each
// returns an error when the store went on without Redis.
func sharedStoreOps(c *Client, prefix string) map[string]func() error {
	ctx := context.Background()
	limiter := func(op func(*RateLimiter) bool) func() error {
		return func() error { return answered(op(NewRateLimiter(c, &fallbackLimiter{}, prefix))) }
	}
	return map[string]func() error{
		"organization credits": func() error { _, err := NewManagedCreditStore(c, prefix).Account(ctx, "org"); return err },
		"prepaid credits":      func() error { _, ok := NewCreditStore(c, prefix).GetBalance("key"); return answered(ok) },
		"budget": func() error {
			_, _, ok := NewBudgetStore(c, prefix).GetSpend("org", "org", "", "monthly")
			return answered(ok)
		},
		"budget, asked first": func() error {
			s := NewBudgetStore(c, prefix)
			if !s.Available() {
				return errStoreDidNotAnswer
			}
			_, _, ok := s.GetSpend("org", "org", "", "monthly")
			return answered(ok)
		},
		"agent budget": func() error { _, err := NewAgentBudgetStore(c, prefix).Peek(ctx, "org", "run"); return err },
		"rate limit": func() error {
			local := &fallbackLimiter{}
			NewRateLimiter(c, local, prefix).Allow("key", 1000)
			return answered(local.calls.Load() == 0)
		},
		"rate limits": limiter(func(r *RateLimiter) bool {
			return !r.AllowN([]LimitCheck{{Key: "{org}:rpm", Limit: 1000, Cost: 1}}).Local
		}),
		"rate limit leases": limiter(func(r *RateLimiter) bool {
			return !r.AcquireN([]LeaseCheck{{Key: "{org}:conc", Limit: 1000}}, "lease", time.Minute).Local
		}),
		"spend guard": func() error { _, err := NewSpendGuardStore(c, prefix).Unpause(ctx, "org"); return err },
		"cluster":     func() error { return answered(NewClusterStore(c, time.Minute, prefix).Heartbeat(ClusterNode{ID: "n"})) },
		"tool call budget": func() error {
			_, _, err := NewToolCallBudget(c, prefix).Counts(ctx, "org", "run", ToolCounterSearches)
			return err
		},
		// These call Do without asking first.
		"mcp settlements": func() error { _, err := NewMCPPendingSettlementStore(c, prefix).Len(ctx); return err },
		"mcp tool limits": func() error {
			_, _, err := NewToolCallBudgetStore(c).Rate(ctx, []ToolCallLimit{{Key: prefix + "{org}:tool", Limit: 1000}})
			return err
		},
	}
}

func recoveryPrefix(t *testing.T) string {
	prefix := fmt.Sprintf("test:breaker-recovery:%s:%d:", t.Name(), time.Now().UnixNano())
	t.Cleanup(func() {
		db, _ := strconv.Atoi(os.Getenv("TEST_REDIS_DB"))
		rdb := redis.NewClient(&redis.Options{Addr: redisAddr(), DB: db})
		defer rdb.Close()
		iter := rdb.Scan(bg, 0, prefix+"*", 1000).Iterator()
		for iter.Next(bg) {
			rdb.Del(bg, iter.Val())
		}
	})
	return prefix
}

// Each store, with no other caller on the client, works again after an outage:
// its own first call after the cooldown is the probe that closes the breaker.
func TestStoreAloneRecoversFromAnOutage(t *testing.T) {
	starts := map[string]func(*testing.T, *redisSwitch, func(*Client) error) *Client{
		"redis goes away": func(t *testing.T, sw *redisSwitch, op func(*Client) error) *Client {
			c, err := NewClient(sw.config())
			if err != nil {
				t.Fatal(err)
			}
			if err := op(c); err != nil {
				t.Fatalf("before the outage: %v", err)
			}
			sw.setDown(true)
			for i := 0; i < int(c.breaker.threshold); i++ {
				if op(c) == nil {
					t.Fatal("the store answered without Redis")
				}
			}
			return c
		},
		"redis is away at start": func(t *testing.T, sw *redisSwitch, _ func(*Client) error) *Client {
			sw.setDown(true)
			c, connected, err := NewResilientClient(sw.config())
			if err != nil || connected {
				t.Fatalf("connected=%v err=%v", connected, err)
			}
			return c
		},
	}
	for start, open := range starts {
		for name := range sharedStoreOps(nil, "") {
			t.Run(start+"/"+name, func(t *testing.T) {
				sw, prefix := newRedisSwitch(t), recoveryPrefix(t)
				op := func(c *Client) error { return sharedStoreOps(c, prefix)[name]() }
				c := open(t, sw, op)
				t.Cleanup(func() { c.Close() })
				if !c.breaker.open() {
					t.Fatal("the breaker is not open")
				}

				sw.setDown(false)
				if op(c) == nil {
					t.Fatal("the store asked Redis inside the cooldown")
				}
				endCooldown(c)
				if err := op(c); err != nil {
					t.Fatalf("after the cooldown: %v", err)
				}
				if c.breaker.failures.Load() != 0 {
					t.Fatal("the breaker is still open")
				}
			})
		}
	}
}

// commandCounter counts the stores' commands to Redis: a retried one once, and
// not the handshake of a new connection.
type commandCounter struct{ n atomic.Int32 }

func (h *commandCounter) DialHook(next redis.DialHook) redis.DialHook { return next }
func (h *commandCounter) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		if cmd.Name() != "hello" {
			h.n.Add(1)
		}
		return next(ctx, cmd)
	}
}
func (h *commandCounter) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return next
}

// While Redis is still away, one of many callers after the cooldown probes it.
// The others are refused at once, and all of them go on without Redis.
func TestOneCallerProbesAfterTheCooldown(t *testing.T) {
	for name := range sharedStoreOps(nil, "") {
		t.Run(name, func(t *testing.T) {
			sw := newRedisSwitch(t)
			sw.setDown(true)
			c, _, err := NewResilientClient(sw.config())
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { c.Close() })
			sent := &commandCounter{}
			c.rdb.AddHook(sent)
			op := sharedStoreOps(c, "test:probe:")[name]
			endCooldown(c)

			const callers = 50
			var wg sync.WaitGroup
			var withRedis atomic.Int32
			start := make(chan struct{})
			for i := 0; i < callers; i++ {
				wg.Add(1)
				go func() {
					defer wg.Done()
					<-start
					if op() == nil {
						withRedis.Add(1)
					}
				}()
			}
			close(start)
			wg.Wait()
			if got := sent.n.Load(); got != 1 {
				t.Errorf("%d commands went to Redis, want 1", got)
			}
			if got := withRedis.Load(); got != 0 {
				t.Errorf("%d callers got an answer from a Redis that is away", got)
			}
			if !c.breaker.open() {
				t.Error("the failed probe did not start a new cooldown")
			}
		})
	}
}

// A success that ends while new failures open the breaker can clear the time
// it opened at. The next call sets it again, so the breaker still recovers.
func TestBreakerWithoutAnOpeningTimeRecovers(t *testing.T) {
	c, err := NewClient(newRedisSwitch(t).config())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { c.Close() })
	op := sharedStoreOps(c, recoveryPrefix(t))["organization credits"]
	c.breaker.openNow()
	c.breaker.openedAt.Store(0)

	if err := op(); !errors.Is(err, billing.ErrUnavailable) {
		t.Fatalf("open breaker: err = %v", err)
	}
	if c.breaker.openedAt.Load() == 0 {
		t.Fatal("the cooldown never starts")
	}
	endCooldown(c)
	if err := op(); err != nil {
		t.Fatalf("after the cooldown: %v", err)
	}
}

// A silent Redis holds a credit call for the store's own time limit, not for
// the connection's, on the clients of both constructors.
func TestSilentRedisEndsACreditCallAtTheStoresLimit(t *testing.T) {
	clients := map[string]func(Config) (*Client, error){
		"NewClient": NewClient,
		"NewResilientClient": func(cfg Config) (*Client, error) {
			c, _, err := NewResilientClient(cfg)
			return c, err
		},
	}
	limits := map[string]time.Duration{"prepaid credits": 200 * time.Millisecond, "organization credits": managedOpTimeout}
	for constructor, connect := range clients {
		for name, limit := range limits {
			t.Run(constructor+"/"+name, func(t *testing.T) {
				sw := newRedisSwitch(t)
				c, err := connect(sw.config())
				if err != nil {
					t.Fatal(err)
				}
				t.Cleanup(func() { c.Close() })
				sw.silent.Store(true)
				began := time.Now()
				if sharedStoreOps(c, "test:silent:")[name]() == nil {
					t.Fatal("a silent Redis answered")
				}
				if took := time.Since(began); took > limit+500*time.Millisecond {
					t.Fatalf("the call took %v, the store's limit is %v", took, limit)
				}
			})
		}
	}
}
