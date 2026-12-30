package server

import (
	"bytes"
	"context"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strconv"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"github.com/redis/go-redis/v9"
	"go.opentelemetry.io/collector/pdata/ptrace"
	"go.opentelemetry.io/collector/pdata/ptrace/ptraceotlp"
)

const reservationOrg = "org-reservation"

type reservationRig struct {
	mr      *miniredis.Miniredis
	rdb     *redis.Client
	s       *Server
	payload []byte
	size    int64
}

// newReservationRig is a server for a capped org with one request's payload
// and its size at admission. With events, usage events are on.
func newReservationRig(t *testing.T, events bool) *reservationRig {
	t.Helper()
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })
	_ = mr.Set("plan:"+reservationOrg, "free")
	_ = mr.Set("tracing_billing_mode:"+reservationOrg, "storage")
	var usage UsageEmitter = NoopUsageEmitter{}
	if events {
		usage = auth.NewUsageEmitter(rdb, nil, slog.Default(), 0)
	}
	r := &reservationRig{
		mr:      mr,
		rdb:     rdb,
		s:       New(Config{BatchMaxRows: 100, BatchMaxAge: time.Hour}, nil, nil, usage, auth.NewMetering(rdb, nil, slog.Default())),
		payload: tracesOfSize(t, "reservation", 256),
	}
	r.size = int64((&ptrace.ProtoMarshaler{}).TracesSize(r.traces(t)))
	return r
}

func (r *reservationRig) traces(t *testing.T) ptrace.Traces {
	t.Helper()
	req := ptraceotlp.NewExportRequest()
	if err := req.UnmarshalProto(r.payload); err != nil {
		t.Fatal(err)
	}
	return req.Traces()
}

func (r *reservationRig) context(parent context.Context) context.Context {
	return auth.WithResolvedContext(parent, &auth.ResolveResult{
		OrgID:       reservationOrg,
		WorkspaceID: "ws-1",
		Projects:    map[string]string{"default": "proj-1"},
	}, "ck")
}

func (r *reservationRig) counterKey() string {
	return auth.ObserveIngestKey(reservationOrg, time.Now().UTC())
}

// leave sets the byte counter so that room bytes of the allowance are left.
func (r *reservationRig) leave(room int64) {
	_ = r.mr.Set(r.counterKey(), strconv.FormatInt(1_000_000_000-room, 10))
}

func (r *reservationRig) reserved(t *testing.T) int64 {
	t.Helper()
	n, err := r.rdb.ZCard(context.Background(), "{"+r.counterKey()+"}:reserved").Result()
	if err != nil {
		t.Fatal(err)
	}
	return n
}

func (r *reservationRig) post() *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, "/v1/traces", bytes.NewReader(r.payload))
	req.Header.Set("Content-Type", "application/x-protobuf")
	req.Header.Set("X-Project-Name", "default")
	rec := httptest.NewRecorder()
	r.s.handleHTTPTraces(rec, req.WithContext(r.context(req.Context())))
	return rec
}

// Two requests in flight cannot both take the last of the allowance, and one
// that ends without usage gives its bytes back.
func TestInFlightRequestsShareTheByteAllowance(t *testing.T) {
	r := newReservationRig(t, true)
	r.leave(r.size + r.size/2)

	first, endFirst := ingestContext(r.context(context.Background()))
	if check, ok := r.s.checkIngestBytes(first, r.traces(t)); !ok || check.Unchecked {
		t.Fatalf("first request: %+v, want admitted", check)
	}
	second, endSecond := ingestContext(r.context(context.Background()))
	defer endSecond()
	if check, ok := r.s.checkIngestBytes(second, r.traces(t)); ok || check.ErrorCode != "FREE_TIER_LIMIT" {
		t.Fatalf("second request while the first is in flight: %+v, want refused", check)
	}
	if n := r.reserved(t); n != 1 {
		t.Fatalf("%d reservations, want the first request's", n)
	}

	endFirst()
	if n := r.reserved(t); n != 0 {
		t.Fatalf("%d reservations after the first request ended without usage", n)
	}
	if check, ok := r.s.checkIngestBytes(second, r.traces(t)); !ok || check.Unchecked {
		t.Fatalf("second request after the first ended: %+v, want admitted", check)
	}
}

