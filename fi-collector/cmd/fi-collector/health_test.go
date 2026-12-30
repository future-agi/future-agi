package main

import (
	"bytes"
	"context"
	"encoding/json"
	"math"
	"net/http"
	"net/http/httptest"
	"os"
	"runtime"
	"runtime/debug"
	"slices"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"github.com/future-agi/future-agi/fi-collector/pkg/chwriter"
	"github.com/future-agi/future-agi/fi-collector/pkg/ingestbench"
	"github.com/future-agi/future-agi/fi-collector/pkg/server"
	"github.com/future-agi/future-agi/fi-collector/pkg/trajectory"
)

type routingStub struct{ snapshot auth.RoutingSnapshot }

func (r routingStub) RoutingSnapshot() auth.RoutingSnapshot { return r.snapshot }

func TestHealthBodyReportsSimulationRouting(t *testing.T) {
	router := routingStub{auth.RoutingSnapshot{
		Dropped:        map[string]int64{"no_agent": 3, "column_missing": 0},
		ColumnsPresent: true,
	}}
	raw, err := json.Marshal(healthBody("ok", chwriter.Stats{}, router))
	if err != nil {
		t.Fatal(err)
	}
	var body struct {
		Status  string         `json:"status"`
		Routing map[string]any `json:"simulation_routing"`
	}
	if err := json.Unmarshal(raw, &body); err != nil {
		t.Fatal(err)
	}
	if body.Status != "ok" || body.Routing["no_agent"] != float64(3) || body.Routing["column_missing"] != float64(0) || body.Routing["columns_present"] != true {
		t.Fatalf("body = %s", raw)
	}
	// Without a router the body is what it was.
	raw, err = json.Marshal(healthBody("unhealthy", chwriter.Stats{}, nil))
	if err != nil {
		t.Fatal(err)
	}
	var plain map[string]any
	if err := json.Unmarshal(raw, &plain); err != nil {
		t.Fatal(err)
	}
	if _, present := plain["simulation_routing"]; present || plain["status"] != "unhealthy" {
		t.Fatalf("body = %s", raw)
	}
}

// Lost span rows mark /healthz degraded in the body only: the status code stays
// what the BatchesFailed rule decides, so a ClickHouse outage does not take the
// pod out of service.
func TestHealthDegradedOnLostRowsKeepsStatusCode(t *testing.T) {
	cases := []struct {
		name        string
		stats       chwriter.Stats
		wantCode    int
		wantStatus  string
		wantReasons []string
	}{
		{"no loss", chwriter.Stats{BatchesInserted: 200}, 200, "ok", nil},
		{"rows lost", chwriter.Stats{BatchesInserted: 200, RowsLost: 1}, 200, "ok", []string{"rows_lost"}},
		{"one row lost only", chwriter.Stats{RowsLost: 1}, 200, "ok", []string{"rows_lost"}},
		{"many rows lost", chwriter.Stats{BatchesInserted: 200, RowsLost: 4}, 200, "ok", []string{"rows_lost"}},
		{"dead-letter write failed", chwriter.Stats{DeadLetterWriteFailures: 1}, 200, "ok", []string{"dead_letter_write_failures"}},
		{"both", chwriter.Stats{BatchesInserted: 200, RowsLost: 4, DeadLetterWriteFailures: 1}, 200, "ok", []string{"rows_lost", "dead_letter_write_failures"}},
		{"half failed", chwriter.Stats{BatchesInserted: 51, BatchesFailed: 51}, 200, "ok", nil},
		{"100 batches", chwriter.Stats{BatchesInserted: 49, BatchesFailed: 51}, 200, "ok", nil},
		{"most failed", chwriter.Stats{BatchesInserted: 50, BatchesFailed: 51}, 503, "unhealthy", nil},
		{"most failed and rows lost", chwriter.Stats{BatchesInserted: 50, BatchesFailed: 51, RowsLost: 7, DeadLetterWriteFailures: 2}, 503, "unhealthy", []string{"rows_lost", "dead_letter_write_failures"}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			code, status := healthStatus(tc.stats)
			if code != tc.wantCode || status != tc.wantStatus {
				t.Fatalf("healthStatus = %d %q, want %d %q", code, status, tc.wantCode, tc.wantStatus)
			}
			raw, err := json.Marshal(healthBody(status, tc.stats, nil))
			if err != nil {
				t.Fatal(err)
			}
			var body map[string]any
			if err := json.Unmarshal(raw, &body); err != nil {
				t.Fatal(err)
			}
			if body["status"] != tc.wantStatus {
				t.Fatalf("body = %s", raw)
			}
			if tc.wantReasons == nil {
				// Without loss the body is what it was.
				_, degraded := body["degraded"]
				_, reasons := body["degraded_reasons"]
				if degraded || reasons {
					t.Fatalf("degraded without loss: %s", raw)
				}
				return
			}
			var got struct {
				Degraded bool     `json:"degraded"`
				Reasons  []string `json:"degraded_reasons"`
			}
			if err := json.Unmarshal(raw, &got); err != nil {
				t.Fatal(err)
			}
			if !got.Degraded || !slices.Equal(got.Reasons, tc.wantReasons) {
				t.Fatalf("degraded = %v %v, want true %v: %s", got.Degraded, got.Reasons, tc.wantReasons, raw)
			}
		})
	}
}

