package redisstate

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

const oomReply = "OOM command not allowed when used memory > 'maxmemory'."

// oomRedis is a minimal RESP2 server that behaves like a full noeviction
// Redis: every write is refused with the OOM error reply, reads answer.
type oomRedis struct {
	ln         net.Listener
	wg         sync.WaitGroup
	writeReply string
}

func newOOMRedis(t *testing.T) *oomRedis {
	t.Helper()
	return newRefusingRedis(t, oomReply)
}

// newRefusingRedis answers every write with the given error reply.
func newRefusingRedis(t *testing.T, writeReply string) *oomRedis {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	s := &oomRedis{ln: ln, writeReply: writeReply}
	s.wg.Add(1)
	go func() {
		defer s.wg.Done()
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			s.wg.Add(1)
			go func() {
				defer s.wg.Done()
				s.serve(conn)
			}()
		}
	}()
	t.Cleanup(func() {
		ln.Close()
		s.wg.Wait()
	})
	return s
}

func (s *oomRedis) addr() string { return s.ln.Addr().String() }

func (s *oomRedis) serve(conn net.Conn) {
	defer conn.Close()
	r := bufio.NewReader(conn)
	for {
		args, err := readRESPCommand(r)
		if err != nil {
			return
		}
		if len(args) == 0 {
			continue
		}
		var reply string
		switch strings.ToUpper(args[0]) {
		case "PING":
			reply = "+PONG\r\n"
		case "SISMEMBER":
			reply = ":0\r\n"
		case "GET", "HGET":
			reply = "$-1\r\n"
		case "EVALSHA":
			reply = "-NOSCRIPT No matching script. Please use EVAL.\r\n"
		case "SET", "SADD", "HSET", "HINCRBY", "INCR", "INCRBY", "INCRBYFLOAT",
			"EXPIRE", "PEXPIRE", "EVAL", "PUBLISH":
			// PUBLISH is not a write in real Redis; refusing it here keeps the
			// credential revocation write path failing as a whole.
			reply = "-" + s.writeReply + "\r\n"
		default:
			reply = "-ERR unknown command '" + args[0] + "'\r\n"
		}
		if _, err := io.WriteString(conn, reply); err != nil {
			return
		}
	}
}

func readRESPCommand(r *bufio.Reader) ([]string, error) {
	line, err := r.ReadString('\n')
	if err != nil {
		return nil, err
	}
	line = strings.TrimRight(line, "\r\n")
	if !strings.HasPrefix(line, "*") {
		return strings.Fields(line), nil
	}
	n, err := strconv.Atoi(line[1:])
	if err != nil {
		return nil, err
	}
	args := make([]string, 0, n)
	for i := 0; i < n; i++ {
		hdr, err := r.ReadString('\n')
		if err != nil {
			return nil, err
		}
		size, err := strconv.Atoi(strings.TrimRight(hdr, "\r\n")[1:])
		if err != nil {
			return nil, err
		}
		buf := make([]byte, size+2)
		if _, err := io.ReadFull(r, buf); err != nil {
			return nil, err
		}
		args = append(args, string(buf[:size]))
	}
	return args, nil
}

const validRevocationTestHash = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

// A full noeviction store refuses writes with an OOM reply. Those replies must
// not open the breaker: the store is reachable, so revocation reads for valid
// keys keep answering instead of failing closed (401) for every key.
func TestOME1159BreakerOOMWritesDoNotBlockRevocationReads(t *testing.T) {
	srv := newOOMRedis(t)
	client, err := NewClient(Config{Address: srv.addr(), Timeout: time.Second})
	if err != nil {
		t.Fatalf("NewClient: %v", err)
	}
	defer client.Close()

	budgets := NewBudgetStore(client, "test:ome1159:oom:")
	broadcaster := NewKeyRevocationBroadcaster(client)
	ctx := context.Background()

	for i := 0; i < 10; i++ {
		// Writes refused by OOM stay fail-closed for their callers.
		if total, ok := budgets.RecordSpend("org1", "org", "", "monthly", "", 0.01); ok || total != -1 {
			t.Fatalf("OOM spend write %d reported success: total=%v ok=%v", i, total, ok)
		}
		if err := broadcaster.PublishCredentialWithError(ctx, "key-1", validRevocationTestHash); err == nil {
			t.Fatalf("OOM revocation write %d reported success", i)
		}
	}

	if !client.Available() {
		t.Fatal("OOM replies opened the circuit breaker: the store is reachable")
	}
	revoked, err := broadcaster.CheckKeyRevocation(ctx, validRevocationTestHash)
	if err != nil || revoked {
		t.Fatalf("revocation read after OOM writes: revoked=%v err=%v (want false, nil)", revoked, err)
	}
	revoked, err = broadcaster.CheckCredentialRevocation(ctx, "key-1", validRevocationTestHash)
	if err != nil || revoked {
		t.Fatalf("credential revocation read after OOM writes: revoked=%v err=%v (want false, nil)", revoked, err)
	}
}

