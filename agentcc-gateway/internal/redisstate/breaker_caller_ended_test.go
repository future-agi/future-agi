package redisstate

import (
	"bytes"
	"context"
	"errors"
	"net"
	"os"
	"sync/atomic"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// slowRedis is a TCP proxy in front of the test Redis that holds back each
// answer for delay, or drops it while silent.
type slowRedis struct {
	addr   string
	delay  atomic.Int64
	silent atomic.Bool
	asked  atomic.Int32 // how often it was asked for its role
}

func newSlowRedis(t *testing.T) *slowRedis {
	t.Helper()
	if os.Getenv("TEST_REDIS_ADDR") == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { ln.Close() })
	s := &slowRedis{addr: ln.Addr().String()}
	go func() {
		for {
			client, err := ln.Accept()
			if err != nil {
				return
			}
			server, err := net.Dial("tcp", redisAddr())
			if err != nil {
				client.Close()
				continue
			}
			go s.copy(server, client, func(b []byte) bool {
				s.asked.Add(int32(bytes.Count(bytes.ToLower(b), []byte("\r\nrole\r\n"))))
				return true
			})
			go s.copy(client, server, func([]byte) bool {
				time.Sleep(time.Duration(s.delay.Load()))
				return !s.silent.Load()
			})
		}
	}()
	return s
}

func (s *slowRedis) copy(dst, src net.Conn, pass func([]byte) bool) {
	defer dst.Close()
	defer src.Close()
	buf := make([]byte, 64<<10)
	for {
		n, err := src.Read(buf)
		if err != nil {
			return
		}
		if pass(buf[:n]) {
			if _, err := dst.Write(buf[:n]); err != nil {
				return
			}
		}
	}
}

// eachClient runs test on both kinds of client, and on each with the breaker of
// the client itself and with one of its own on the same pool.
func eachClient(t *testing.T, cfg Config, test func(t *testing.T, s *slowRedis, c *Client)) {
	makes := map[string]func(Config) (*Client, error){
		"NewClient":          NewClient,
		"NewResilientClient": func(cfg Config) (*Client, error) { c, _, err := NewResilientClient(cfg); return c, err },
	}
	for name, make := range makes {
		for _, own := range []string{"", ", own breaker"} {
			t.Run(name+own, func(t *testing.T) {
				s := newSlowRedis(t)
				cfg.Address = s.addr
				c, err := make(cfg)
				if err != nil {
					t.Fatal(err)
				}
				owner := c
				t.Cleanup(func() { owner.Close() })
				if own != "" {
					c = c.WithOwnBreaker()
				}
				test(t, s, c)
			})
		}
	}
}

func callerLimit(parent context.Context, d time.Duration) (context.Context, context.CancelFunc) {
	return context.WithTimeoutCause(parent, d, models.RequestTimeLimit(d))
}

func endedCaller() context.Context {
	ctx, cancel := callerLimit(bg, time.Nanosecond)
	<-ctx.Done()
	cancel()
	return ctx
}

func goneCaller() context.Context {
	ctx, cancel := context.WithCancel(bg)
	cancel()
	return ctx
}

func get(ctx context.Context, rdb redis.UniversalClient) error {
	if err := rdb.Get(ctx, "test:caller-ended:none").Err(); err != redis.Nil {
		return err
	}
	return nil
}

// untilError repeats op, so the time that ends ctx cuts it at any point.
func untilError(c *Client, ctx context.Context, op func(context.Context, redis.UniversalClient) error) error {
	return c.Do(func(rdb redis.UniversalClient) error {
		for {
			if err := op(ctx, rdb); err != nil {
				return err
			}
		}
	})
}

// askingEnds waits for the breaker's own question.
func askingEnds(t *testing.T, c *Client) {
	t.Helper()
	for end := time.Now().Add(5 * time.Second); c.asking.Load(); time.Sleep(time.Millisecond) {
		if time.Now().After(end) {
			t.Fatal("the breaker's question does not end")
		}
	}
}

// openForProbe opens c's breaker and ends the cooldown.
func openForProbe(c *Client) {
	c.breaker.openNow()
	endCooldown(c)
}

