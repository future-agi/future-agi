package server

import (
	"bytes"
	"context"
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

func TestOTLPHTTPByteCapEnforcedForDeveloperOrg(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	defer rdb.Close()

	orgID := "org-http-bytecap"
	_ = mr.Set("plan:"+orgID, "free")
	_ = mr.Set(auth.ObserveIngestKey(orgID, time.Now().UTC()), "999999900")

	m := auth.NewMetering(rdb, nil, slog.Default())
	s := New(Config{BatchMaxRows: 100, BatchMaxAge: time.Hour}, nil, nil, nil, m)

	payload := tracesOfSize(t, "bytecap", 256)
	if len(payload) <= 100 {
		t.Fatalf("expected OTLP payload > 100 bytes, got %d", len(payload))
	}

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
	if rec.Code != http.StatusTooManyRequests {
		t.Fatalf("HTTP status = %d, want 429 TooManyRequests (body=%s)", rec.Code, rec.Body.String())
	}

	// Verify gRPC decoded path also enforces the same Developer byte cap.
	expReq := ptraceotlp.NewExportRequest()
	if err := expReq.UnmarshalProto(payload); err != nil {
		t.Fatal(err)
	}
	grpcCtx := auth.WithResolvedContext(context.Background(), &auth.ResolveResult{
		OrgID:       orgID,
		WorkspaceID: "ws-1",
		Projects:    map[string]string{"default": "proj-1"},
	}, "ck")
	if check, ok := s.checkIngestBytes(grpcCtx, expReq.Traces()); ok || check.ErrorCode != "FREE_TIER_LIMIT" {
		t.Fatalf("checkIngestBytes must refuse over-cap traces, got ok=%v check=%+v", ok, check)
	}
}
