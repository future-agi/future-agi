package server

import (
	"bytes"
	"context"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"github.com/redis/go-redis/v9"
	"go.opentelemetry.io/collector/pdata/ptrace/ptraceotlp"
)

func TestStorageModeIngestEnforcesStoragePauseAndQuotaEvenWithNoopEmitter(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	defer rdb.Close()

	m := auth.NewMetering(rdb, nil, slog.Default())
	// Explicitly pass NoopUsageEmitter{} (e.g. USAGE_EVENTS_ENABLED=false) to pin
	// that disabled usage emission never flips admission from storage to events mode.
	s := New(Config{BatchMaxRows: 100, BatchMaxAge: time.Hour}, nil, nil, NoopUsageEmitter{}, m)
	payload := tracesOfSize(t, "storage-quota", 256)
	period := time.Now().UTC().Format("2006-01")

	postTraces := func(orgID string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/v1/traces", bytes.NewReader(payload))
		req.Header.Set("Content-Type", "application/x-protobuf")
		req.Header.Set("X-Project-Name", "default")
		req = req.WithContext(auth.WithResolvedContext(req.Context(), &auth.ResolveResult{
			OrgID:       orgID,
			WorkspaceID: "ws-1",
			Projects:    map[string]string{"default": "proj-1"},
		}, "ck"))
		rec := httptest.NewRecorder()
		s.handleHTTPTraces(rec, req)
		return rec
	}

	t.Run("default_storage_mode_paused_on_storage_is_refused", func(t *testing.T) {
		mr.FlushAll()
		orgID := "org-storage-paused"
		_ = mr.Set("plan:"+orgID, "team")
		_ = mr.Set("pause:"+orgID+":storage", "1")

		rec := postTraces(orgID)
		if rec.Code != http.StatusTooManyRequests {
			t.Fatalf("HTTP status = %d, want 429 TooManyRequests (body=%s)", rec.Code, rec.Body.String())
		}

		// gRPC pre-check path must refuse with BUDGET_PAUSED on storage too.
		grpcCtx := auth.WithResolvedContext(context.Background(), &auth.ResolveResult{
			OrgID:       orgID,
			WorkspaceID: "ws-1",
			Projects:    map[string]string{"default": "proj-1"},
		}, "ck")
		check, ok := s.checkUsage(grpcCtx)
		if ok || check.ErrorCode != "BUDGET_PAUSED" || check.Dimension != "storage" {
			t.Fatalf("checkUsage must refuse paused storage org, got ok=%v check=%+v", ok, check)
		}
	})

	t.Run("payment_pause_refuses_http_with_402", func(t *testing.T) {
		mr.FlushAll()
		orgID := "org-payment-paused"
		_ = mr.Set("plan:"+orgID, "team")
		_ = mr.Set("pause:"+orgID+":payment", "2026-11")

		rec := postTraces(orgID)
		if rec.Code != http.StatusPaymentRequired {
			t.Fatalf("HTTP status = %d, want 402 PaymentRequired (body=%s)", rec.Code, rec.Body.String())
		}
	})

	t.Run("default_storage_mode_not_blocked_by_events_pause", func(t *testing.T) {
		mr.FlushAll()
		orgID := "org-storage-events-pause"
		_ = mr.Set("plan:"+orgID, "team")
		_ = mr.Set("pause:"+orgID+":tracing_events", "1")

		grpcCtx := auth.WithResolvedContext(context.Background(), &auth.ResolveResult{
			OrgID:       orgID,
			WorkspaceID: "ws-1",
			Projects:    map[string]string{"default": "proj-1"},
		}, "ck")
		if check, ok := s.checkUsage(grpcCtx); !ok || check.Dimension != "storage" {
			t.Fatalf("storage-mode org must not be blocked by tracing_events pause, got ok=%v check=%+v", ok, check)
		}
	})

	t.Run("storage_mode_free_tier_storage_limit_and_post_decode_batch_bytes", func(t *testing.T) {
		mr.FlushAll()
		orgID := "org-storage-free"
		_ = mr.Set("plan:"+orgID, "free")
		_ = mr.Set("tracing_billing_mode:"+orgID, "storage")
		storageAllowance := int64(50 * 1024 * 1024 * 1024)
		_ = mr.Set(fmt.Sprintf("usage:%s:storage:%s", orgID, period), fmt.Sprintf("%d", storageAllowance-10))

		grpcCtx := auth.WithResolvedContext(context.Background(), &auth.ResolveResult{
			OrgID:       orgID,
			WorkspaceID: "ws-1",
			Projects:    map[string]string{"default": "proj-1"},
		}, "ck")

		// Pre-body 1-byte check fits under 10 remaining bytes.
		if check, ok := s.checkUsage(grpcCtx); !ok {
			t.Fatalf("pre-body check with 10 bytes remaining should pass, got %+v", check)
		}

		// Post-decode check knows full payloadBytes (> 10 bytes) and refuses on storage.
		expReq := ptraceotlp.NewExportRequest()
		if err := expReq.UnmarshalProto(payload); err != nil {
			t.Fatal(err)
		}
		check, ok := s.checkIngestBytes(grpcCtx, expReq.Traces())
		if ok || check.ErrorCode != "FREE_TIER_LIMIT" || check.Dimension != "storage" {
			t.Fatalf("post-decode checkIngestBytes must refuse storage overage, got ok=%v check=%+v", ok, check)
		}

		// Once at exact allowance, pre-body check refuses immediately with HTTP 429.
		_ = mr.Set(fmt.Sprintf("usage:%s:storage:%s", orgID, period), fmt.Sprintf("%d", storageAllowance))
		rec := postTraces(orgID)
		if rec.Code != http.StatusTooManyRequests {
			t.Fatalf("HTTP status at storage cap = %d, want 429 TooManyRequests", rec.Code)
		}
	})

	t.Run("events_mode_checks_tracing_events_dimension", func(t *testing.T) {
		mr.FlushAll()
		orgID := "org-events-mode"
		_ = mr.Set("plan:"+orgID, "free")
		_ = mr.Set("tracing_billing_mode:"+orgID, "events")
		_ = mr.Set("pause:"+orgID+":storage", "1")
		_ = mr.Set(fmt.Sprintf("usage:%s:tracing_events:%s", orgID, period), "50000")

		grpcCtx := auth.WithResolvedContext(context.Background(), &auth.ResolveResult{
			OrgID:       orgID,
			WorkspaceID: "ws-1",
			Projects:    map[string]string{"default": "proj-1"},
		}, "ck")
		check, ok := s.checkUsage(grpcCtx)
		if ok || check.ErrorCode != "FREE_TIER_LIMIT" || check.Dimension != "tracing_events" {
			t.Fatalf("events-mode org at 50k cap must refuse on tracing_events, got ok=%v check=%+v", ok, check)
		}
	})
}