var redisWays = map[string]func(context.Context, redis.UniversalClient) error{
	"command": get,
	"pipeline": func(ctx context.Context, rdb redis.UniversalClient) error {
		_, err := rdb.Pipelined(ctx, func(p redis.Pipeliner) error { p.Echo(ctx, "a"); p.Echo(ctx, "b"); return nil })
		return err
	},
	"command of a pipeline": func(ctx context.Context, rdb redis.UniversalClient) error {
		p := rdb.Pipeline()
		p.Echo(ctx, "a")
		last := p.Echo(ctx, "b")
		_, _ = p.Exec(ctx)
		return last.Err()
	},
	"transaction": func(ctx context.Context, rdb redis.UniversalClient) error {
		_, err := rdb.TxPipelined(ctx, func(p redis.Pipeliner) error { p.Echo(ctx, "a"); p.Echo(ctx, "b"); return nil })
		return err
	},
	"watched transaction": func(ctx context.Context, rdb redis.UniversalClient) error {
		return rdb.Watch(ctx, func(tx *redis.Tx) error {
			if err := tx.Get(ctx, "test:caller-ended:none").Err(); err != redis.Nil {
				return err
			}
			_, err := tx.TxPipelined(ctx, func(p redis.Pipeliner) error { p.Echo(ctx, "a"); return nil })
			return err
		}, "test:caller-ended:none")
	},
	"script": func(ctx context.Context, rdb redis.UniversalClient) error {
		return redis.NewScript("return 1").Run(ctx, rdb, nil).Err()
	},
	"unknown script": func(ctx context.Context, rdb redis.UniversalClient) error {
		return redis.NewScript("return '"+time.Now().String()+"'").Run(ctx, rdb, nil).Err()
	},
}

// A command that its caller ended says nothing about Redis: it does not count,
// whichever way the command goes and whenever its caller ends.
func TestCommandEndedByItsCallerDoesNotCount(t *testing.T) {
	callers := map[string]struct {
		ctx  func() (context.Context, context.CancelFunc)
		want error
	}{
		"limit passes": {func() (context.Context, context.CancelFunc) { return callerLimit(bg, 30*time.Millisecond) }, context.DeadlineExceeded},
		"limit passed": {func() (context.Context, context.CancelFunc) { return endedCaller(), func() {} }, context.DeadlineExceeded},
		"end of a long limit": {func() (context.Context, context.CancelFunc) {
			return context.WithTimeoutCause(bg, 30*time.Millisecond, models.RequestTimeLimit(time.Hour))
		}, context.DeadlineExceeded},
		"limit under a store's": {func() (context.Context, context.CancelFunc) {
			caller, cancel := callerLimit(bg, 30*time.Millisecond)
			ctx, cancelStore := context.WithTimeout(caller, time.Minute)
			return ctx, func() { cancelStore(); cancel() }
		}, context.DeadlineExceeded},
		"client gone": {func() (context.Context, context.CancelFunc) {
			ctx, cancel := context.WithCancel(bg)
			time.AfterFunc(30*time.Millisecond, cancel)
			return ctx, cancel
		}, context.Canceled},
	}
	eachClient(t, Config{Timeout: 5 * time.Second}, func(t *testing.T, s *slowRedis, c *Client) {
		s.delay.Store(int64(20 * time.Millisecond))
		for way, op := range redisWays {
			for caller, tc := range callers {
				t.Run(way+"/"+caller, func(t *testing.T) {
					for i := 0; i < int(c.breaker.threshold)+1; i++ {
						ctx, cancel := tc.ctx()
						err := untilError(c, ctx, op)
						cancel()
						// The connection's own deadline can end a read first.
						if !errors.Is(err, tc.want) && !(tc.want == context.DeadlineExceeded && errors.Is(err, os.ErrDeadlineExceeded)) {
							t.Fatalf("err = %v, want %v", err, tc.want)
						}
					}
					if n := c.breaker.failures.Load(); n != 0 {
						t.Fatalf("%d of these calls counted as Redis failures", n)
					}
				})
			}
		}
	})
}

