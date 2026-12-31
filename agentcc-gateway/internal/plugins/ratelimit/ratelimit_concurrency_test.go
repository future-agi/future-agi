package ratelimit

import (
	"bufio"
	"context"
	"fmt"
	"io"
	"net"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// ome1159dRedis is a synthetic Redis that answers the rate limit scripts.
// While healthy it admits every request and counts it per counter key; once
// full it refuses them as a noeviction Redis at its memory cap refuses a
// script's INCR. Reads (PING) answer either way.
type ome1159dRedis struct {
	full   atomic.Bool
	mu     sync.Mutex
	counts map[string]int64
}

func newOME1159DRedis(t *testing.T) (*ome1159dRedis, string) {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	s := &ome1159dRedis{counts: map[string]int64{}}
	go func() {
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			go s.serve(conn)
		}
	}()
	t.Cleanup(func() { ln.Close() })
	return s, ln.Addr().String()
}

func (s *ome1159dRedis) serve(conn net.Conn) {
	defer conn.Close()
	r := bufio.NewReader(conn)
	for {
		args, err := ome1159dReadCommand(r)
		if err != nil {
			return
		}
		if _, err := io.WriteString(conn, s.reply(args)); err != nil {
			return
		}
	}
}

func (s *ome1159dRedis) reply(args []string) string {
	switch strings.ToUpper(args[0]) {
	case "HELLO":
		return "-ERR unknown command 'HELLO'\r\n"
	case "PING":
		return "+PONG\r\n"
	case "EVALSHA", "EVAL":
	default:
		return "+OK\r\n"
	}
	if s.full.Load() {
		return "-OOM command not allowed when used memory > 'maxmemory'.\r\n"
	}
	numKeys, _ := strconv.Atoi(args[2])
	keys, argv := args[3:3+numKeys], args[3+numKeys:]
	s.mu.Lock()
	defer s.mu.Unlock()
	if len(argv) == 3 { // slidingWindowScript: limit, window, now
		s.counts[keys[0]]++
		n := s.counts[keys[0]]
		return fmt.Sprintf("*5\r\n:1\r\n:%d\r\n:120\r\n:0\r\n:%d\r\n", n, n)
	}
	if len(argv) == 2 { // rateGiveBackScript: the marker, then the counters; the marker's life, delta
		delta, _ := strconv.ParseInt(argv[1], 10, 64)
		for _, key := range keys[1:] {
			s.counts[key] += delta
		}
		return ":1\r\n"
	}
	// multiWindowScript: now_ms, then each counter's window_ms, limit, cost, strict.
	out := "*" + strconv.Itoa(2+numKeys/2) + "\r\n:1\r\n:0\r\n"
	for i := 0; i < numKeys/2; i++ {
		cost, _ := strconv.ParseInt(argv[3+4*i], 10, 64)
		s.counts[keys[2*i]] += cost
		out += ":" + strconv.FormatInt(s.counts[keys[2*i]], 10) + "\r\n"
	}
	return out
}

func ome1159dReadCommand(r *bufio.Reader) ([]string, error) {
	line, err := r.ReadString('\n')
	if err != nil {
		return nil, err
	}
	n, err := strconv.Atoi(strings.TrimSpace(strings.TrimPrefix(line, "*")))
	if err != nil || n < 1 {
		return nil, fmt.Errorf("bad command header %q", line)
	}
	args := make([]string, n)
	for i := range args {
		head, err := r.ReadString('\n')
		if err != nil {
			return nil, err
		}
		size, err := strconv.Atoi(strings.TrimSpace(strings.TrimPrefix(head, "$")))
		if err != nil {
			return nil, err
		}
		buf := make([]byte, size+2)
		if _, err := io.ReadFull(r, buf); err != nil {
			return nil, err
		}
		args[i] = string(buf[:size])
	}
	return args, nil
}

// ome1159dLimiter is one replica's Redis-backed limiter on its own client
// (so no other test's breaker state is shared) with the in-memory fallback.
func ome1159dLimiter(t *testing.T) (*ome1159dRedis, *redisstate.RateLimiter) {
	t.Helper()
	srv, addr := newOME1159DRedis(t)
	c, err := redisstate.NewClient(redisstate.Config{Address: addr, Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = c.Close() })
	local := NewRateLimiter()
	t.Cleanup(local.Stop)
	return srv, redisstate.NewRateLimiter(c, local, "test:ome1159d:")
}

