package server

import (
	"bytes"
	"context"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"
)

// Tests for how refusals are answered and counted (ingest.go).

type denyAll struct{}

func (denyAll) CheckUsage(context.Context, string, string, int64) auth.CheckResult {
	return auth.CheckResult{Allowed: false, Reason: "monthly tracing events used up"}
}

// A quota refusal is counted before reading the body: HTTP 429 without
// Retry-After, gRPC RESOURCE_EXHAUSTED without RetryInfo. No short retry is promised.
func TestQuotaRefusalIsCountedWithoutShortRetryHint(t *testing.T) {
	result := &auth.ResolveResult{OrgID: "org"}
	t.Run("http", func(t *testing.T) {
		s := New(Config{}, nil, nil, nil, denyAll{})
		req := httptest.NewRequest(http.MethodPost, "/v1/traces", bytes.NewReader(emptySpans(t, 1)))
		req.Header.Set("Content-Type", "application/x-protobuf")
		req = req.WithContext(auth.WithResolvedContext(req.Context(), result, "ck"))
		rec := httptest.NewRecorder()
		s.handleHTTPTraces(rec, req)
		if rec.Code != http.StatusTooManyRequests || rec.Header().Get("Retry-After") != "" {
			t.Errorf("status %d, Retry-After %q; want 429 without Retry-After", rec.Code, rec.Header().Get("Retry-After"))
		}
		if got := s.IngestStats().Rejected["http/quota/429"]; got != 1 {
			t.Errorf("quota refusals counted %d, want 1", got)
		}
		if p := s.wire.peak.Load(); p != 0 {
			t.Errorf("leased %d wire bytes for a refused request", p)
		}
	})
	t.Run("grpc", func(t *testing.T) {
		s, conn, _ := startGRPCServer(t, Config{}, func(s *Server) {
			s.metering = denyAll{}
			s.grpcAuth = func(ctx context.Context) (context.Context, error) {
				return auth.WithResolvedContext(ctx, result, "ck"), nil
			}
		})
		err := exportRaw(conn, context.Background(), emptySpans(t, 1))
		if status.Code(err) != codes.ResourceExhausted || len(status.Convert(err).Details()) != 0 {
			t.Errorf("Export over quota: %v, want RESOURCE_EXHAUSTED", err)
		}
		if got := s.IngestStats().Rejected["grpc/quota/ResourceExhausted"]; got != 1 {
			t.Errorf("quota refusals counted %d, want 1", got)
		}
	})
}

// quotaDown is a quota backend that cannot answer.
type quotaDown struct{}

func (quotaDown) CheckUsage(context.Context, string, string, int64) auth.CheckResult {
	return auth.CheckResult{Unavailable: true, ErrorCode: "QUOTA_UNAVAILABLE",
		Reason: "dial tcp 10.0.0.1:6379: connect: connection refused"}
}

// A quota check the quota backend cannot answer refuses the request before
// its body is read, as retryable: HTTP 503 with Retry-After, gRPC UNAVAILABLE.
// It is not counted as over quota, and the client gets a fixed message, not
// the check's detail.
func TestQuotaUnavailableRefusalIsRetryable(t *testing.T) {
	result := &auth.ResolveResult{OrgID: "org"}
	t.Run("http", func(t *testing.T) {
		s := New(Config{}, nil, nil, nil, quotaDown{})
		req := httptest.NewRequest(http.MethodPost, "/v1/traces", bytes.NewReader(emptySpans(t, 1)))
		req.Header.Set("Content-Type", "application/x-protobuf")
		req = req.WithContext(auth.WithResolvedContext(req.Context(), result, "ck"))
		rec := httptest.NewRecorder()
		s.handleHTTPTraces(rec, req)
		if rec.Code != http.StatusServiceUnavailable || rec.Header().Get("Retry-After") != "1" {
			t.Errorf("status %d, Retry-After %q; want 503 with Retry-After 1", rec.Code, rec.Header().Get("Retry-After"))
		}
		if body := rec.Body.String(); !strings.Contains(body, rejectQuotaUnavailable.msg) || strings.Contains(body, "10.0.0.1") {
			t.Errorf("body %q, want only the fixed message", body)
		}
		stats := s.IngestStats().Rejected
		if stats["http/quota_unavailable/503"] != 1 || stats["http/quota/429"] != 0 {
			t.Errorf("refusals %v, want one http/quota_unavailable/503", stats)
		}
		if p := s.wire.peak.Load(); p != 0 {
			t.Errorf("leased %d wire bytes for a refused request", p)
		}
	})
	t.Run("grpc", func(t *testing.T) {
		s, conn, _ := startGRPCServer(t, Config{}, func(s *Server) {
			s.metering = quotaDown{}
			s.grpcAuth = func(ctx context.Context) (context.Context, error) {
				return auth.WithResolvedContext(ctx, result, "ck"), nil
			}
		})
		err := exportRaw(conn, context.Background(), emptySpans(t, 1))
		if status.Code(err) != codes.Unavailable {
			t.Errorf("Export with the quota backend down: %v, want UNAVAILABLE", err)
		}
		if msg := status.Convert(err).Message(); msg != rejectQuotaUnavailable.msg {
			t.Errorf("message %q, want %q", msg, rejectQuotaUnavailable.msg)
		}
		stats := s.IngestStats().Rejected
		if stats["grpc/quota_unavailable/Unavailable"] != 1 || stats["grpc/quota/ResourceExhausted"] != 0 {
			t.Errorf("refusals %v, want one grpc/quota_unavailable/Unavailable", stats)
		}
	})
}

