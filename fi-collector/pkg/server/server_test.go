package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	chexp "github.com/future-agi/future-agi/fi-collector/exporter/clickhouse25exporter"
	"github.com/future-agi/future-agi/fi-collector/pkg/chwriter"
	"github.com/future-agi/future-agi/fi-collector/pkg/observedcatalog"
	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
	"go.opentelemetry.io/collector/pdata/ptrace/ptraceotlp"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/status"
)

// Spin up the server, point it at an httptest CH, fire one OTLP request,
// confirm the resulting CH HTTP POST contains the converted row.
func TestServerEnd2End(t *testing.T) {
	var seen int32
	var seenBody string
	var seenMu sync.Mutex
	chSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		b := make([]byte, 1<<14)
		n, _ := r.Body.Read(b)
		// Scope to the `spans` insert so the span-contract checks stay exact; the
		// `traces` insert has its own test (TestServerEnd2End_WritesTraceRow).
		if insertTable(r) == "spans" {
			atomic.AddInt32(&seen, 1)
			seenMu.Lock()
			seenBody = string(b[:n])
			seenMu.Unlock()
		}
		w.WriteHeader(200)
	}))
	defer chSrv.Close()

	w, _ := chwriter.New(chwriter.Config{
		URL:            chSrv.URL,
		Database:       "default",
		Table:          "spans",
		MaxRetries:     1,
		InitialBackoff: time.Millisecond,
		MaxBackoff:     time.Millisecond,
		RequestTimeout: 2 * time.Second,
		DeadLetterFile: t.TempDir() + "/dl.jsonl",
	})

	s := New(Config{GRPCAddr: "127.0.0.1:0", BatchMaxRows: 1, BatchMaxAge: 50 * time.Millisecond}, w, nil, nil, nil)
	s.cfg.HTTPAddr = "" // Test only gRPC; never bind the production HTTP port.
	addr := testTCPAddr(t)
	s.cfg.GRPCAddr = addr

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go func() { _ = s.Run(ctx) }()
	// Wait for listener to be ready.
	if !waitPort(addr, 2*time.Second) {
		t.Fatalf("server didn't listen on %s", addr)
	}

	conn, err := grpc.NewClient(addr, grpc.WithTransportCredentials(insecure.NewCredentials()))
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	client := ptraceotlp.NewGRPCClient(conn)

	traces := ptrace.NewTraces()
	rs := traces.ResourceSpans().AppendEmpty()
	rs.Resource().Attributes().PutStr("fi.project_id", "33333333-3333-4333-8333-333333333333")
	sp := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	sp.SetName("e2e-test-span")
	sp.SetTraceID([16]byte{0xaa})
	sp.SetSpanID([8]byte{0xbb})
	sp.SetStartTimestamp(pcommon.NewTimestampFromTime(time.Now()))
	sp.SetEndTimestamp(pcommon.NewTimestampFromTime(time.Now().Add(50 * time.Millisecond)))

	req := ptraceotlp.NewExportRequestFromTraces(traces)
	if _, err := client.Export(context.Background(), req); err != nil {
		t.Fatalf("OTLP Export: %v", err)
	}

	// Wait up to 1 s for the batcher to flush.
	deadline := time.Now().Add(time.Second)
	for time.Now().Before(deadline) && atomic.LoadInt32(&seen) == 0 {
		time.Sleep(10 * time.Millisecond)
	}
	if atomic.LoadInt32(&seen) != 1 {
		t.Fatalf("CH not POST'd; seen=%d", seen)
	}
	seenMu.Lock()
	body := seenBody
	seenMu.Unlock()
	if !strings.Contains(body, "e2e-test-span") {
		t.Errorf("CH body missing span name: %q", body)
	}
	if !strings.Contains(seenBody, "33333333-3333-4333-8333-333333333333") {
		t.Errorf("CH body missing project_id: %q", seenBody)
	}
}

// insertTable extracts the target table from a CH HTTP insert request's
// `query=INSERT INTO <table> ...` param, so a stub CH can distinguish the `spans`
// insert from the curated / `traces` inserts.
func insertTable(r *http.Request) string {
	q := r.URL.Query().Get("query")
	for _, tbl := range []string{"spans", "traces", "end_users", "trace_sessions"} {
		if strings.Contains(q, "INTO "+tbl+" ") {
			return tbl
		}
	}
	return ""
}

type propertyCatalogWriterStub struct {
	rows  []observedcatalog.ScopedSpan
	calls int
	err   error
}

func (s *propertyCatalogWriterStub) EnqueueCanonicalSpans(rows []observedcatalog.ScopedSpan) error {
	s.calls++
	s.rows = append(s.rows, rows...)
	return s.err
}

func newSpanTestWriter(t *testing.T, url, deadLetterFile string) *chwriter.Writer {
	t.Helper()
	writer, err := chwriter.New(chwriter.Config{
		URL:            url,
		Database:       "default",
		Table:          "spans",
		MaxRetries:     1,
		InitialBackoff: time.Millisecond,
		MaxBackoff:     time.Millisecond,
		RequestTimeout: time.Second,
		DeadLetterFile: deadLetterFile,
	})
	if err != nil {
		t.Fatal(err)
	}
	return writer
}

