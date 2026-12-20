package server

import (
	"context"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	redisserver "github.com/alicebob/miniredis/v2/server"
	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

// Hold all replies, including to new sockets. While the quota Redis is hung,
// requests are answered promptly and admitted without the quota check (fail
// open, whatever the plan): never held until Redis answers, never refused.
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
	failedOpen := auth.QuotaChecksFailedOpen()
	release := make(chan struct{})
	defer close(release)
	var attempts atomic.Int64
	mr.Server().SetPreHook(func(_ *redisserver.Peer, _ string, _ ...string) bool { attempts.Add(1); <-release; return false })
	const n = 20
	done := make(chan *httptest.ResponseRecorder, n)
	for i := 0; i < n; i++ {
		go func() { done <- authPost(s, body) }()
	}
	deadline := time.After(2 * time.Second)
	for i := 0; i < n; i++ {
		select {
		case rec := <-done:
			if rec.Code != http.StatusOK {
				t.Fatalf("status %d (%s); want 200: a hung quota Redis must not refuse ingest", rec.Code, rec.Body.String())
			}
		case <-deadline:
			t.Fatalf("only %d/%d answered within 2s while Redis was hung", i, n)
		}
	}
	if got := s.IngestStats().Rejected["http/quota_unavailable/503"]; got != 0 {
		t.Fatalf("quota-unavailable refusals counted %d, want 0", got)
	}
	if got := auth.QuotaChecksFailedOpen() - failedOpen; got < n {
		t.Fatalf("fail-open quota checks counted %d, want at least %d", got, n)
	}
	if got := attempts.Load(); got < 1 {
		t.Fatalf("%d blocked socket commands for %d requests", got, n)
	}
}

// The quota Redis answers every command with an error. OTLP/HTTP and
// OTLP/gRPC ingest are both admitted (fail open) for a hard-cap org whose
// byte counter is already at the cap, and refused again once Redis answers.
func TestIngestFailsOpenWhileQuotaRedisErrors(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := auth.NewRedisClient(mr.Addr(), "")
	defer rdb.Close()
	mr.Set("plan:"+calOrg, "free")
	mr.Set("tracing_billing_mode:"+calOrg, "storage")
	mr.Set(auth.ObserveIngestKey(calOrg, time.Now().UTC()), "1000000000")
	quota := auth.NewMetering(rdb, nil, slog.Default())
	body := authenticatedBody(t, "fail-open")

	t.Run("http", func(t *testing.T) {
		defer mr.SetError("")
		s := New(Config{}, nil, realTestAuth(t, &ingestResolver{}, time.Minute), NoopUsageEmitter{}, quota)
		if rec := authPost(s, body); rec.Code != http.StatusTooManyRequests {
			t.Fatalf("at the cap with Redis up: status %d, want 429", rec.Code)
		}
		mr.SetError("ERR injected outage")
		before := auth.QuotaChecksFailedOpen()
		if rec := authPost(s, body); rec.Code != http.StatusOK {
			t.Fatalf("Redis erroring: status %d (%s), want 200 (fail open)", rec.Code, rec.Body.String())
		}
		if auth.QuotaChecksFailedOpen() == before {
			t.Fatal("fail-open counter did not move")
		}
		mr.SetError("")
		if rec := authPost(s, body); rec.Code != http.StatusTooManyRequests {
			t.Fatalf("Redis back: status %d, want 429 (cap enforced again)", rec.Code)
		}
	})
	t.Run("grpc", func(t *testing.T) {
		defer mr.SetError("")
		a := realTestAuth(t, &ingestResolver{}, time.Minute)
		_, conn, _ := startGRPCServer(t, Config{}, func(s *Server) { attachRealAuth(s, a); s.metering = quota; s.usage = NoopUsageEmitter{} })
		ctx, cancel := context.WithTimeout(withKeys(context.Background()), 10*time.Second)
		defer cancel()
		if err := exportRaw(conn, ctx, body); status.Code(err) != codes.ResourceExhausted {
			t.Fatalf("at the cap with Redis up: %v, want RESOURCE_EXHAUSTED", err)
		}
		mr.SetError("ERR injected outage")
		if err := exportRaw(conn, ctx, body); err != nil {
			t.Fatalf("Redis erroring: %v, want accepted (fail open)", err)
		}
		mr.SetError("")
		if err := exportRaw(conn, ctx, body); status.Code(err) != codes.ResourceExhausted {
			t.Fatalf("Redis back: %v, want RESOURCE_EXHAUSTED (cap enforced again)", err)
		}
	})
}
