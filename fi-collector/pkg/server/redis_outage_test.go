package server

import (
	"log/slog"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	redisserver "github.com/alicebob/miniredis/v2/server"
	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
)

// Hold all replies, including to new sockets. Quota must fail open while the
// dependency is still hung, not after a successful retry or a TCP refusal.
func TestAuthenticatedIngestWithHungQuotaRedis(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := auth.NewRedisClient(mr.Addr(), "")
	defer rdb.Close()
	if !rdb.Options().ContextTimeoutEnabled {
		t.Fatal("Redis client must enable context timeouts")
	}
	quota := auth.NewMetering(rdb, nil, slog.Default())
	a := realTestAuth(t, &ingestResolver{}, time.Minute)
	s := New(Config{}, nil, a, NoopUsageEmitter{}, quota)
	body := authenticatedBody(t, "outage")
	if rec := authPost(s, body); rec.Code != 200 {
		t.Fatal(rec.Code)
	}
	release := make(chan struct{})
	defer close(release)
	var attempts atomic.Int64
	mr.Server().SetPreHook(func(_ *redisserver.Peer, _ string, _ ...string) bool { attempts.Add(1); <-release; return false })
	const n = 20
	done := make(chan int, n)
	for i := 0; i < n; i++ {
		go func() { done <- authPost(s, body).Code }()
	}
	deadline := time.After(time.Second)
	for i := 0; i < n; i++ {
		select {
		case status := <-done:
			if status != 200 {
				t.Fatalf("status %d", status)
			}
		case <-deadline:
			t.Fatalf("only %d/%d acknowledged within 1s while Redis was hung", i, n)
		}
	}
	if got := attempts.Load(); got < 1 || got > n {
		t.Fatalf("%d blocked socket commands for %d requests", got, n)
	}
}