func TestPropertyCatalogSidecarIsDefaultOffAndNeverChangesCanonicalSpanBytes(t *testing.T) {
	var spanBody string
	chServer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		if insertTable(r) == "spans" {
			spanBody = string(body)
		}
		w.WriteHeader(http.StatusOK)
	}))
	defer chServer.Close()

	writer := newSpanTestWriter(t, chServer.URL, t.TempDir()+"/spans.jsonl")
	without := New(Config{}, writer, nil, nil, nil)
	if without.propertyCatalog != nil {
		t.Fatal("unified property catalog must be nil unless explicitly installed")
	}
	row := map[string]any{
		"id": "span-1", "org_id": "11111111-1111-4111-8111-111111111111",
		"project_id":     "33333333-3333-4333-8333-333333333333",
		"resource_attrs": map[string]any{"existing": "unchanged", "fi.org_id": "11111111-1111-4111-8111-111111111111"},
	}
	var expected bytes.Buffer
	encoder := json.NewEncoder(&expected)
	encoder.SetEscapeHTML(false)
	if err := encoder.Encode(row); err != nil {
		t.Fatal(err)
	}
	without.enqueue([]map[string]any{row}, nil)
	without.drainNow(context.Background())
	if spanBody != expected.String() || strings.Contains(spanBody, "fi.workspace_id") {
		t.Fatalf("disabled path changed canonical bytes: got=%q want=%q", spanBody, expected.String())
	}

	stub := &propertyCatalogWriterStub{}
	with := New(Config{}, writer, nil, nil, nil, WithPropertyCatalogWriter(stub))
	with.enqueueScoped(
		[]map[string]any{row}, nil,
		"11111111-1111-4111-8111-111111111111",
		"22222222-2222-4222-8222-222222222222",
		map[string]struct{}{"33333333-3333-4333-8333-333333333333": {}},
	)
	with.drainNow(context.Background())
	if spanBody != expected.String() || strings.Contains(spanBody, "fi.workspace_id") {
		t.Fatalf("enabled sidecar changed canonical bytes: got=%q want=%q", spanBody, expected.String())
	}
	if stub.calls != 1 || len(stub.rows) != 1 ||
		stub.rows[0].WorkspaceID != "22222222-2222-4222-8222-222222222222" ||
		stub.rows[0].Row["id"] != "span-1" {
		t.Fatalf("property sidecar=%+v calls=%d", stub.rows, stub.calls)
	}
}

func TestPropertyCatalogRunsOnlyAfterSpanSuccessAndCannotChangeSpanHealth(t *testing.T) {
	statusCode := http.StatusBadRequest
	chServer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.WriteHeader(statusCode)
	}))
	defer chServer.Close()

	writer := newSpanTestWriter(t, chServer.URL, t.TempDir()+"/spans.jsonl")
	stub := &propertyCatalogWriterStub{err: errors.New("catalog queue unavailable")}
	var logs bytes.Buffer
	server := New(
		Config{}, writer, nil, nil, nil,
		WithLogger(slog.New(slog.NewTextHandler(&logs, nil))),
		WithPropertyCatalogWriter(stub),
	)
	enqueue := func(id string) {
		server.enqueueScoped(
			[]map[string]any{{"id": id}}, nil,
			"11111111-1111-4111-8111-111111111111",
			"22222222-2222-4222-8222-222222222222",
			map[string]struct{}{"": {}},
		)
		server.drainNow(context.Background())
	}
	enqueue("dead-lettered")
	if stub.calls != 0 {
		t.Fatal("dead-lettered canonical span reached property catalog")
	}
	statusCode = http.StatusOK
	enqueue("committed")
	stats := writer.Snapshot()
	if stub.calls != 1 || stats.BatchesInserted != 1 || stats.BatchesFailed != 1 ||
		stats.RowsDeadLettered != 1 || !strings.Contains(logs.String(), "observed catalog enqueue failed") {
		t.Fatalf("calls=%d stats=%+v logs=%q", stub.calls, stats, logs.String())
	}
}

func TestPropertyCatalogSidecarMarksForeignWorkspaceProjectAsDurableGapInput(t *testing.T) {
	var spanBody string
	chServer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		if insertTable(r) == "spans" {
			spanBody = string(body)
		}
		w.WriteHeader(http.StatusOK)
	}))
	defer chServer.Close()
	writer := newSpanTestWriter(t, chServer.URL, t.TempDir()+"/spans.jsonl")
	stub := &propertyCatalogWriterStub{}
	server := New(Config{}, writer, nil, nil, nil, WithPropertyCatalogWriter(stub))
	row := map[string]any{
		"id": "span-foreign", "org_id": "11111111-1111-4111-8111-111111111111",
		"project_id": "33333333-3333-4333-8333-333333333333",
	}
	server.enqueueScoped(
		[]map[string]any{row}, nil,
		"11111111-1111-4111-8111-111111111111",
		"22222222-2222-4222-8222-222222222222",
		map[string]struct{}{"66666666-6666-4666-8666-666666666666": {}},
	)
	server.drainNow(context.Background())
	if stub.calls != 1 || len(stub.rows) != 1 || stub.rows[0].ScopeError != "project_workspace_mismatch" {
		t.Fatalf("foreign workspace project sidecar=%+v calls=%d", stub.rows, stub.calls)
	}
	if !strings.Contains(spanBody, `"project_id":"33333333-3333-4333-8333-333333333333"`) ||
		strings.Contains(spanBody, "ScopeError") || strings.Contains(spanBody, "scope_error") {
		t.Fatalf("canonical span was changed by sidecar proof: %q", spanBody)
	}
}