func TestHealthSnapshotKeepsLostDeadLetterBatchesReady(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(rw http.ResponseWriter, _ *http.Request) {
		rw.WriteHeader(http.StatusServiceUnavailable)
	}))
	defer upstream.Close()

	dlPath := t.TempDir() + "/dead.jsonl"
	writer, err := chwriter.New(chwriter.Config{
		URL:            upstream.URL,
		MaxRetries:     1,
		InitialBackoff: time.Nanosecond,
		MaxBackoff:     time.Nanosecond,
		DeadLetterFile: dlPath,
	})
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	if err := os.Mkdir(dlPath, 0o755); err != nil {
		t.Fatal(err)
	}

	const lostBatches = 101
	for i := 0; i < lostBatches; i++ {
		if err := writer.Insert(context.Background(), []map[string]any{{"id": i}}); err == nil {
			t.Fatalf("Insert(%d) succeeded, want failed dead-letter write", i)
		}
	}
	stats := writer.Snapshot()
	metrics := writer.MetricsSnapshot()
	if metrics.BatchesFailed != lostBatches || stats.DeadLetterWriteFailures != lostBatches {
		t.Fatalf("metrics snapshot = %+v, stats = %+v, want %d failed and lost dead-letter batches", metrics, stats, lostBatches)
	}
	if health := writer.HealthSnapshot(); health.BatchesFailed != 0 {
		t.Fatalf("health snapshot counted lost dead-letter batches: %+v", health)
	}
	if code, status := healthStatus(writer.HealthSnapshot()); code != http.StatusOK || status != "ok" {
		t.Fatalf("health status = %d %q, want 200 ok", code, status)
	}

	rec := httptest.NewRecorder()
	newAdminMux(writer, nil, nil, nil, "").ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/healthz", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("healthz = %d, want 200", rec.Code)
	}
}

type usageStub auth.UsageSnapshot

func (u usageStub) UsageSnapshot() auth.UsageSnapshot { return auth.UsageSnapshot(u) }

