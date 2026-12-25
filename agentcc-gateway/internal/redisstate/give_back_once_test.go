package redisstate

import (
	"context"
	"errors"
	"io"
	"net"
	"os"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

// faultyRedis is a client whose connections to Redis go through a relay that can
// lose an answer, or leave the open connections at a server that is no longer the
// one that takes writes.
type faultyRedis struct {
	*Client
	prefix  string
	word    atomic.Pointer[string]
	opened  atomic.Int64 // connections so far
	demoted atomic.Int64 // the connections up to this one lead to a read-only replica
	lost    atomic.Int32 // answers that were lost
	refused atomic.Int32 // commands that the replica refused
}

// lose lets the next command with word run in Redis, and ends its connection before
// the answer.
func (f *faultyRedis) lose(word string) { f.word.Store(&word) }

// failover makes every connection that is open now lead to a read-only replica.
func (f *faultyRedis) failover() { f.demoted.Store(f.opened.Load()) }

func newFaultyRedis(t *testing.T) *faultyRedis {
	t.Helper()
	_, prefix := r7Client(t)
	f := &faultyRedis{prefix: prefix}
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { ln.Close() })
	go func() {
		for {
			client, err := ln.Accept()
			if err != nil {
				return
			}
			go f.relay(client, f.opened.Add(1))
		}
	}()
	db, _ := strconv.Atoi(os.Getenv("TEST_REDIS_DB"))
	f.Client, err = NewClient(Config{Address: ln.Addr().String(), DB: db, Timeout: 2 * time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { f.Close() })
	return f
}

func (f *faultyRedis) relay(client net.Conn, number int64) {
	defer client.Close()
	server, err := net.Dial("tcp", os.Getenv("TEST_REDIS_ADDR"))
	if err != nil {
		return
	}
	defer server.Close()
	var cut atomic.Bool
	go func() {
		defer server.Close()
		buf := make([]byte, 1<<16)
		for {
			n, err := client.Read(buf)
			if err != nil {
				return
			}
			sent := string(buf[:n])
			if number <= f.demoted.Load() && strings.Contains(sent, "eval") {
				f.refused.Add(1)
				if _, err := io.WriteString(client, "-READONLY You can't write against a read only replica.\r\n"); err != nil {
					return
				}
				continue
			}
			if w := f.word.Load(); w != nil && strings.Contains(sent, *w) && f.word.CompareAndSwap(w, nil) {
				cut.Store(true)
			}
			if _, err := io.WriteString(server, sent); err != nil {
				return
			}
		}
	}()
	buf := make([]byte, 1<<16)
	for {
		n, err := server.Read(buf)
		if err != nil {
			return
		}
		if cut.Load() {
			f.lost.Add(1)
			return
		}
		if _, err := client.Write(buf[:n]); err != nil {
			return
		}
	}
}

// openConnections leaves n idle connections in the client's pool.
func (f *faultyRedis) openConnections(t *testing.T, n int) {
	t.Helper()
	conns := make([]*redis.Conn, n)
	for i := range conns {
		conns[i] = f.Redis().(*redis.Client).Conn()
		if err := conns[i].Ping(context.Background()).Err(); err != nil {
			t.Fatal(err)
		}
	}
	for _, conn := range conns {
		conn.Close()
	}
}

// What is given back twice lets a request through that the limit does not allow.
func TestGiveBackIsSentOnce(t *testing.T) {
	ctx := context.Background()
	t.Run("the calls a minute of a tool", func(t *testing.T) {
		c := newFaultyRedis(t)
		s, key := NewToolCallBudgetStore(c.Client), c.prefix+"{org}:minute"
		count := func() []ToolCallLimit {
			limits := []ToolCallLimit{{Key: key, Limit: 9}}
			if index, _, err := s.Rate(ctx, limits); err != nil || index != -1 {
				t.Fatal(index, err)
			}
			return limits
		}
		// The first one brings the script to Redis.
		if err := s.GiveBack(ctx, count()); err != nil {
			t.Fatal(err)
		}
		count()
		count()
		last := count()
		c.lose("evalsha")
		_ = s.GiveBack(ctx, last)
		if n, _ := c.Redis().Get(ctx, key).Int(); n != 2 || c.lost.Load() != 1 {
			t.Fatalf("%d calls counted after one of 3 was given back and %d answers were lost, want 2 and 1", n, c.lost.Load())
		}
	})
	t.Run("the minute of a limit", func(t *testing.T) {
		c := newFaultyRedis(t)
		rl := NewRateLimiter(c.Client, &r7Local{}, c.prefix)
		var d LimitDecision
		for range 4 {
			if d = rl.AllowN([]LimitCheck{{Key: "org:a:rpm", Limit: 9, Cost: 1}}); !d.Allowed || d.Local {
				t.Fatalf("%+v", d)
			}
		}
		rl.Settle([]string{"org:a:rpm"}, d, -1)
		c.lose("evalsha")
		rl.Settle([]string{"org:a:rpm"}, d, -1)
		if n := rl.r7Count(t, "org:a:rpm", d.Window); n != 2 || c.lost.Load() != 1 {
			t.Fatalf("%d requests counted after 2 of 4 were given back and %d answers were lost, want 2 and 1", n, c.lost.Load())
		}
	})
}

// Every caller's limits, credits and key checks share one circuit breaker. A
// give-back that fails leaves it as it was, and one that Redis did not run is sent
// again.
func TestAFailedGiveBackIsNoOutage(t *testing.T) {
	setup := func(t *testing.T) (*faultyRedis, *RateLimiter, LimitDecision) {
		c := newFaultyRedis(t)
		rl := NewRateLimiter(c.Client, nil, c.prefix)
		var d LimitDecision
		for range 6 {
			if d = rl.AllowN([]LimitCheck{{Key: "org:a:rpm", Limit: 9, Cost: 1}}); !d.Allowed || d.Local {
				t.Fatalf("%+v", d)
			}
		}
		rl.Settle([]string{"org:a:rpm"}, d, -1) // brings the script to Redis
		return c, rl, d
	}
	check := func(t *testing.T, c *faultyRedis, rl *RateLimiter, d LimitDecision) {
		t.Helper()
		if n := rl.r7Count(t, "org:a:rpm", d.Window); n != 2 {
			t.Errorf("%d requests counted after 4 of 6 were given back, want 2", n)
		}
		if !c.Available() || c.breaker.failures.Load() != 0 {
			t.Errorf("the breaker is open: %v, after %d failures; want it as it was", !c.Available(), c.breaker.failures.Load())
		}
		if other := rl.AllowN([]LimitCheck{{Key: "org:b:rpm", Limit: 9, Cost: 1}}); !other.Allowed || other.Local {
			t.Errorf("another organization's request: %+v, want it counted in Redis", other)
		}
	}
	t.Run("three lost answers in a row", func(t *testing.T) {
		c, rl, d := setup(t)
		for range 3 {
			c.lose("evalsha")
			rl.Settle([]string{"org:a:rpm"}, d, -1)
		}
		if n := c.lost.Load(); n != 3 {
			t.Fatalf("%d answers were lost, want 3", n)
		}
		check(t, c, rl, d)
	})
	t.Run("connections to a read-only replica", func(t *testing.T) {
		c, rl, d := setup(t)
		c.openConnections(t, 3)
		c.failover()
		var all sync.WaitGroup
		for range 3 {
			all.Go(func() { rl.Settle([]string{"org:a:rpm"}, d, -1) })
		}
		all.Wait()
		if n := c.refused.Load(); n < 3 {
			t.Fatalf("the replica refused %d commands, want at least 3", n)
		}
		check(t, c, rl, d)
	})
	t.Run("a success is not counted either", func(t *testing.T) {
		c, rl, d := setup(t)
		c.breaker.record(io.EOF)
		c.breaker.record(io.EOF)
		rl.Settle([]string{"org:a:rpm"}, d, -1)
		c.breaker.record(io.EOF)
		if c.Available() {
			t.Fatal("a give-back between three failures kept the breaker closed")
		}
	})
}

// A command that takes something out of a counter is sent again when Redis did not
// run it, and only then.
func TestDoOnceSendsAgainWhatRedisDidNotRun(t *testing.T) {
	c, _ := r7Client(t)
	ctx := context.Background()
	tries := func(fn func(redis.UniversalClient) error) (n int) {
		if err := c.DoOnce(ctx, func(rdb redis.UniversalClient) error { n++; return fn(rdb) }); err == nil {
			t.Fatal("no error")
		}
		return n
	}
	for reply, again := range map[string]bool{
		"READONLY You can't write against a read only replica.":                                  true,
		"ERR Error running script: @user_script: 2: -READONLY You can't write against a replica": true,
		"LOADING Redis is loading the dataset in memory":                                         true,
		"CLUSTERDOWN The cluster is down":                                                        true,
		"TRYAGAIN Multiple keys request during rehashing of slot":                                true,
		"MASTERDOWN Link with MASTER is down":                                                    true,
		"NOREPLICAS Not enough good replicas to write.":                                          true,
		"MOVED 3999 127.0.0.1:6381":                                                              true,
		"ERR value is not an integer or out of range":                                            false,
		"OOM command not allowed when used memory > 'maxmemory'.":                                false,
	} {
		n := tries(func(rdb redis.UniversalClient) error {
			return rdb.Eval(ctx, "return redis.error_reply(ARGV[1])", nil, reply).Err()
		})
		if (n > 1) != again {
			t.Errorf("%q was sent %d times, want again: %v", reply, n, again)
		}
	}
	for _, tc := range []struct {
		err   error
		again bool
	}{
		{&net.OpError{Op: "dial", Err: syscall.ECONNREFUSED}, true},
		{&net.OpError{Op: "write", Err: syscall.EPIPE}, true},
		{redis.ErrPoolTimeout, true},
		{&net.OpError{Op: "read", Err: syscall.ECONNRESET}, false},
		{&net.OpError{Op: "read", Err: os.ErrDeadlineExceeded}, false},
		{io.EOF, false},
		{context.DeadlineExceeded, false},
		{errors.New("something else"), false},
	} {
		if n := tries(func(redis.UniversalClient) error { return tc.err }); (n > 1) != tc.again {
			t.Errorf("%v was sent %d times, want again: %v", tc.err, n, tc.again)
		}
	}
	// The caller's time ends the tries.
	ended, cancel := context.WithCancel(ctx)
	cancel()
	n := 0
	if err := c.DoOnce(ended, func(redis.UniversalClient) error { n++; return redis.ErrPoolTimeout }); err == nil || n != 1 {
		t.Errorf("%d tries after the caller's time ended, want 1 (%v)", n, err)
	}
}

// The copy that a gateway keeps for itself has minutes of its own.
func TestSettleGivesTheLocalCopyItsOwnWindow(t *testing.T) {
	c, prefix := r7Client(t)
	local := &r7Local{}
	rl := NewRateLimiter(c, local, prefix)
	key, check := []string{"org:a:rpm"}, func() []LimitCheck { return []LimitCheck{{Key: "org:a:rpm", Limit: 9, Cost: 1}} }
	d := rl.AllowN(check())
	rl.Settle(key, d, -1)
	if local.settle != 1 || local.lastDecision.Window != 42 || !local.lastDecision.Local {
		t.Fatalf("the copy was given %+v, want its own decision with window 42", local.lastDecision)
	}
	// A request that the copy had no room for is not in it.
	local.refuse = true
	d = rl.AllowN(check())
	rl.Settle(key, d, -1)
	if local.settle != 1 {
		t.Fatal("the copy gave back a request it never counted")
	}
	rl.Settle(key, d, 5)
	if local.settle != 2 || local.lastDelta != 5 {
		t.Fatal("the copy did not get what the request used")
	}
}