// TestServerEnd2End_WritesTraceRow: an OTLP root span through the real converter
// + curatedwriter must produce a `traces` insert (so trace_dict resolves the
// trace's project_id / name for evals & annotations) in addition to the spans one.
func TestServerEnd2End_WritesTraceRow(t *testing.T) {
	var traceBody string
	var traceSeen int32
	var mu sync.Mutex
	chSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		b := make([]byte, 1<<14)
		n, _ := r.Body.Read(b)
		if insertTable(r) == "traces" {
			atomic.AddInt32(&traceSeen, 1)
			mu.Lock()
			traceBody = string(b[:n])
			mu.Unlock()
		}
		w.WriteHeader(200)
	}))
	defer chSrv.Close()

	w, _ := chwriter.New(chwriter.Config{
		URL:            chSrv.URL,
		Database:       "default",
		Table:          "spans",
		MaxRetries:     1,
		InitialBackoff: time.Millisecond,
		MaxBackoff:     time.Millisecond,
		RequestTimeout: 2 * time.Second,
		DeadLetterFile: t.TempDir() + "/dl.jsonl",
	})

	// curatedwriter over the SAME chwriter (as production: server.New wires it).
	addr := testTCPAddr(t)
	s := New(Config{GRPCAddr: addr, BatchMaxRows: 1, BatchMaxAge: 50 * time.Millisecond}, w, nil, nil, nil)
	s.cfg.HTTPAddr = "" // Test only gRPC; never bind the production HTTP port.
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go func() { _ = s.Run(ctx) }()
	if !waitPort(addr, 2*time.Second) {
		t.Fatal("server didn't listen")
	}

	conn, err := grpc.NewClient(addr, grpc.WithTransportCredentials(insecure.NewCredentials()))
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()

	traces := makeTraces("agent.run", "77777777-7777-4777-8777-777777777777") // root span (no parent)
	req := ptraceotlp.NewExportRequestFromTraces(traces)
	if _, err := ptraceotlp.NewGRPCClient(conn).Export(context.Background(), req); err != nil {
		t.Fatalf("Export: %v", err)
	}

	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) && atomic.LoadInt32(&traceSeen) == 0 {
		time.Sleep(10 * time.Millisecond)
	}
	if atomic.LoadInt32(&traceSeen) != 1 {
		t.Fatalf("expected exactly 1 traces insert, got %d", traceSeen)
	}
	mu.Lock()
	body := traceBody
	mu.Unlock()
	if !strings.Contains(body, "77777777-7777-4777-8777-777777777777") {
		t.Errorf("traces row missing project_id: %q", body)
	}
	if !strings.Contains(body, "agent.run") {
		t.Errorf("traces row missing root-span-derived name: %q", body)
	}
}

// startServerWithHTTP boots the server with both gRPC and HTTP receivers,
// pointed at a stub CH httptest server, and returns the HTTP receiver addr
// + a cancel func. Shared by the OTLP/HTTP tests below so each test only
// declares the per-case body + media type + assertion.
func startServerWithHTTP(t *testing.T) (httpAddr, grpcAddr string, sawCH func() (int32, string), cancel func()) {
	t.Helper()
	var seen int32
	var seenBody string
	var seenMu sync.Mutex
	chSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		b := make([]byte, 1<<14)
		n, _ := r.Body.Read(b)
		// Scope to the pinned `spans` insert; the root-span `traces` insert is
		// covered separately (TestServerEnd2End_WritesTraceRow).
		if insertTable(r) == "spans" {
			atomic.AddInt32(&seen, 1)
			seenMu.Lock()
			seenBody = string(b[:n])
			seenMu.Unlock()
		}
		w.WriteHeader(200)
	}))

	w, err := chwriter.New(chwriter.Config{
		URL:            chSrv.URL,
		Database:       "default",
		Table:          "spans",
		MaxRetries:     1,
		InitialBackoff: time.Millisecond,
		MaxBackoff:     time.Millisecond,
		RequestTimeout: 2 * time.Second,
		DeadLetterFile: t.TempDir() + "/dl.jsonl",
	})
	if err != nil {
		t.Fatalf("chwriter.New: %v", err)
	}

	s := New(Config{
		GRPCAddr:     "127.0.0.1:0",
		HTTPAddr:     "127.0.0.1:0",
		BatchMaxRows: 1,
		BatchMaxAge:  50 * time.Millisecond,
	}, w, nil, nil, nil)

	ctx, cancelFn := context.WithCancel(context.Background())
	t.Cleanup(cancelFn) // also stops the server when it never becomes ready
	httpAddr, grpcAddr, done := runUntilReady(t, ctx, s)
	t.Cleanup(func() {
		cancelFn()
		<-done
	})

	return httpAddr, grpcAddr, func() (int32, string) {
			seenMu.Lock()
			b := seenBody
			seenMu.Unlock()
			return atomic.LoadInt32(&seen), b
		},
		func() {
			cancelFn()
			chSrv.Close()
		}
}

// makeTraces builds a minimal one-span Traces with stable identity. Used by
// the HTTP tests below so each can focus on the wire-layer concern.
func makeTraces(name, projectID string) ptrace.Traces {
	traces := ptrace.NewTraces()
	rs := traces.ResourceSpans().AppendEmpty()
	rs.Resource().Attributes().PutStr("fi.project_id", projectID)
	sp := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	sp.SetName(name)
	sp.SetTraceID([16]byte{0xaa})
	sp.SetSpanID([8]byte{0xbb})
	sp.SetStartTimestamp(pcommon.NewTimestampFromTime(time.Now()))
	sp.SetEndTimestamp(pcommon.NewTimestampFromTime(time.Now().Add(50 * time.Millisecond)))
	return traces
}