func TestAdminHealthReportsBuildAndAdmissionLimits(t *testing.T) {
	t.Setenv("FI_BUILD_REVISION", "0123456789abcdef0123456789abcdef01234567")
	writer, err := chwriter.New(chwriter.Config{URL: "http://127.0.0.1:1", DeadLetterFile: t.TempDir() + "/dl.jsonl"})
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	srv := server.New(server.Config{BatchMaxRows: 17}, writer, nil, nil, nil)
	rec := httptest.NewRecorder()
	adminHandler(writer, nil, srv, usageStub{Queued: 1, Kept: 5, Written: 2, Failed: 3, Dropped: 4}).ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/healthz", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("healthz = %d", rec.Code)
	}
	if bytes.Contains(rec.Body.Bytes(), []byte(`"degraded`)) {
		t.Fatalf("degraded without loss: %s", rec.Body.String())
	}
	var body struct {
		Status  string         `json:"status"`
		Build   map[string]any `json:"build"`
		Runtime map[string]any `json:"runtime"`
		Limits  struct {
			MaxPendingRows   int   `json:"max_pending_rows"`
			BatchMaxRows     int   `json:"batch_max_rows"`
			BatchMaxAgeMS    int64 `json:"batch_max_age_ms"`
			MaxHTTPBodyBytes int   `json:"max_http_body_bytes"`
		} `json:"limits"`
		Admission *server.Admission   `json:"admission"`
		Usage     map[string]uint64   `json:"usage"`
		Writer    *chwriter.Policy    `json:"writer"`
		Ingest    *server.IngestStats `json:"ingest"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatal(err)
	}
	if body.Status != "ok" || body.Limits.MaxPendingRows != 0 || body.Limits.BatchMaxRows != 17 || body.Limits.BatchMaxAgeMS != 5000 || body.Limits.MaxHTTPBodyBytes != 16<<20 {
		t.Fatalf("limits not reported as in force: %s", rec.Body.String())
	}
	for key, want := range map[string]uint64{"queued": 1, "kept": 5, "written": 2, "failed": 3, "dropped": 4} {
		if n := body.Usage[key]; n != want {
			t.Errorf("usage.%s = %d, want %d", key, n, want)
		}
	}
	// Backlog counts are observational, separate from effective byte admission.
	if body.Admission == nil || body.Admission.MaxPendingRows != 0 || body.Admission.BufferedRows != 0 || body.Admission.PendingRows != 0 {
		t.Fatalf("admission state not reported: %s", rec.Body.String())
	}
	if body.Ingest == nil || body.Ingest.BudgetBytes != srv.Limits().IngestBudgetBytes {
		t.Fatalf("dev ingest telemetry missing: %s", rec.Body.String())
	}
	// What an acknowledged insert means: the writer's insert mode and retry policy,
	// never its URL or credentials.
	if w := body.Writer; w == nil || w.InsertSettings != "async_insert=0" || w.MaxRetries != 5 || w.RequestTimeoutMS != 30000 || !w.DeadLetter {
		t.Fatalf("writer policy not reported: %s", rec.Body.String())
	}
	if bytes.Contains(rec.Body.Bytes(), []byte("127.0.0.1:1")) || bytes.Contains(rec.Body.Bytes(), []byte("dl.jsonl")) {
		t.Fatalf("writer URL or dead-letter path leaked: %s", rec.Body.String())
	}
	if body.Build["configured_revision"] != "0123456789abcdef0123456789abcdef01234567" || body.Build["go_version"] == "" {
		t.Fatalf("build identity missing: %v", body.Build)
	}
	// The CPU the collector process may use, as the Go runtime sees it.
	if cpus, _ := body.Runtime["num_cpu"].(float64); cpus < 1 || body.Runtime["gomaxprocs"] != float64(runtime.GOMAXPROCS(0)) {
		t.Fatalf("runtime hardware missing: %v", body.Runtime)
	}
	limit, reported := body.Runtime["go_memory_limit_bytes"]
	if want := debug.SetMemoryLimit(-1); (want == math.MaxInt64) == reported || (reported && limit != float64(want)) {
		t.Fatalf("memory limit misreported (in force %d): %v", want, body.Runtime)
	}
	// Zero is a legacy row field only; dev's byte budget remains effective.
	rec = httptest.NewRecorder()
	adminHandler(writer, nil, server.New(server.Config{}, writer, nil, nil, nil), nil).ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/healthz", nil))
	if bytes.Contains(rec.Body.Bytes(), []byte(`"usage":`)) {
		t.Fatalf("disabled usage worker reported: %s", rec.Body.String())
	}
	if !bytes.Contains(rec.Body.Bytes(), []byte(`"max_pending_rows":0`)) {
		t.Fatalf("default budget not reported: %s", rec.Body.String())
	}
}

// The benchmark samples this handler for its backlog series and reads its writer
// policy for the report: the production body must parse as a valid sample and
// policy there, so the two cannot drift apart unnoticed.
func TestAdminHealthFeedsTheBenchmarkBacklogSampler(t *testing.T) {
	writer, err := chwriter.New(chwriter.Config{URL: "http://127.0.0.1:1", AsyncInsert: true, DeadLetterFile: t.TempDir() + "/dl.jsonl"})
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	srv := server.New(server.Config{IngestBudgetMiB: 77}, writer, nil, nil, nil)
	admin := httptest.NewServer(adminHandler(writer, nil, srv, nil))
	defer admin.Close()
	resp, err := http.Get(admin.URL + "/healthz")
	if err != nil {
		t.Fatal(err)
	}
	body := new(bytes.Buffer)
	_, _ = body.ReadFrom(resp.Body)
	resp.Body.Close()
	sample := ingestbench.ParseCollectorHealth(resp.StatusCode, body.Bytes())
	if !sample.OK || sample.MaxPendingRows != 0 || sample.BufferedRows != 0 || sample.Error != "" {
		t.Fatalf("benchmark could not sample the production /healthz: %+v\n%s", sample, body)
	}
	info := ingestbench.FetchCollectorHealth(t.Context(), http.DefaultClient, admin.URL+"/healthz")
	if info.Error != "" || info.Limits == nil || info.Limits.MaxPendingRows != 0 || info.Limits.AdmissionModel != "byte-leases-v1" || info.Limits.IngestBudgetBytes != 77<<20 || len(info.Ingest) == 0 || info.Writer == nil ||
		info.Writer.InsertSettings != "async_insert=1&wait_for_async_insert=0" || info.Writer.MaxRetries != 5 || !info.Writer.DeadLetter {
		t.Fatalf("benchmark could not read the production limits and writer policy: %+v %+v", info, info.Writer)
	}
}

// TestAdminHealthTrajectorySectionOnlyWhenWired: with the trajectory store
// off, /healthz has no "trajectory" key (the dev body). Wired, the section
// carries the store's counters, the process start that keys a delta between
// two scrapes, the Go runtime's mapped memory and the dead-letter file's size
// (never its path).
func TestAdminHealthTrajectorySectionOnlyWhenWired(t *testing.T) {
	dl := t.TempDir() + "/dl.jsonl"
	writer, err := chwriter.New(chwriter.Config{URL: "http://127.0.0.1:1", DeadLetterFile: dl})
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	get := func(srv *server.Server) map[string]any {
		t.Helper()
		rec := httptest.NewRecorder()
		adminHandler(writer, nil, srv, nil).ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/healthz", nil))
		var body map[string]any
		if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
			t.Fatal(err)
		}
		if bytes.Contains(rec.Body.Bytes(), []byte("dl.jsonl")) {
			t.Fatalf("dead-letter path leaked: %s", rec.Body.String())
		}
		return body
	}

	if _, present := get(server.New(server.Config{}, writer, nil, nil, nil))["trajectory"]; present {
		t.Fatal("dedup off: /healthz must not carry a trajectory section")
	}

	cfg := trajectory.Config{Mode: trajectory.ModeOn}
	wired := server.New(server.Config{}, writer, nil, nil, nil, server.WithTrajectory(cfg, trajectory.NewSeenStoreFor(cfg, nil)))
	section, ok := get(wired)["trajectory"].(map[string]any)
	if !ok {
		t.Fatal("dedup on: /healthz must carry the trajectory section")
	}
	stats, _ := section["stats"].(map[string]any)
	if stats["mode"] != "on" || stats["gate"] != "absent" || stats["extracted_spans"] != float64(0) {
		t.Fatalf("stats = %v", stats)
	}
	if _, ok := stats["inline_fallback_spans"].(map[string]any)["items_failed"]; !ok {
		t.Fatalf("fallback reasons missing: %v", stats)
	}
	seen, ok := stats["seen"].(map[string]any)
	if !ok || seen["redis_ops"] != float64(0) {
		t.Fatalf("seen stats = %v", stats["seen"])
	}
	// The seen counters are an operator contract (dashboards and the canary
	// report read them by name): a dropped or renamed JSON tag must fail here.
	seenKeys := make([]string, 0, len(seen))
	for k := range seen {
		seenKeys = append(seenKeys, k)
	}
	slices.Sort(seenKeys)
	wantSeenKeys := []string{
		"budget_skips",
		"epoch_unavailable",
		"instance_mem_stops",
		"invalid_committers",
		"mem_probe_errors",
		"redis_errors",
		"redis_ops",
	}
	if !slices.Equal(seenKeys, wantSeenKeys) {
		t.Fatalf("seen stats keys = %v, want %v", seenKeys, wantSeenKeys)
	}
	if start, _ := section["process_start_unix"].(float64); start <= 0 {
		t.Fatalf("process start missing: %v", section)
	}
	if mapped, _ := section["go_memory_total_bytes"].(float64); mapped <= 0 {
		t.Fatalf("mapped memory missing: %v", section)
	}
	if section["dead_letter_bytes"] != float64(0) {
		t.Fatalf("no dead-letter file yet: %v", section["dead_letter_bytes"])
	}
	if err := os.WriteFile(dl, []byte("{\"id\":1}\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	section = get(wired)["trajectory"].(map[string]any)
	if section["dead_letter_bytes"] != float64(9) {
		t.Fatalf("dead-letter bytes = %v, want 9", section["dead_letter_bytes"])
	}
}