// A caller that ends while it waits for a connection does not count either.
func TestWaitForAConnectionEndedByItsCallerDoesNotCount(t *testing.T) {
	eachClient(t, Config{Timeout: 5 * time.Second, PoolSize: 1}, func(t *testing.T, _ *slowRedis, c *Client) {
		keepConnection(t, c)
		ctx, cancel := callerLimit(bg, 30*time.Millisecond)
		defer cancel()
		if err := untilError(c, ctx, get); !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("err = %v", err)
		}
		if c.breaker.failures.Load() != 0 {
			t.Fatal("the wait counted as a Redis failure")
		}
	})
}

// keepConnection takes one connection of c's pool until the test ends.
func keepConnection(t *testing.T, c *Client) {
	t.Helper()
	ctx, cancel := context.WithCancel(bg)
	got, done := make(chan struct{}), make(chan struct{})
	go func() {
		defer close(done)
		_ = c.rdb.Watch(ctx, func(tx *redis.Tx) error {
			close(got)
			<-ctx.Done()
			return nil
		}, "test:caller-ended:held")
	}()
	t.Cleanup(func() { cancel(); <-done })
	<-got
}

// The gateway's own time limit for Redis counts, with or without a caller's.
func TestTheStoresOwnLimitCounts(t *testing.T) {
	longer, cancel := callerLimit(bg, time.Hour)
	defer cancel()
	limits := map[string]context.Context{
		"no caller limit":        bg,
		"longer caller limit":    longer,
		"detached from a caller": context.WithoutCancel(endedCaller()),
	}
	eachClient(t, Config{Timeout: 5 * time.Second}, func(t *testing.T, s *slowRedis, c *Client) {
		s.delay.Store(int64(20 * time.Millisecond))
		for name, parent := range limits {
			t.Run(name, func(t *testing.T) {
				c.breaker.recordSuccess()
				for i := 0; i < int(c.breaker.threshold); i++ {
					ctx, cancel := context.WithTimeout(parent, 30*time.Millisecond)
					err := untilError(c, ctx, get)
					cancel()
					if !errors.Is(err, context.DeadlineExceeded) && !errors.Is(err, os.ErrDeadlineExceeded) {
						t.Fatalf("err = %v", err)
					}
				}
				if !c.breaker.open() {
					t.Fatal("the breaker stayed closed")
				}
			})
		}
	})
}

// A Redis that does not answer opens the breaker: for a call without a limit,
// and for a caller that gave it the client's whole timeout.
func TestSilentRedisOpensTheBreaker(t *testing.T) {
	eachClient(t, Config{Timeout: 200 * time.Millisecond}, func(t *testing.T, s *slowRedis, c *Client) {
		for name, limit := range map[string]time.Duration{"no limit": time.Hour, "a longer caller limit": 300 * time.Millisecond} {
			t.Run(name, func(t *testing.T) {
				c.breaker.recordSuccess()
				s.silent.Store(false)
				if err := c.Ping(bg); err != nil {
					t.Fatal(err)
				}
				s.silent.Store(true)
				// The first call has a connection, the others need a new one.
				for want := int64(1); want <= c.breaker.threshold; want++ {
					ctx, cancel := callerLimit(bg, limit)
					err := c.Do(func(rdb redis.UniversalClient) error { return get(ctx, rdb) })
					cancel()
					if got := c.breaker.failures.Load(); err == nil || got != want {
						t.Fatalf("call %d: err = %v, %d failures counted", want, err, got)
					}
				}
				if !c.breaker.open() {
					t.Fatal("the breaker stayed closed")
				}
			})
		}
	})
}