// TestOTLPHTTPProtobuf — POST /v1/traces with application/x-protobuf is the
// default for every server-side OTel SDK using the OTLP/HTTP exporter.
// We verify: status 200, response body decodable as ExportTraceServiceResponse,
// CH stub received a write with the span name + project_id.
func TestOTLPHTTPProtobuf(t *testing.T) {
	httpAddr, _, sawCH, stop := startServerWithHTTP(t)
	defer stop()

	traces := makeTraces("http-proto-test-span", "44444444-4444-4444-8444-444444444444")
	req := ptraceotlp.NewExportRequestFromTraces(traces)
	pb, err := req.MarshalProto()
	if err != nil {
		t.Fatalf("MarshalProto: %v", err)
	}

	resp, err := http.Post(
		"http://"+httpAddr+"/v1/traces",
		"application/x-protobuf",
		bytes.NewReader(pb),
	)
	if err != nil {
		t.Fatalf("POST: %v", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		t.Fatalf("status %d (want 200)", resp.StatusCode)
	}
	if got := resp.Header.Get("Content-Type"); got != "application/x-protobuf" {
		t.Errorf("Content-Type = %q, want application/x-protobuf (spec requires "+
			"echoing the request media type)", got)
	}

	// Wait for the batcher to flush.
	deadline := time.Now().Add(time.Second)
	for time.Now().Before(deadline) {
		if n, _ := sawCH(); n > 0 {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}
	n, body := sawCH()
	if n != 1 {
		t.Fatalf("CH not POST'd; seen=%d", n)
	}
	if !strings.Contains(body, "http-proto-test-span") {
		t.Errorf("CH body missing span name: %q", body)
	}
	if !strings.Contains(body, "44444444-4444-4444-8444-444444444444") {
		t.Errorf("CH body missing project_id: %q", body)
	}
}

// TestOTLPHTTPJSON — browser SDKs and many lightweight clients use the JSON
// codec for OTLP/HTTP. We verify the JSON path (UnmarshalJSON in the
// handler, MarshalJSON in the response).
func TestOTLPHTTPJSON(t *testing.T) {
	httpAddr, _, sawCH, stop := startServerWithHTTP(t)
	defer stop()

	traces := makeTraces("http-json-test-span", "55555555-5555-4555-8555-555555555555")
	req := ptraceotlp.NewExportRequestFromTraces(traces)
	js, err := req.MarshalJSON()
	if err != nil {
		t.Fatalf("MarshalJSON: %v", err)
	}

	resp, err := http.Post(
		"http://"+httpAddr+"/v1/traces",
		"application/json",
		bytes.NewReader(js),
	)
	if err != nil {
		t.Fatalf("POST: %v", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		t.Fatalf("status %d (want 200)", resp.StatusCode)
	}
	if got := resp.Header.Get("Content-Type"); got != "application/json" {
		t.Errorf("Content-Type = %q, want application/json", got)
	}

	deadline := time.Now().Add(time.Second)
	for time.Now().Before(deadline) {
		if n, _ := sawCH(); n > 0 {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}
	n, body := sawCH()
	if n != 1 {
		t.Fatalf("CH not POST'd; seen=%d", n)
	}
	if !strings.Contains(body, "http-json-test-span") {
		t.Errorf("CH body missing span name: %q", body)
	}
}

// TestOTLPHTTPCharsetSuffix — spec doesn't ban a `;charset=` suffix on the
// content-type, and JSON clients commonly include it. We must tolerate it.
func TestOTLPHTTPCharsetSuffix(t *testing.T) {
	httpAddr, _, sawCH, stop := startServerWithHTTP(t)
	defer stop()

	traces := makeTraces("charset-suffix-span", "66666666-6666-4666-8666-666666666666")
	req := ptraceotlp.NewExportRequestFromTraces(traces)
	js, _ := req.MarshalJSON()

	httpReq, _ := http.NewRequest("POST", "http://"+httpAddr+"/v1/traces", bytes.NewReader(js))
	httpReq.Header.Set("Content-Type", "application/json; charset=utf-8")
	resp, err := http.DefaultClient.Do(httpReq)
	if err != nil {
		t.Fatalf("POST: %v", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		t.Fatalf("status %d (want 200), charset suffix should be tolerated", resp.StatusCode)
	}

	deadline := time.Now().Add(time.Second)
	for time.Now().Before(deadline) {
		if n, _ := sawCH(); n > 0 {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}
	if n, _ := sawCH(); n != 1 {
		t.Fatalf("CH not POST'd; seen=%d", n)
	}
}

// TestOTLPHTTPRejectsBadMethod — GET / PUT / etc. must be rejected with 405
// per the spec. The `Allow` header tells well-behaved clients they should retry
// as POST.
func TestOTLPHTTPRejectsBadMethod(t *testing.T) {
	httpAddr, _, _, stop := startServerWithHTTP(t)
	defer stop()

	resp, err := http.Get("http://" + httpAddr + "/v1/traces")
	if err != nil {
		t.Fatalf("GET: %v", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusMethodNotAllowed {
		t.Errorf("GET /v1/traces: status %d, want 405", resp.StatusCode)
	}
	if got := resp.Header.Get("Allow"); got != "POST" {
		t.Errorf("Allow header = %q, want POST", got)
	}
}

// TestOTLPHTTPRejectsBadContentType — anything other than the two OTLP
// media types must return 415 with an Accept header listing the supported
// types. Browser SDKs use this to negotiate.
func TestOTLPHTTPRejectsBadContentType(t *testing.T) {
	httpAddr, _, _, stop := startServerWithHTTP(t)
	defer stop()

	resp, err := http.Post(
		"http://"+httpAddr+"/v1/traces",
		"text/plain",
		strings.NewReader("not OTLP"),
	)
	if err != nil {
		t.Fatalf("POST: %v", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusUnsupportedMediaType {
		t.Errorf("status %d, want 415", resp.StatusCode)
	}
	// Spec recommends an Accept header listing the supported media types so
	// SDKs can pick. We list both.
	if got := resp.Header.Get("Accept"); !strings.Contains(got, "application/x-protobuf") ||
		!strings.Contains(got, "application/json") {
		t.Errorf("Accept header missing supported media types: %q", got)
	}
}

// stubPricer is the fixture pricer for the WithPricer wiring tests below.
// Mirrors chexp.Pricer (converter.go's Pricer interface) so it can be passed
// straight to WithPricer without an adapter. Guarded by a mutex since it's
// invoked from the server's request-handling goroutine while the test reads
// `calls`/`lastOrgID` from the test goroutine.
type stubPricer struct {
	mu        sync.Mutex
	calls     int
	lastOrgID string
	cost      float64
}

func (s *stubPricer) TokenCost(ctx context.Context, orgID, model string, p, c int32, projectID string) (float64, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.calls++
	s.lastOrgID = orgID
	return s.cost, true
}

func (s *stubPricer) OpenRouterTokenCost(ctx context.Context, orgID, model string, p, c int32, projectID string) (float64, bool) {
	return s.TokenCost(ctx, orgID, model, p, c, projectID)
}

func (s *stubPricer) snapshot() (calls int, lastOrgID string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.calls, s.lastOrgID
}

// TestNew_WithPricerOption pins the WithPricer wiring at the field level:
// every other test in this file constructs New(...) with NO options, so only
// the nil-pricer path (chexp.Pricer(nil), disabling token pricing) is
// otherwise exercised. This confirms the Option accumulator loop in New
// actually copies a non-nil WithPricer value onto Server.pricer — the same
// field the gRPC/HTTP handlers read for every ConvertWithIdentities call.
func TestNew_WithPricerOption(t *testing.T) {
	p := &stubPricer{cost: 1.23}
	s := New(Config{}, nil, nil, nil, nil, WithPricer(p))
	if s.pricer != chexp.Pricer(p) {
		t.Fatalf("s.pricer = %#v, want the stub pricer instance %#v", s.pricer, p)
	}
}

// TestPricerWiredThroughGRPCExport drives a real trace through the gRPC
// export path (New(..., WithPricer(stub))) with a span that carries
// model+tokens but NO cost attribute, and confirms: (1) the stub Pricer's
// TokenCost was invoked with the span's org, and (2) the row the server
// enqueues to CH carries the stub's cost value. This is the end-to-end pin
// for the pricer wiring finding — every other export test in this file
// constructs New() with no options and so only exercises the nil-pricer
// (token-pricing-disabled) path.
func TestPricerWiredThroughGRPCExport(t *testing.T) {
	var chBody string
	var chSeen int32
	var mu sync.Mutex
	chSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		b := make([]byte, 1<<14)
		n, _ := r.Body.Read(b)
		if insertTable(r) == "spans" {
			atomic.AddInt32(&chSeen, 1)
			mu.Lock()
			chBody = string(b[:n])
			mu.Unlock()
		}
		w.WriteHeader(200)
	}))
	defer chSrv.Close()

	w, err := chwriter.New(chwriter.Config{
		URL:            chSrv.URL,
		Database:       "default",
		Table:          "spans",
		MaxRetries:     1,
		InitialBackoff: time.Millisecond,
		MaxBackoff:     time.Millisecond,
		RequestTimeout: 2 * time.Second,
		DeadLetterFile: t.TempDir() + "/dl.jsonl",
	})
	if err != nil {
		t.Fatalf("chwriter.New: %v", err)
	}

	stub := &stubPricer{cost: 0.0099}
	addr := testTCPAddr(t)
	s := New(Config{GRPCAddr: addr, BatchMaxRows: 1, BatchMaxAge: 50 * time.Millisecond}, w, nil, nil, nil, WithPricer(stub))
	s.cfg.HTTPAddr = "" // Test only gRPC; never bind the production HTTP port.

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go func() { _ = s.Run(ctx) }()
	if !waitPort(addr, 2*time.Second) {
		t.Fatal("server didn't listen")
	}

	conn, err := grpc.NewClient(addr, grpc.WithTransportCredentials(insecure.NewCredentials()))
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()

	const orgID = "88888888-8888-4888-8888-888888888888"
	const projectID = "99999999-9999-4999-9999-999999999999"
	traces := ptrace.NewTraces()
	rs := traces.ResourceSpans().AppendEmpty()
	rs.Resource().Attributes().PutStr("fi.project_id", projectID)
	rs.Resource().Attributes().PutStr("fi.org_id", orgID)
	sp := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	sp.SetName("pricer-wiring-span")
	sp.SetTraceID([16]byte{0xcc})
	sp.SetSpanID([8]byte{0xdd})
	sp.SetStartTimestamp(pcommon.NewTimestampFromTime(time.Now()))
	sp.SetEndTimestamp(pcommon.NewTimestampFromTime(time.Now().Add(10 * time.Millisecond)))
	a := sp.Attributes()
	a.PutStr("gen_ai.request.model", "gpt-4o")
	a.PutInt("gen_ai.usage.input_tokens", 1000)
	a.PutInt("gen_ai.usage.output_tokens", 500)
	// Deliberately NO gen_ai.cost.total / llm.cost.* — this is the
	// no-user-cost path that must fall through to the pricer.

	req := ptraceotlp.NewExportRequestFromTraces(traces)
	if _, err := ptraceotlp.NewGRPCClient(conn).Export(context.Background(), req); err != nil {
		t.Fatalf("Export: %v", err)
	}

	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) && atomic.LoadInt32(&chSeen) == 0 {
		time.Sleep(10 * time.Millisecond)
	}
	if atomic.LoadInt32(&chSeen) != 1 {
		t.Fatalf("CH not POST'd; seen=%d", chSeen)
	}

	calls, lastOrgID := stub.snapshot()
	if calls == 0 {
		t.Fatal("stub Pricer.TokenCost was never called — pricer not wired through the gRPC export path")
	}
	if lastOrgID != orgID {
		t.Errorf("stub pricer received orgID %q, want %q", lastOrgID, orgID)
	}

	mu.Lock()
	body := chBody
	mu.Unlock()
	if !strings.Contains(body, `"cost":0.0099`) {
		t.Errorf("enqueued row cost != stub's 0.0099 (or key absent); CH body: %q", body)
	}
}

// runUntilReady starts s and returns the addresses its listeners bound, empty
// for a disabled one, and the channel that receives Run's result. With port
// zero in the config the server holds every port from the moment the OS assigns
// it, so its HTTP and gRPC listeners can never be given the same one. The test
// fails if the server exits or is not ready in time; the caller cancels ctx.
func runUntilReady(t *testing.T, ctx context.Context, s *Server) (httpAddr, grpcAddr string, done <-chan error) {
	t.Helper()
	ready := make(chan [2]string, 1)
	exited := make(chan error, 1)
	go func() {
		exited <- s.RunWithReady(ctx, func(httpAddr, grpcAddr string) {
			ready <- [2]string{httpAddr, grpcAddr}
		})
	}()
	select {
	case addrs := <-ready:
		return addrs[0], addrs[1], exited
	case err := <-exited:
		t.Fatalf("server exited during startup: %v", err)
	case <-time.After(5 * time.Second):
		t.Fatal("server listeners were not ready after 5s")
	}
	return "", "", nil
}

// testTCPAddr keeps tests independent of developer machines, CI workers, and
// unrelated local services that may already own a well-known port.
func testTCPAddr(t *testing.T) string {
	t.Helper()
	lis, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("reserve test port: %v", err)
	}
	addr := lis.Addr().String()
	if err := lis.Close(); err != nil {
		t.Fatalf("release test port %s: %v", addr, err)
	}
	return addr
}

// waitPort polls until something accepts on addr or deadline. Simple enough
// not to need a /healthz round trip.
func waitPort(addr string, d time.Duration) bool {
	// grpc.NewClient is lazy (never dials), so probe with a real TCP connect.
	deadline := time.Now().Add(d)
	for time.Now().Before(deadline) {
		conn, err := net.DialTimeout("tcp", addr, 100*time.Millisecond)
		if err == nil {
			conn.Close()
			return true
		}
		time.Sleep(20 * time.Millisecond)
	}
	return false
}

// makeObserveTraces builds a one-span observe-project Traces carrying a user.id
// and session.id so the converter stamps the curated identities the drain
// aggregates. Distinct trace/span ids per call (via idByte) avoid collisions.
func makeObserveTraces(projectID, orgID, userID, sessionID string, idByte byte) ptrace.Traces {
	traces := ptrace.NewTraces()
	rs := traces.ResourceSpans().AppendEmpty()
	rs.Resource().Attributes().PutStr("fi.project_id", projectID)
	rs.Resource().Attributes().PutStr("fi.org_id", orgID)
	rs.Resource().Attributes().PutStr("project_type", "observe")
	sp := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	sp.SetName("llm.chat")
	var tid [16]byte
	var sid [8]byte
	tid[0], sid[0] = idByte, idByte
	sp.SetTraceID(tid)
	sp.SetSpanID(sid)
	sp.SetStartTimestamp(pcommon.NewTimestampFromTime(time.Now()))
	sp.SetEndTimestamp(pcommon.NewTimestampFromTime(time.Now().Add(10 * time.Millisecond)))
	a := sp.Attributes()
	a.PutStr("user.id", userID)
	a.PutStr("session.id", sessionID)
	return traces
}

// TestDrainAggregatesCuratedAcrossPayloads is the white-box gate for the
// best-effort fix: curated identities from MULTIPLE enqueued payloads are
// MERGED into one drain-scoped batch, so a single drain emits at most ONE
// end_users + ONE trace_sessions insert (not one per payload), deduped across
// payloads. This bounds the best-effort latency and avoids tiny RMT parts.
func TestDrainAggregatesCuratedAcrossPayloads(t *testing.T) {
	const proj = "11111111-1111-4111-8111-111111111111"
	const org = "22222222-2222-4222-8222-222222222222"

	// Record each insert's target table + decoded row count.
	type ins struct {
		table string
		rows  int
	}
	var mu sync.Mutex
	var inserts []ins
	chSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		q := r.URL.Query().Get("query")
		table := ""
		if i := strings.Index(q, "INSERT INTO "); i >= 0 {
			rest := q[i+len("INSERT INTO "):]
			if j := strings.IndexByte(rest, ' '); j >= 0 {
				table = rest[:j]
			}
		}
		body := make([]byte, 1<<16)
		n, _ := r.Body.Read(body)
		rows := strings.Count(strings.TrimSpace(string(body[:n])), "\n") + 1
		if n == 0 {
			rows = 0
		}
		mu.Lock()
		inserts = append(inserts, ins{table: table, rows: rows})
		mu.Unlock()
		w.WriteHeader(200)
	}))
	defer chSrv.Close()

	w, err := chwriter.New(chwriter.Config{
		URL: chSrv.URL, Database: "default", Table: "spans",
		MaxRetries: 1, InitialBackoff: time.Millisecond, MaxBackoff: time.Millisecond,
		RequestTimeout: 2 * time.Second, DeadLetterFile: t.TempDir() + "/dl.jsonl",
	})
	if err != nil {
		t.Fatal(err)
	}
	// Big batch threshold + no flusher goroutine: we drive enqueue/drainNow
	// directly so the test is deterministic (no timing).
	s := New(Config{GRPCAddr: "", HTTPAddr: "", BatchMaxRows: 1_000_000, BatchMaxAge: time.Hour}, w, nil, nil, nil)

	// Payload 1: userA / sessX.  Payload 2: userA again (dup) + userB / sessY.
	r1, ids1, err := chexp.ConvertWithIdentities(context.Background(), makeObserveTraces(proj, org, "userA", "sessX", 0x01), nil)
	if err != nil {
		t.Fatal(err)
	}
	r2a, ids2a, _ := chexp.ConvertWithIdentities(context.Background(), makeObserveTraces(proj, org, "userA", "sessX", 0x02), nil) // dup identity
	r2b, ids2b, _ := chexp.ConvertWithIdentities(context.Background(), makeObserveTraces(proj, org, "userB", "sessY", 0x03), nil)

	s.enqueue(r1, ids1)
	s.enqueue(r2a, ids2a)
	s.enqueue(r2b, ids2b)

	// One drain → one span insert + one end_users + one trace_sessions.
	s.drainNow(context.Background())

	mu.Lock()
	defer mu.Unlock()
	var euCount, sessCount, spanCount int
	var euRows, sessRows int
	for _, in := range inserts {
		switch in.table {
		case "end_users":
			euCount++
			euRows = in.rows
		case "trace_sessions":
			sessCount++
			sessRows = in.rows
		case "spans":
			spanCount++
		}
	}
	if spanCount != 1 {
		t.Errorf("expected 1 span insert, got %d", spanCount)
	}
	if euCount != 1 {
		t.Fatalf("expected exactly 1 end_users insert (drain-scoped), got %d", euCount)
	}
	if sessCount != 1 {
		t.Fatalf("expected exactly 1 trace_sessions insert (drain-scoped), got %d", sessCount)
	}
	// Dedup across payloads: 3 spans, 2 distinct users (A,B), 2 distinct
	// sessions (X,Y) → exactly 2 end_users rows + 2 trace_sessions rows.
	if euRows != 2 {
		t.Errorf("end_users rows: got %d want 2 (userA deduped across payloads)", euRows)
	}
	if sessRows != 2 {
		t.Errorf("trace_sessions rows: got %d want 2", sessRows)
	}
}

// TestDrainKeepsSameTraceIDPerProject: the traces table is keyed (project_id,
// id), so one trace id exported to two projects within one drain must land as
// two traces rows (one per project), while a repeat in the same project still
// collapses. The same user/session names in both projects derive different
// end_user / session ids, so those stay one row per project too.
func TestDrainKeepsSameTraceIDPerProject(t *testing.T) {
	const projA = "11111111-1111-4111-8111-111111111111"
	const projB = "33333333-3333-4333-8333-333333333333"
	const org = "22222222-2222-4222-8222-222222222222"

	var mu sync.Mutex
	rowsByTable := map[string]int{}
	insertsByTable := map[string]int{}
	chSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		q := r.URL.Query().Get("query")
		table := ""
		if i := strings.Index(q, "INSERT INTO "); i >= 0 {
			rest := q[i+len("INSERT INTO "):]
			if j := strings.IndexByte(rest, ' '); j >= 0 {
				table = rest[:j]
			}
		}
		body := make([]byte, 1<<16)
		n, _ := r.Body.Read(body)
		rows := strings.Count(strings.TrimSpace(string(body[:n])), "\n") + 1
		if n == 0 {
			rows = 0
		}
		mu.Lock()
		insertsByTable[table]++
		rowsByTable[table] = rows
		mu.Unlock()
		w.WriteHeader(200)
	}))
	defer chSrv.Close()

	w, err := chwriter.New(chwriter.Config{
		URL: chSrv.URL, Database: "default", Table: "spans",
		MaxRetries: 1, InitialBackoff: time.Millisecond, MaxBackoff: time.Millisecond,
		RequestTimeout: 2 * time.Second, DeadLetterFile: t.TempDir() + "/dl.jsonl",
	})
	if err != nil {
		t.Fatal(err)
	}
	s := New(Config{GRPCAddr: "", HTTPAddr: "", BatchMaxRows: 1_000_000, BatchMaxAge: time.Hour}, w, nil, nil, nil)

	// Same trace id (idByte 0x01) in project A, then project B, then A again.
	for _, proj := range []string{projA, projB, projA} {
		rows, ids, err := chexp.ConvertWithIdentities(context.Background(), makeObserveTraces(proj, org, "userA", "sessX", 0x01), nil)
		if err != nil {
			t.Fatal(err)
		}
		s.enqueue(rows, ids)
	}
	s.drainNow(context.Background())

	mu.Lock()
	defer mu.Unlock()
	for _, tbl := range []string{"traces", "end_users", "trace_sessions"} {
		if insertsByTable[tbl] != 1 {
			t.Fatalf("expected exactly 1 %s insert (drain-scoped), got %d", tbl, insertsByTable[tbl])
		}
		if rowsByTable[tbl] != 2 {
			t.Errorf("%s rows: got %d want 2 (one per project)", tbl, rowsByTable[tbl])
		}
	}
}