// Any Redis error reply (OOM, WRONGTYPE, NOSCRIPT, nil) proves the server
// answered, so it must never count as a breaker failure.
func TestOME1159BreakerIgnoresRedisErrorReplies(t *testing.T) {
	srv := newOOMRedis(t)
	client, err := NewClient(Config{Address: srv.addr(), Timeout: time.Second})
	if err != nil {
		t.Fatalf("NewClient: %v", err)
	}
	defer client.Close()
	ctx := context.Background()

	cmds := map[string]func(redis.UniversalClient) error{
		"OOM":       func(rdb redis.UniversalClient) error { return rdb.Set(ctx, "k", "v", 0).Err() },
		"unknown":   func(rdb redis.UniversalClient) error { return rdb.Do(ctx, "WRONGTYPE-PROBE").Err() },
		"nil reply": func(rdb redis.UniversalClient) error { return rdb.Get(ctx, "k").Err() },
		"wrapped": func(rdb redis.UniversalClient) error {
			return fmt.Errorf("spend: %w", rdb.Set(ctx, "k", "v", 0).Err())
		},
	}
	for name, fn := range cmds {
		for i := 0; i < 5; i++ {
			if err := client.Do(fn); err == nil || errors.Is(err, ErrCircuitOpen) {
				t.Fatalf("%s attempt %d: err=%v, want the Redis error reply", name, i, err)
			}
		}
		if !client.Available() {
			t.Fatalf("%s replies opened the circuit breaker", name)
		}
	}
}

// Transport failures still open the breaker so callers stop blocking on a
// dead store.
func TestOME1159BreakerStillOpensOnTransportErrors(t *testing.T) {
	client := &Client{
		rdb: redis.NewClient(&redis.Options{
			// Not a closed port: another test can get that one.
			Dialer: func(_ context.Context, network, _ string) (net.Conn, error) {
				return nil, &net.OpError{Op: "dial", Net: network, Err: syscall.ECONNREFUSED}
			},
			DialTimeout: 200 * time.Millisecond,
			ReadTimeout: 200 * time.Millisecond, WriteTimeout: 200 * time.Millisecond,
			MaxRetries: -1,
		}),
		breaker: newCircuitBreaker(3, time.Minute),
	}
	defer client.Close()
	ctx := context.Background()
	for i := 0; i < 3; i++ {
		_ = client.Do(func(rdb redis.UniversalClient) error { return rdb.Ping(ctx).Err() })
	}
	if client.Available() {
		t.Fatal("three refused connections did not open the circuit breaker")
	}
	if err := client.Do(func(redis.UniversalClient) error { return nil }); !errors.Is(err, ErrCircuitOpen) {
		t.Fatalf("open breaker: err=%v, want ErrCircuitOpen", err)
	}

	// A deadline that expires on the client side is a timeout: it counts.
	timeouts := &Client{rdb: client.rdb, breaker: newCircuitBreaker(2, time.Minute)}
	for i := 0; i < 2; i++ {
		_ = timeouts.Do(func(redis.UniversalClient) error { return context.DeadlineExceeded })
	}
	if timeouts.Available() {
		t.Fatal("two deadline errors did not open the circuit breaker")
	}
}