// An accepted request's bytes are counted once and no longer reserved, in
// either billing mode.
func TestAcceptedRequestSettlesItsReservation(t *testing.T) {
	for _, mode := range []string{"storage", "events"} {
		t.Run(mode, func(t *testing.T) {
			r := newReservationRig(t, true)
			_ = r.mr.Set("tracing_billing_mode:"+reservationOrg, mode)
			if rec := r.post(); rec.Code != http.StatusOK {
				t.Fatalf("status %d (%s), want 200", rec.Code, rec.Body.String())
			}
			counted, err := r.rdb.Get(context.Background(), r.counterKey()).Int64()
			if err != nil || counted <= 0 {
				t.Fatalf("counted %d bytes, %v", counted, err)
			}
			if n := r.reserved(t); n != 0 {
				t.Fatalf("%d reservations left after the bytes were counted", n)
			}
		})
	}
}

// A request refused after admission leaves neither usage nor a reservation.
func TestRefusedRequestReleasesItsReservation(t *testing.T) {
	refused := func(t *testing.T, r *reservationRig, status int) {
		t.Helper()
		if rec := r.post(); rec.Code != status {
			t.Fatalf("status %d (%s), want %d", rec.Code, rec.Body.String(), status)
		}
		if n := r.reserved(t); n != 0 {
			t.Fatalf("%d reservations left by a refused request", n)
		}
		if r.mr.Exists(r.counterKey()) {
			t.Fatal("a refused request was counted")
		}
	}
	t.Run("shutting down", func(t *testing.T) {
		r := newReservationRig(t, true)
		r.s.admissionClosed = true
		refused(t, r, http.StatusServiceUnavailable)
	})
	t.Run("over the billed dimension's quota", func(t *testing.T) {
		r := newReservationRig(t, true)
		// One byte left: enough for the check before the body is read.
		_ = r.mr.Set(auth.MonthlyUsageKey(reservationOrg, "storage", time.Now().UTC()), strconv.FormatInt(50<<30-1, 10))
		refused(t, r, http.StatusTooManyRequests)
	})
}

// A drain's usage job settles the reservation of a request billed after its
// rows were stored.
func TestUsageJobSettlesReservation(t *testing.T) {
	r := newReservationRig(t, true)
	ctx, end := ingestContext(r.context(context.Background()))
	if check, ok := r.s.checkIngestBytes(ctx, r.traces(t)); !ok || check.Unchecked {
		t.Fatalf("got %+v, want admitted", check)
	}
	traces := r.traces(t)
	ids := distinctTraceIDs(traces)
	u := r.s.buildPendingUsage(ctx, traces, trajectoryResult{}.usage, ids, billingKeyFor(ctx, traces, ids))
	r.s.emitRequestUsage(ctx, traces, u.report, u)
	end()
	if n := r.reserved(t); n != 1 {
		t.Fatalf("%d reservations while the rows wait for a drain, want 1", n)
	}

	r.s.runUsageJob(usageJob{usages: []*pendingUsage{u}}, nil)
	if n := r.reserved(t); n != 0 {
		t.Fatalf("%d reservations left after the usage job", n)
	}
	if counted, err := r.rdb.Get(context.Background(), r.counterKey()).Int64(); err != nil || counted != r.size {
		t.Fatalf("counted %d bytes, %v; want %d", counted, err, r.size)
	}
}

// With usage events off nothing counts the bytes, so nothing is reserved.
func TestNoReservationWithoutUsageEvents(t *testing.T) {
	r := newReservationRig(t, false)
	r.leave(r.size + r.size/2)
	for i := range 2 {
		ctx, end := ingestContext(r.context(context.Background()))
		defer end()
		if check, ok := r.s.checkIngestBytes(ctx, r.traces(t)); !ok || check.Unchecked {
			t.Fatalf("request %d: %+v, want admitted", i, check)
		}
	}
	if n := r.reserved(t); n != 0 {
		t.Fatalf("%d reservations", n)
	}
}