// A single span larger than gRPC's 4 MiB default must be accepted under the
// default GRPCMaxRecvMiB. Regression: ended voice-call spans (full transcript
// + raw_log) were rejected and silently lost, leaving traces stuck "In progress".
func TestGRPCAcceptsSpanLargerThanFourMiB(t *testing.T) {
	chSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.WriteHeader(200)
	}))
	defer chSrv.Close()

	w, _ := chwriter.New(chwriter.Config{
		URL:            chSrv.URL,
		Database:       "default",
		Table:          "spans",
		MaxRetries:     1,
		InitialBackoff: time.Millisecond,
		MaxBackoff:     time.Millisecond,
		RequestTimeout: 2 * time.Second,
		DeadLetterFile: t.TempDir() + "/dl.jsonl",
	})

	addr := testTCPAddr(t)
	s := New(Config{GRPCAddr: addr, BatchMaxRows: 1000, BatchMaxAge: 50 * time.Millisecond}, w, nil, nil, nil)
	s.cfg.HTTPAddr = "" // gRPC-only; don't race other tests (or a dev stack) for :4318

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go func() { _ = s.Run(ctx) }()
	if !waitPort(addr, 2*time.Second) {
		t.Fatalf("server didn't listen on %s", addr)
	}

	conn, err := grpc.NewClient(addr, grpc.WithTransportCredentials(insecure.NewCredentials()))
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	client := ptraceotlp.NewGRPCClient(conn)

	traces := ptrace.NewTraces()
	rs := traces.ResourceSpans().AppendEmpty()
	rs.Resource().Attributes().PutStr("fi.project_id", "33333333-3333-4333-8333-333333333333")
	sp := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	sp.SetName("big-voice-call-span")
	sp.SetTraceID([16]byte{0xcc})
	sp.SetSpanID([8]byte{0xdd})
	sp.SetStartTimestamp(pcommon.NewTimestampFromTime(time.Now()))
	sp.SetEndTimestamp(pcommon.NewTimestampFromTime(time.Now().Add(time.Second)))
	// ~6 MiB attribute: over the 4 MiB gRPC default, under the 16 MiB cap.
	sp.Attributes().PutStr("raw_log", strings.Repeat("x", 6<<20))

	req := ptraceotlp.NewExportRequestFromTraces(traces)
	if _, err := client.Export(context.Background(), req); err != nil {
		t.Fatalf("OTLP Export of >4MiB span rejected: %v", err)
	}
}