// A command counts when Redis had the client's timeout for all of it, also when
// a short part of it, a connection's handshake, was ended by the caller.
func TestTheWholeCommandDecidesNotItsHandshake(t *testing.T) {
	h := callerHook{timeout: 200 * time.Millisecond}
	command := func(before time.Duration) error {
		handshake := h.ProcessHook(func(ctx context.Context, _ redis.Cmder) error { return ctx.Err() })
		return h.ProcessHook(func(ctx context.Context, cmd redis.Cmder) error {
			time.Sleep(before)
			return handshake(ctx, cmd)
		})(endedCaller(), redis.NewStatusCmd(bg))
	}
	for before, want := range map[time.Duration]int64{0: 0, 250 * time.Millisecond: 1} {
		c := &Client{breaker: newCircuitBreaker(3, time.Hour)}
		_ = c.Do(func(redis.UniversalClient) error { return command(before) })
		if got := c.breaker.failures.Load(); got != want {
			t.Errorf("after %v: %d failures, want %d", before, got, want)
		}
	}
}

// Users of the error see what go-redis returned.
func TestMarkedErrorReadsLikeTheOriginal(t *testing.T) {
	eachClient(t, Config{Timeout: 5 * time.Second}, func(t *testing.T, _ *slowRedis, c *Client) {
		err := c.rdb.Get(endedCaller(), "test:caller-ended:none").Err()
		var end commandEnd
		if !errors.As(err, &end) {
			t.Fatalf("%v is not marked", err)
		}
		var netErr net.Error
		if !errors.Is(err, context.DeadlineExceeded) || !errors.As(err, &netErr) || !netErr.Timeout() ||
			err.Error() != context.DeadlineExceeded.Error() {
			t.Fatalf("the marked error reads as %v", err)
		}
		if err := c.rdb.Get(bg, "test:caller-ended:none").Err(); err != redis.Nil {
			t.Fatalf("a missing key: %v, want redis.Nil itself", err)
		}
	})
}

// A probe that its caller ends is finished by the breaker's own question: Redis
// answers and the breaker closes.
func TestProbeEndedByItsCallerStillClosesTheBreaker(t *testing.T) {
	eachClient(t, Config{Timeout: 5 * time.Second}, func(t *testing.T, s *slowRedis, c *Client) {
		s.delay.Store(int64(20 * time.Millisecond))
		for name, ctx := range map[string]context.Context{"limit passed": endedCaller(), "client gone": goneCaller()} {
			t.Run(name, func(t *testing.T) {
				openForProbe(c)
				before := s.asked.Load()
				if err := c.Do(func(rdb redis.UniversalClient) error { return get(ctx, rdb) }); err == nil {
					t.Fatal("the caller got an answer")
				}
				askingEnds(t, c)
				if c.breaker.failures.Load() != 0 || !c.Available() {
					t.Fatal("the breaker is still open")
				}
				if got := s.asked.Load() - before; got != 1 {
					t.Fatalf("%d questions, want 1", got)
				}
			})
		}
	})
}

// A probe asks once, and a closed breaker never does.
func TestEachProbeAsksOnce(t *testing.T) {
	eachClient(t, Config{Timeout: 5 * time.Second}, func(t *testing.T, s *slowRedis, c *Client) {
		sent := &commandCounter{}
		c.rdb.AddHook(sent)
		before := s.asked.Load()
		openForProbe(c)
		if err := c.Do(func(rdb redis.UniversalClient) error { return get(bg, rdb) }); err != nil {
			t.Fatal(err)
		}
		if c.breaker.failures.Load() != 0 {
			t.Fatal("the breaker is still open")
		}
		_ = c.Do(func(rdb redis.UniversalClient) error { return get(endedCaller(), rdb) })
		askingEnds(t, c)
		if got, asked := sent.n.Load(), s.asked.Load()-before; got != 3 || asked != 1 {
			t.Fatalf("%d commands and %d questions, want 3 and 1", got, asked)
		}
	})
}

