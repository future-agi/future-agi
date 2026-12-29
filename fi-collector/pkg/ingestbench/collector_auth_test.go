package ingestbench

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"
)

func TestCollectorHealthAndSampleSendAdminBearerToken(t *testing.T) {
	const secret = "bench-admin-secret"

	var mu sync.Mutex
	var gotHeaders []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		auth := r.Header.Get("Authorization")
		mu.Lock()
		gotHeaders = append(gotHeaders, auth)
		mu.Unlock()

		w.Header().Set("Content-Type", "application/json")
		if auth != "Bearer "+secret {
			_ = json.NewEncoder(w).Encode(map[string]string{"status": "ok"})
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"status": "ok",
			"build":  map[string]any{"vcs_revision": "abcdef123456"},
			"runtime": map[string]any{
				"num_cpu":    4,
				"gomaxprocs": 4,
			},
			"limits": map[string]any{
				"admission_model":     "byte-leases-v1",
				"ingest_budget_bytes": 64 << 20,
				"wire_pool_bytes":     16 << 20,
				"work_pool_bytes":     48 << 20,
				"grpc_max_recv_bytes": 4 << 20,
				"max_wait_ms":         50,
				"insert_concurrency":  2,
				"batch_max_rows":      5000,
				"batch_max_age_ms":    5000,
				"max_http_body_bytes": 16 << 20,
			},
			"writer": map[string]any{
				"table":                     "spans",
				"insert_settings":           "async_insert=1&wait_for_async_insert=0",
				"max_retries":               5,
				"initial_backoff_ms":        100,
				"max_backoff_ms":            5000,
				"request_timeout_ms":        10000,
				"dead_letter_after_retries": true,
			},
			"ingest": map[string]any{
				"budget_bytes": 64 << 20,
				"work":         map[string]any{"in_use_bytes": 2048},
				"wire":         map[string]any{"in_use_bytes": 1024},
			},
			"stats": map[string]any{
				"RowsInserted":     120,
				"RowsDeadLettered": 1,
				"BatchesRetried":   2,
				"BatchesFailed":    0,
			},
			"admission": map[string]any{
				"buffered_rows":    12,
				"pending_rows":     4,
				"max_pending_rows": 0,
			},
		})
	}))
	defer srv.Close()

	client := testConfig().client()
	for _, blank := range []string{"", "   "} {
		t.Setenv(collectorAdminTokenEnv, blank)
		info := FetchCollectorHealth(context.Background(), client, srv.URL+"/healthz")
		if info.Status != "ok" || info.Limits != nil || info.Error == "" {
			t.Fatalf("blank=%q: expected missing-limits error on minimal /healthz, got %+v", blank, info)
		}
		sample := fetchCollectorSample(context.Background(), client, srv.URL+"/healthz", time.Second)
		if sample.OK || sample.Error == "" {
			t.Fatalf("blank=%q: expected missing-stats error on minimal /healthz, got %+v", blank, sample)
		}
	}

	t.Setenv(collectorAdminTokenEnv, "  "+secret+"\n")
	info := FetchCollectorHealth(context.Background(), client, srv.URL+"/healthz")
	if info.Error != "" || info.Status != "ok" || info.Limits == nil || info.Writer == nil {
		t.Fatalf("authenticated FetchCollectorHealth failed: %+v", info)
	}
	if info.Limits.AdmissionModel != "byte-leases-v1" || info.Limits.IngestBudgetBytes != 64<<20 || info.Writer.Table != "spans" {
		t.Fatalf("unexpected limits/writer parsed: limits=%+v writer=%+v", info.Limits, info.Writer)
	}
	if collectorRevision(info.Build) != "abcdef123456" || len(info.Ingest) == 0 {
		t.Fatalf("unexpected build/ingest parsed: build=%+v ingest=%s", info.Build, info.Ingest)
	}

	sample := fetchCollectorSample(context.Background(), client, srv.URL+"/healthz", time.Second)
	if !sample.OK || sample.Error != "" {
		t.Fatalf("authenticated fetchCollectorSample failed: %+v", sample)
	}
	if sample.BufferedRows != 12 || sample.PendingRows != 4 || sample.RowsInserted != 120 || sample.RowsDeadLettered != 1 || sample.BatchesRetried != 2 || sample.WorkUsedBytes != 2048 || sample.WireUsedBytes != 1024 {
		t.Fatalf("unexpected sample parsed: %+v", sample)
	}

	mu.Lock()
	defer mu.Unlock()
	want := []string{"", "", "", "", "Bearer " + secret, "Bearer " + secret}
	if len(gotHeaders) != len(want) {
		t.Fatalf("got %d requests (%v), want %d (%v)", len(gotHeaders), gotHeaders, len(want), want)
	}
	for i := range want {
		if gotHeaders[i] != want[i] {
			t.Fatalf("request %d Authorization=%q, want %q", i, gotHeaders[i], want[i])
		}
	}
}