// The same scenario against a real Redis filled to its noeviction cap. The
// test reconfigures maxmemory server-wide, so it needs its own scratch Redis
// (TEST_REDIS_CAP_ADDR), never the shared TEST_REDIS_ADDR other packages use.
func TestOME1159BreakerRealRedisAtCapKeepsRevocationReads(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_CAP_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_CAP_ADDR not set")
	}
	client, err := NewClient(Config{Address: addr, DB: 14, Timeout: time.Second})
	if err != nil {
		t.Fatalf("NewClient: %v", err)
	}
	defer client.Close()
	ctx := context.Background()
	rdb := client.Redis()

	prev, err := rdb.ConfigGet(ctx, "maxmemory*").Result()
	if err != nil {
		t.Skipf("CONFIG GET denied: %v", err)
	}
	defer func() {
		rdb.FlushDB(ctx)
		rdb.ConfigSet(ctx, "maxmemory-policy", prev["maxmemory-policy"])
		rdb.ConfigSet(ctx, "maxmemory", prev["maxmemory"])
	}()
	filler := strings.Repeat("x", 4096)
	for i := 0; i < 256; i++ {
		if err := rdb.Set(ctx, fmt.Sprintf("test:ome1159:fill:%d", i), filler, 0).Err(); err != nil {
			t.Fatalf("filler write %d: %v", i, err)
		}
	}
	used, err := rdb.Info(ctx, "memory").Result()
	if err != nil {
		t.Fatalf("INFO memory: %v", err)
	}
	var usedBytes int64
	for _, line := range strings.Split(used, "\r\n") {
		if v, ok := strings.CutPrefix(line, "used_memory:"); ok {
			usedBytes, _ = strconv.ParseInt(v, 10, 64)
		}
	}
	// Cap below current use: noeviction now refuses every write with OOM.
	if err := rdb.ConfigSet(ctx, "maxmemory-policy", "noeviction").Err(); err != nil {
		t.Fatalf("CONFIG SET policy: %v", err)
	}
	if err := rdb.ConfigSet(ctx, "maxmemory", strconv.FormatInt(usedBytes-256*1024, 10)).Err(); err != nil {
		t.Fatalf("CONFIG SET maxmemory: %v", err)
	}
	if err := rdb.Set(ctx, "test:ome1159:probe", "x", 0).Err(); err == nil || !strings.HasPrefix(err.Error(), "OOM") {
		t.Fatalf("probe write at the cap: err=%v, want OOM", err)
	}

	budgets := NewBudgetStore(client, "test:ome1159:oom:")
	broadcaster := NewKeyRevocationBroadcaster(client)
	for i := 0; i < 10; i++ {
		if _, ok := budgets.RecordSpend("org1", "org", "", "monthly", "", 0.01); ok {
			t.Fatalf("spend write %d at the cap reported success", i)
		}
	}
	if !client.Available() {
		t.Fatal("OOM replies at the cap opened the circuit breaker")
	}
	revoked, err := broadcaster.CheckKeyRevocation(ctx, validRevocationTestHash)
	if err != nil || revoked {
		t.Fatalf("revocation read at the cap: revoked=%v err=%v (want false, nil)", revoked, err)
	}
}

// READONLY and MASTERDOWN replies mean the configured address is no longer a
// writable, in-sync primary: its reads may be stale, so revocation freshness
// must fail closed. These replies keep counting against the breaker.
func TestOME1159BreakerStillOpensOnReplicaReplies(t *testing.T) {
	for _, reply := range []string{
		"READONLY You can't write against a read only replica.",
		"MASTERDOWN Link with MASTER is down and replica-serve-stale-data is set to 'no'.",
	} {
		srv := newRefusingRedis(t, reply)
		client, err := NewClient(Config{Address: srv.addr(), Timeout: time.Second})
		if err != nil {
			t.Fatalf("NewClient: %v", err)
		}
		ctx := context.Background()
		for i := 0; i < 3; i++ {
			_ = client.Do(func(rdb redis.UniversalClient) error { return rdb.Set(ctx, "k", "v", 0).Err() })
		}
		if client.Available() {
			t.Errorf("%q replies did not open the circuit breaker", strings.Fields(reply)[0])
		}
		if _, err := NewKeyRevocationBroadcaster(client).CheckKeyRevocation(ctx, validRevocationTestHash); err == nil {
			t.Errorf("%q: revocation read did not fail closed", strings.Fields(reply)[0])
		}
		client.Close()
	}
}