// Without an answer the breaker stays open for a cooldown that begins when the question
// ends: when Redis is silent, and when no connection is free.
func TestNoAnswerLeavesTheBreakerOpen(t *testing.T) {
	stops := map[string]func(*testing.T, *slowRedis, *Client){
		"silent Redis":       func(_ *testing.T, s *slowRedis, _ *Client) { s.silent.Store(true) },
		"no free connection": func(t *testing.T, _ *slowRedis, c *Client) { keepConnection(t, c) },
	}
	for name, stop := range stops {
		t.Run(name, func(t *testing.T) {
			eachClient(t, Config{Timeout: 200 * time.Millisecond, PoolSize: 1}, func(t *testing.T, s *slowRedis, c *Client) {
				stop(t, s, c)
				openForProbe(c)
				asked := time.Now()
				_ = c.Do(func(rdb redis.UniversalClient) error { return get(endedCaller(), rdb) })
				askingEnds(t, c)
				if got := c.breaker.failures.Load(); got != c.breaker.threshold+1 {
					t.Errorf("%d failures, want one more than %d", got, c.breaker.threshold)
				}
				if began := time.Unix(0, c.breaker.openedAt.Load()); !c.breaker.open() || began.Sub(asked) < 150*time.Millisecond {
					t.Errorf("open %t, and the cooldown began %v after the question", c.breaker.open(), began.Sub(asked))
				}
			})
		})
	}
}

// A call does not wait long for the answer to its question. When the answer comes, it
// closes the breaker without the call.
func TestASlowAnswerClosesTheBreakerWithoutItsCall(t *testing.T) {
	eachClient(t, Config{Timeout: 5 * time.Second}, func(t *testing.T, s *slowRedis, c *Client) {
		s.delay.Store(int64(2 * questionWait))
		openForProbe(c)
		start := time.Now()
		err := c.Do(func(redis.UniversalClient) error { t.Error("the call went to Redis"); return nil })
		if took := time.Since(start); !errors.Is(err, ErrCircuitOpen) || took >= 2*questionWait {
			t.Fatalf("%v after %v, want the breaker's refusal after %v", err, took, questionWait)
		}
		askingEnds(t, c)
		if c.breaker.tripped() {
			t.Fatal("the answer left the breaker open")
		}
	})
}

// An answer says nothing about an outage that began after its question.
func TestALateAnswerDoesNotCloseANewerOpening(t *testing.T) {
	eachClient(t, Config{Timeout: 5 * time.Second}, func(t *testing.T, s *slowRedis, c *Client) {
		s.delay.Store(int64(2 * questionWait))
		newerOpeningDuringAQuestion(t, c)
		if !c.breaker.open() {
			t.Fatal("the answer for the older opening closed the breaker")
		}
	})
}

func TestALateSilenceDoesNotCount(t *testing.T) {
	eachClient(t, Config{Timeout: 500 * time.Millisecond}, func(t *testing.T, s *slowRedis, c *Client) {
		s.silent.Store(true)
		newerOpeningDuringAQuestion(t, c)
		if n := c.breaker.failures.Load(); n != c.breaker.threshold {
			t.Fatalf("failures = %d after the question of the older opening, want %d", n, c.breaker.threshold)
		}
	})
}

// newerOpeningDuringAQuestion closes and opens the breaker while its question is under
// way, and waits for that to end.
func newerOpeningDuringAQuestion(t *testing.T, c *Client) {
	t.Helper()
	openForProbe(c)
	_ = c.Do(func(rdb redis.UniversalClient) error { return get(endedCaller(), rdb) })
	if !c.asking.Load() {
		t.Fatal("no question under way")
	}
	c.breaker.recordSuccess()
	c.breaker.openNow()
	askingEnds(t, c)
}

// One breaker has one question under way, however short its cooldown is.
func TestOneBreakerAsksOneQuestionAtATime(t *testing.T) {
	eachClient(t, Config{Timeout: time.Second}, func(t *testing.T, s *slowRedis, c *Client) {
		s.silent.Store(true)
		sent := &commandCounter{}
		c.rdb.AddHook(sent)
		const probes = 10
		for i := 0; i < probes; i++ {
			openForProbe(c)
			_ = c.Do(func(rdb redis.UniversalClient) error { return get(endedCaller(), rdb) })
		}
		askingEnds(t, c)
		if got := sent.n.Load(); got != 1 {
			t.Fatalf("%d commands of %d probes while the first question ran, want 1", got, probes)
		}
	})
}