// TestOME1159DAllowFallbackIsWarmWhenRedisRefusesWrites: requests the Redis
// limiter admitted count in the local fallback too, so when a full Redis
// refuses the counter write the fallback admits only what is left of the
// minute, not a fresh limit's burst.
func TestOME1159DAllowFallbackIsWarmWhenRedisRefusesWrites(t *testing.T) {
	srv, rl := ome1159dLimiter(t)
	const limit = 10
	for i := 0; i < 6; i++ {
		if ok, _, _ := rl.Allow("key-1", limit); !ok {
			t.Fatalf("Redis refused request %d of %d", i+1, limit)
		}
	}
	srv.full.Store(true)
	admitted := 0
	for i := 0; i < limit; i++ {
		if ok, _, _ := rl.Allow("key-1", limit); ok {
			admitted++
		}
	}
	if admitted != limit-6 {
		t.Fatalf("after Redis admitted 6 of %d and then refused writes, the fallback admitted %d more, want %d", limit, admitted, limit-6)
	}
}

// TestOME1159DAllowNFallbackIsWarmWhenRedisRefusesWrites is the same for the
// multi-counter path the org-wide limits use.
func TestOME1159DAllowNFallbackIsWarmWhenRedisRefusesWrites(t *testing.T) {
	srv, rl := ome1159dLimiter(t)
	const limit = 10
	checks := func() []redisstate.LimitCheck {
		return []redisstate.LimitCheck{{Key: "org:a:rpm", Limit: limit, Cost: 1}, {Key: "org:a:tpm", Limit: 1000, Cost: 100}}
	}
	for i := 0; i < 6; i++ {
		if d := rl.AllowN(checks()); !d.Allowed || d.Local {
			t.Fatalf("request %d: %+v, want admitted by Redis", i+1, d)
		}
	}
	srv.full.Store(true)
	admitted := 0
	for i := 0; i < limit; i++ {
		if d := rl.AllowN(checks()); d.Allowed {
			admitted++
		}
	}
	// 600 of the 1000 tokens are reserved: the fallback has room for 4.
	if admitted != 4 {
		t.Fatalf("after Redis admitted 6 and then refused writes, the fallback admitted %d more, want 4", admitted)
	}
}

// TestOME1159DSettleAdjustsTheLocalMirror: a token reservation Redis took is
// settled in the local mirror too, so the fallback does not keep the estimate.
func TestOME1159DSettleAdjustsTheLocalMirror(t *testing.T) {
	srv, rl := ome1159dLimiter(t)
	checks := func() []redisstate.LimitCheck {
		return []redisstate.LimitCheck{{Key: "org:a:tpm", Limit: 1000, Cost: 1000}}
	}
	d := rl.AllowN(checks())
	if !d.Allowed || d.Local {
		t.Fatalf("reservation: %+v, want admitted by Redis", d)
	}
	rl.Settle([]string{"org:a:tpm"}, d, -900) // used 100 of 1000
	srv.full.Store(true)
	if d := rl.AllowN(checks()); !d.Allowed || !d.Local {
		t.Fatalf("fallback after settling to 100 of 1000: %+v, want admitted locally", d)
	}
}

// An admitted call's x-ratelimit-reset-requests is what is left of its minute.
// It was the Redis counter key's TTL, 120 s here and up to that live, so a
// client that paces itself by the header waited up to twice too long.
func TestAdmittedCallReportsTheResetOfItsWindow(t *testing.T) {
	_, rl := ome1159dLimiter(t)
	p := New(config.RateLimitConfig{Enabled: true, GlobalRPM: 10}, nil, rl)
	for range 3 {
		before := time.Now().Unix()
		rc := newRC()
		if result := p.ProcessRequest(context.Background(), rc); result.Action != pipeline.Continue {
			t.Fatalf("the call was refused: %v", result.Error)
		}
		if time.Now().Unix() != before {
			continue // the second the limiter read is ambiguous
		}
		assertMetadata(t, rc, "ratelimit_reset", strconv.FormatInt(60-before%60, 10))
		return
	}
	t.Fatal("every attempt straddled a second boundary")
}