// The OTLP/HTTP auth middleware's 401s are counted with the other refusals.
func TestOTLPHTTPAuthRefusalsAreCounted(t *testing.T) {
	pg := "postgres://u:p@127.0.0.1:1/x?connect_timeout=1"
	authn, err := auth.New(context.Background(), auth.Config{PGWrite: pg, PGRead: pg}, nil, slog.Default())
	if err != nil || authn == nil {
		t.Fatalf("auth.New: %v", err)
	}
	s := New(Config{}, nil, authn, nil, nil)
	h := s.countAuthRefusals(authn.HTTPMiddleware(http.HandlerFunc(s.handleHTTPTraces)))
	req := httptest.NewRequest(http.MethodPost, "/v1/traces", bytes.NewReader(emptySpans(t, 1)))
	req.Header.Set("Content-Type", "application/x-protobuf")
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("status %d, want 401", rec.Code)
	}
	if got := s.IngestStats().Rejected["http/auth/401"]; got != 1 {
		t.Errorf("auth refusals counted %d, want 1 (%v)", got, s.IngestStats().Rejected)
	}
}

// A gRPC call with no credentials is refused by the tap handle, counted, and
// logged (sampled).
func TestGRPCNoCredentialsRefusalIsLogged(t *testing.T) {
	var logs bytes.Buffer
	var mu syncWriter
	mu.w = &logs
	s, conn, _ := startGRPCServer(t, Config{}, func(s *Server) {
		s.requireCreds = true
		s.log = slog.New(slog.NewTextHandler(&mu, nil))
	})
	for i := 0; i < 3; i++ {
		if err := exportRaw(conn, context.Background(), emptySpans(t, 1)); status.Code(err) != codes.Unauthenticated {
			t.Fatalf("Export without keys: %v, want UNAUTHENTICATED", err)
		}
	}
	if got := s.IngestStats().Rejected["grpc/no_credentials/Unauthenticated"]; got != 3 {
		t.Errorf("counted %d, want 3", got)
	}
	deadline := time.Now().Add(time.Second)
	for !bytes.Contains(mu.bytes(), []byte("reason=no_credentials")) && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	if n := bytes.Count(mu.bytes(), []byte("reason=no_credentials")); n != 1 {
		t.Errorf("logged %d lines for 3 refusals within a second, want 1 (sampled)", n)
	}
}

// The tap handle's refusal for missing credentials also reaches the auth
// refusal counters /metrics reads, because the interceptor never sees the
// call. Its sampled line carries the presented key's fingerprint and whether
// a project header was sent, never their values.
func TestGRPCNoCredentialsRefusalCountsAuthRefusal(t *testing.T) {
	var logs bytes.Buffer
	var mu syncWriter
	mu.w = &logs
	authn := &auth.Authenticator{}
	s, conn, _ := startGRPCServer(t, Config{}, func(s *Server) {
		s.requireCreds = true
		s.auth = authn
		s.log = slog.New(slog.NewTextHandler(&mu, nil))
	})
	const apiKey, project = "synthetic-api-key-only", "synthetic-project"
	ctx := metadata.AppendToOutgoingContext(context.Background(), "x-api-key", apiKey, "x-project-name", project)
	for i := 0; i < 2; i++ {
		if code := status.Code(exportRaw(conn, ctx, emptySpans(t, 1))); code != codes.Unauthenticated {
			t.Fatalf("Export without a secret: %v, want UNAUTHENTICATED", code)
		}
	}
	snap := authn.AuthSnapshot()
	if snap.GRPC.MissingCredentials != 2 || snap.GRPC.InvalidKey != 0 || snap.HTTP != (auth.RefusalCounts{}) {
		t.Errorf("auth refusals = %+v, want 2 gRPC missing credentials", snap)
	}
	if got := s.IngestStats().Rejected["grpc/no_credentials/Unauthenticated"]; got != 2 {
		t.Errorf("counted %d, want 2", got)
	}
	deadline := time.Now().Add(time.Second)
	for !bytes.Contains(mu.bytes(), []byte("reason=no_credentials")) && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	line := string(mu.bytes())
	if !strings.Contains(line, "key_fp="+auth.KeyFingerprint(apiKey)) {
		t.Error("missing or incorrect key_fp")
	}
	if !strings.Contains(line, "has_project_header=true") {
		t.Error("missing or incorrect has_project_header")
	}
	for field, marker := range map[string]string{"api_key": apiKey, "project": project, "user_agent": "user_agent="} {
		if strings.Contains(line, marker) {
			t.Errorf("log exposes %s", field)
		}
	}
}

// syncWriter is an io.Writer safe for concurrent log lines.
type syncWriter struct {
	mu sync.Mutex
	w  *bytes.Buffer
}

func (s *syncWriter) Write(p []byte) (int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.w.Write(p)
}

func (s *syncWriter) bytes() []byte {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]byte(nil), s.w.Bytes()...)
}