// An over-cap message must be rejected AND show up in the collector's own
// logs (else the drop is diagnosable only from client logs). It is refused
// from its length prefix, before it is read or leased, with INVALID_ARGUMENT:
// Some exporters (Python, Java) retry RESOURCE_EXHAUSTED without RetryInfo.
func TestGRPCOverCapRejectionIsLogged(t *testing.T) {
	chSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.WriteHeader(200)
	}))
	defer chSrv.Close()

	w, _ := chwriter.New(chwriter.Config{
		URL:            chSrv.URL,
		Database:       "default",
		Table:          "spans",
		MaxRetries:     1,
		InitialBackoff: time.Millisecond,
		MaxBackoff:     time.Millisecond,
		RequestTimeout: 2 * time.Second,
		DeadLetterFile: t.TempDir() + "/dl.jsonl",
	})

	var logMu sync.Mutex
	var logBuf bytes.Buffer
	logw := writerFunc(func(p []byte) (int, error) {
		logMu.Lock()
		defer logMu.Unlock()
		return logBuf.Write(p)
	})

	addr := testTCPAddr(t)
	s := New(
		Config{GRPCAddr: addr, BatchMaxRows: 1000, BatchMaxAge: 50 * time.Millisecond},
		w, nil, nil, nil,
		WithLogger(slog.New(slog.NewJSONHandler(logw, nil))),
	)
	s.cfg.HTTPAddr = "" // gRPC-only; don't race other tests (or a dev stack) for :4318

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go func() { _ = s.Run(ctx) }()
	if !waitPort(addr, 2*time.Second) {
		t.Fatalf("server didn't listen on %s", addr)
	}

	conn, err := grpc.NewClient(addr, grpc.WithTransportCredentials(insecure.NewCredentials()))
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	client := ptraceotlp.NewGRPCClient(conn)

	traces := ptrace.NewTraces()
	rs := traces.ResourceSpans().AppendEmpty()
	sp := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	sp.SetName("over-cap-span")
	// 17 MiB: over the 16 MiB default cap.
	sp.Attributes().PutStr("raw_log", strings.Repeat("x", 17<<20))

	req := ptraceotlp.NewExportRequestFromTraces(traces)
	_, err = client.Export(context.Background(), req)
	if status.Code(err) != codes.InvalidArgument || !strings.Contains(err.Error(), "FI_GRPC_MAX_RECV_MIB") {
		t.Fatalf("want InvalidArgument naming FI_GRPC_MAX_RECV_MIB, got %v", err)
	}
	if p := s.wire.peak.Load(); p != 0 {
		t.Errorf("an over-cap message leased %d wire bytes, want it refused from its length prefix", p)
	}

	deadline := time.Now().Add(time.Second)
	for time.Now().Before(deadline) {
		logMu.Lock()
		got := logBuf.String()
		logMu.Unlock()
		if strings.Contains(got, "OTLP request refused") && strings.Contains(got, `"reason":"body_size"`) && strings.Contains(got, "InvalidArgument") {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	logMu.Lock()
	got := logBuf.String()
	logMu.Unlock()
	t.Fatalf("over-cap rejection not logged; log=%q", got)
}

// writerFunc adapts a func to io.Writer for test log capture.
type writerFunc func(p []byte) (int, error)

func (f writerFunc) Write(p []byte) (int, error) { return f(p) }
