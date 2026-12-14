package server

import (
	"log/slog"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	redisserver "github.com/alicebob/miniredis/v2/server"
	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
)

// Hold all replies, including to new sockets. While the quota Redis is hung,
// requests are answered promptly and refused as retryable (503 with
// Retry-After): never held until it answers, never admitted unchecked.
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
	done := make(chan *httptest.ResponseRecorder, n)
	for i := 0; i < n; i++ {
		go func() { done <- authPost(s, body) }()
	}
	deadline := time.After(time.Second)
	for i := 0; i < n; i++ {
		select {
		case rec := <-done:
			if rec.Code != http.StatusServiceUnavailable || rec.Header().Get("Retry-After") != "1" {
				t.Fatalf("status %d, Retry-After %q; want 503 with Retry-After 1", rec.Code, rec.Header().Get("Retry-After"))
			}
		case <-deadline:
			t.Fatalf("only %d/%d answered within 1s while Redis was hung", i, n)
		}
	}
	if got := s.IngestStats().Rejected["http/quota_unavailable/503"]; got != n {
		t.Fatalf("quota-unavailable refusals counted %d, want %d", got, n)
	}
	if got := attempts.Load(); got < 1 || got > n {
		t.Fatalf("%d blocked socket commands for %d requests", got, n)
	}
}