// Clients on one pool each ask a question of their own, also when their probes end
// at the same time, and only the owner's Close ends the pool.
func TestEachBreakerOnAPoolAsksItsOwnQuestion(t *testing.T) {
	eachClient(t, Config{Timeout: 5 * time.Second}, func(t *testing.T, s *slowRedis, c *Client) {
		s.delay.Store(int64(200 * time.Millisecond))
		child := c.WithOwnBreaker()
		clients := []*Client{c, child, child.WithOwnBreaker()}
		for _, c := range clients {
			openForProbe(c)
			_ = c.Do(func(rdb redis.UniversalClient) error { return get(endedCaller(), rdb) })
		}
		for i, c := range clients {
			askingEnds(t, c)
			if !c.Available() {
				t.Errorf("the breaker of client %d is still open", i)
			}
		}
		for i := 0; i < 2; i++ {
			_ = clients[2].Close()
			_ = child.Close()
		}
		if err := c.rdb.Ping(bg).Err(); err != nil {
			t.Fatalf("the pool is closed: %v", err)
		}
		_, _ = c.poolOwner().Close(), c.poolOwner().Close()
		if err := c.rdb.Ping(bg).Err(); !errors.Is(err, redis.ErrClosed) {
			t.Fatalf("err = %v, want a closed pool", err)
		}
	})
}

// A gateway that starts while Redis is silent recovers in the same way.
func TestProbeEndedByItsCallerClosesABreakerThatStartedOpen(t *testing.T) {
	s := newSlowRedis(t)
	s.silent.Store(true)
	c, ok, err := NewResilientClient(Config{Address: s.addr, Timeout: 500 * time.Millisecond})
	if err != nil || ok {
		t.Fatalf("ok = %v, err = %v, want a client that starts without Redis", ok, err)
	}
	t.Cleanup(func() { c.Close() })
	s.silent.Store(false)
	endCooldown(c)
	_ = c.Do(func(rdb redis.UniversalClient) error { return get(endedCaller(), rdb) })
	askingEnds(t, c)
	if !c.Available() {
		t.Fatal("the breaker is still open")
	}
}

// A read-only replica answers questions and reads. Neither closes the breaker that its refusals
// opened, also when the caller of the probe has ended.
func TestReadOnlyReplicaKeepsTheBreakerOpen(t *testing.T) {
	srv := newRefusingRedis(t, "READONLY You can't write against a read only replica.")
	c, err := NewClient(Config{Address: srv.addr(), Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	for i := 0; i < int(c.breaker.threshold); i++ {
		_ = c.Do(func(rdb redis.UniversalClient) error { return rdb.Set(bg, "k", "v", 0).Err() })
	}
	if !c.breaker.open() {
		t.Fatal("refused writes left the breaker closed")
	}
	endCooldown(c)
	if err := c.Do(func(rdb redis.UniversalClient) error { return get(endedCaller(), rdb) }); !errors.Is(err, ErrCircuitOpen) {
		t.Fatalf("a call after the cooldown: %v, want ErrCircuitOpen", err)
	}
	askingEnds(t, c)
	if !c.breaker.open() {
		t.Fatal("the breaker is closed, although Redis refuses writes")
	}
}

// Close returns in time when Redis is silent, and no question outlives it: neither
// the client's own, nor one of a client on the same pool.
func TestCloseWaitsForTheAnswer(t *testing.T) {
	const timeout = 500 * time.Millisecond
	eachClient(t, Config{Timeout: timeout}, func(t *testing.T, s *slowRedis, c *Client) {
		s.silent.Store(true)
		closing := []*Client{c}
		if c.owner != nil {
			closing = append(closing, c.owner)
		}
		for _, closes := range closing {
			openForProbe(c)
			_ = c.Do(func(rdb redis.UniversalClient) error { return get(endedCaller(), rdb) })
			if !c.asking.Load() {
				t.Fatal("no question under way")
			}
			start := time.Now()
			_ = closes.Close()
			if took := time.Since(start); took > 2*timeout {
				t.Fatalf("Close took %v", took)
			}
			if c.asking.Load() {
				t.Fatal("the question outlives Close")
			}
		}
	})
}
