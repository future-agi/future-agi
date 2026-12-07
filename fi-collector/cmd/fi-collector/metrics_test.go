package main

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"github.com/future-agi/future-agi/fi-collector/pkg/chwriter"
	"github.com/future-agi/future-agi/fi-collector/pkg/server"
)

var metricNamePattern = regexp.MustCompile(`^[a-zA-Z_:][a-zA-Z0-9_:]*$`)

type parsedMetric struct {
	kind  string
	help  string
	value float64
}

// parseExposition reads the subset of the Prometheus text format /metrics
// writes: per series a HELP line, the TYPE line for the same name, and one
// unlabelled sample, in that order, each line ending in a line feed.
func parseExposition(t *testing.T, text string) (map[string]parsedMetric, []string) {
	t.Helper()
	if !strings.HasSuffix(text, "\n") {
		t.Fatalf("exposition does not end in a line feed: %q", text)
	}
	lines := strings.Split(strings.TrimSuffix(text, "\n"), "\n")
	if len(lines)%3 != 0 {
		t.Fatalf("%d lines, want HELP, TYPE and sample per series:\n%s", len(lines), text)
	}
	metrics := map[string]parsedMetric{}
	var order []string
	for i := 0; i < len(lines); i += 3 {
		rest, ok := strings.CutPrefix(lines[i], "# HELP ")
		if !ok {
			t.Fatalf("line %d is not a HELP line: %q", i+1, lines[i])
		}
		name, help, ok := strings.Cut(rest, " ")
		if !ok || help == "" || !metricNamePattern.MatchString(name) {
			t.Fatalf("line %d: bad HELP line %q", i+1, lines[i])
		}
		kind, ok := strings.CutPrefix(lines[i+1], "# TYPE "+name+" ")
		if !ok || (kind != "counter" && kind != "gauge") {
			t.Fatalf("line %d: want TYPE counter or gauge for %s, got %q", i+2, name, lines[i+1])
		}
		if (kind == "counter") != strings.HasSuffix(name, "_total") {
			t.Fatalf("%s: a counter name, and only a counter name, ends in _total (TYPE %s)", name, kind)
		}
		sample, raw, ok := strings.Cut(lines[i+2], " ")
		if !ok || sample != name || strings.ContainsAny(lines[i+2], "{}") || strings.Contains(raw, " ") {
			t.Fatalf("line %d: want one unlabelled %s sample, got %q", i+3, name, lines[i+2])
		}
		value, err := strconv.ParseFloat(raw, 64)
		if err != nil {
			t.Fatalf("line %d: sample value %q: %v", i+3, raw, err)
		}
		if _, dup := metrics[name]; dup {
			t.Fatalf("%s is written twice", name)
		}
		metrics[name] = parsedMetric{kind: kind, help: help, value: value}
		order = append(order, name)
	}
	return metrics, order
}

const goldenMetrics = `# HELP fi_collector_usage_events_enabled 1 when the collector writes usage events, 0 when usage events are disabled.
# TYPE fi_collector_usage_events_enabled gauge
fi_collector_usage_events_enabled 1
# HELP fi_collector_start_time_seconds Start time of the collector process since the Unix epoch, in seconds.
# TYPE fi_collector_start_time_seconds gauge
fi_collector_start_time_seconds 1700000000
# HELP fi_collector_session_id_non_scalar_total Span session.id values that were a list or a map and were read as no session since the process started.
# TYPE fi_collector_session_id_non_scalar_total counter
fi_collector_session_id_non_scalar_total 0
# HELP fi_collector_writer_dead_letter_write_failures_total Span dead-letter file writes that failed since the process started.
# TYPE fi_collector_writer_dead_letter_write_failures_total counter
fi_collector_writer_dead_letter_write_failures_total 2
# HELP fi_collector_writer_rows_lost_total Span rows neither confirmed inserted nor durably dead-lettered since the process started.
# TYPE fi_collector_writer_rows_lost_total counter
fi_collector_writer_rows_lost_total 9
# HELP fi_collector_writer_rows_accepted_total Span rows acknowledged to clients and parked for the writer since the process started.
# TYPE fi_collector_writer_rows_accepted_total counter
fi_collector_writer_rows_accepted_total 15
# HELP fi_collector_writer_rows_inserted_total Span rows whose insert ClickHouse answered with success since the process started.
# TYPE fi_collector_writer_rows_inserted_total counter
fi_collector_writer_rows_inserted_total 4
# HELP fi_collector_writer_rows_dead_lettered_total Span rows written to the dead-letter file since the process started.
# TYPE fi_collector_writer_rows_dead_lettered_total counter
fi_collector_writer_rows_dead_lettered_total 2
# HELP fi_collector_writer_curated_rows_dead_lettered_total Curated rows written to the curated dead-letter file since the process started.
# TYPE fi_collector_writer_curated_rows_dead_lettered_total counter
fi_collector_writer_curated_rows_dead_lettered_total 3
# HELP fi_collector_writer_curated_rows_lost_total Curated rows whose insert and dead-letter write both failed since the process started.
# TYPE fi_collector_writer_curated_rows_lost_total counter
fi_collector_writer_curated_rows_lost_total 1
# HELP fi_collector_auth_enabled 1 when the collector checks API keys, 0 when auth is disabled and the auth refusal counters stay 0.
# TYPE fi_collector_auth_enabled gauge
fi_collector_auth_enabled 1
# HELP fi_collector_auth_http_refused_invalid_key_total HTTP requests refused with 401 during initial authentication because the presented key pair was not accepted for collector ingestion, including disallowed key types. Expiry refusals are counted separately.
# TYPE fi_collector_auth_http_refused_invalid_key_total counter
fi_collector_auth_http_refused_invalid_key_total 21
# HELP fi_collector_auth_http_refused_expired_key_total HTTP requests refused with 401 during initial authentication because the API key has expired, since the process started.
# TYPE fi_collector_auth_http_refused_expired_key_total counter
fi_collector_auth_http_refused_expired_key_total 22
# HELP fi_collector_auth_http_refused_missing_credentials_total HTTP requests refused with 401 during initial authentication because the API key or the secret is missing, since the process started.
# TYPE fi_collector_auth_http_refused_missing_credentials_total counter
fi_collector_auth_http_refused_missing_credentials_total 23
# HELP fi_collector_auth_grpc_refused_invalid_key_total gRPC calls refused with UNAUTHENTICATED during initial authentication because the presented key pair was not accepted for collector ingestion, including disallowed key types. Expiry refusals are counted separately.
# TYPE fi_collector_auth_grpc_refused_invalid_key_total counter
fi_collector_auth_grpc_refused_invalid_key_total 31
# HELP fi_collector_auth_grpc_refused_expired_key_total gRPC calls refused with UNAUTHENTICATED during initial authentication because the API key has expired, since the process started.
# TYPE fi_collector_auth_grpc_refused_expired_key_total counter
fi_collector_auth_grpc_refused_expired_key_total 32
# HELP fi_collector_auth_grpc_refused_missing_credentials_total gRPC calls refused with UNAUTHENTICATED during initial authentication because the API key or the secret is missing, since the process started.
# TYPE fi_collector_auth_grpc_refused_missing_credentials_total counter
fi_collector_auth_grpc_refused_missing_credentials_total 33
# HELP fi_collector_usage_events_dropped_total Usage events dropped before reaching Redis since the process started.
# TYPE fi_collector_usage_events_dropped_total counter
fi_collector_usage_events_dropped_total 5
# HELP fi_collector_usage_events_failed_total Usage events whose Redis write failed since the process started.
# TYPE fi_collector_usage_events_failed_total counter
fi_collector_usage_events_failed_total 3
# HELP fi_collector_usage_events_written_total Usage events written to Redis since the process started.
# TYPE fi_collector_usage_events_written_total counter
fi_collector_usage_events_written_total 12345678901
# HELP fi_collector_usage_queue_depth Usage events waiting in the write queue, excluding the batch in flight.
# TYPE fi_collector_usage_queue_depth gauge
fi_collector_usage_queue_depth 7
`

func TestMetricsGolden(t *testing.T) {
	var buf bytes.Buffer
	// Once no row is parked or in flight (no series reports those), accepted
	// rows reconcile: 4 inserted + 2 dead-lettered + 9 lost = 15.
	stats := chwriter.Stats{DeadLetterWriteFailures: 2, RowsLost: 9, RowsAccepted: 15, RowsInserted: 4, RowsDeadLettered: 2,
		CuratedRowsDeadLettered: 3, CuratedRowsLost: 1}
	authStats := auth.AuthSnapshot{Enabled: true,
		HTTP: auth.RefusalCounts{InvalidKey: 21, ExpiredKey: 22, MissingCredentials: 23},
		GRPC: auth.RefusalCounts{InvalidKey: 31, ExpiredKey: 32, MissingCredentials: 33}}
	writeMetrics(&buf, stats, authStats, usageStub{Queued: 7, Written: 12345678901, Failed: 3, Dropped: 5}, time.Unix(1700000000, 250_000_000))
	if buf.String() != goldenMetrics {
		t.Fatalf("/metrics body:\n%s\nwant:\n%s", buf.String(), goldenMetrics)
	}
	metrics, order := parseExposition(t, buf.String())
	want := map[string]parsedMetric{
		"fi_collector_usage_events_enabled":                        {kind: "gauge", value: 1},
		"fi_collector_start_time_seconds":                          {kind: "gauge", value: 1700000000},
		"fi_collector_session_id_non_scalar_total":                 {kind: "counter", value: 0},
		"fi_collector_writer_dead_letter_write_failures_total":     {kind: "counter", value: 2},
		"fi_collector_writer_rows_lost_total":                      {kind: "counter", value: 9},
		"fi_collector_writer_rows_accepted_total":                  {kind: "counter", value: 15},
		"fi_collector_writer_rows_inserted_total":                  {kind: "counter", value: 4},
		"fi_collector_writer_rows_dead_lettered_total":             {kind: "counter", value: 2},
		"fi_collector_writer_curated_rows_dead_lettered_total":     {kind: "counter", value: 3},
		"fi_collector_writer_curated_rows_lost_total":              {kind: "counter", value: 1},
		"fi_collector_auth_enabled":                                {kind: "gauge", value: 1},
		"fi_collector_auth_http_refused_invalid_key_total":         {kind: "counter", value: 21},
		"fi_collector_auth_http_refused_expired_key_total":         {kind: "counter", value: 22},
		"fi_collector_auth_http_refused_missing_credentials_total": {kind: "counter", value: 23},
		"fi_collector_auth_grpc_refused_invalid_key_total":         {kind: "counter", value: 31},
		"fi_collector_auth_grpc_refused_expired_key_total":         {kind: "counter", value: 32},
		"fi_collector_auth_grpc_refused_missing_credentials_total": {kind: "counter", value: 33},
		"fi_collector_usage_events_dropped_total":                  {kind: "counter", value: 5},
		"fi_collector_usage_events_failed_total":                   {kind: "counter", value: 3},
		"fi_collector_usage_events_written_total":                  {kind: "counter", value: 12345678901},
		"fi_collector_usage_queue_depth":                           {kind: "gauge", value: 7},
	}
	if len(order) != len(want) {
		t.Fatalf("series = %v, want %d", order, len(want))
	}
	for name, w := range want {
		got, ok := metrics[name]
		if !ok || got.kind != w.kind || got.value != w.value {
			t.Errorf("%s = %+v, want %s %v", name, got, w.kind, w.value)
		}
	}
}

func TestMetricsHelpIsEscaped(t *testing.T) {
	var buf bytes.Buffer
	writeMetric(&buf, "fi_collector_test_total", "counter", "line one\nback\\slash", "1")
	metrics, _ := parseExposition(t, buf.String())
	if got := metrics["fi_collector_test_total"].help; got != `line one\nback\\slash` {
		t.Fatalf("escaped HELP = %q", got)
	}
}

// A disabled emitter is a NoopUsageEmitter, which main passes on as a nil
// usageReporter: /metrics then reports usage events off, the start time and
// the writer counters, and no usage series.
func TestMetricsWithUsageEventsDisabled(t *testing.T) {
	var emitter server.UsageEmitter = server.NoopUsageEmitter{}
	usage, ok := emitter.(usageReporter)
	if ok {
		t.Fatal("the disabled emitter reports usage counters")
	}
	writer, err := chwriter.New(chwriter.Config{URL: "http://127.0.0.1:1", DeadLetterFile: t.TempDir() + "/dl.jsonl"})
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	rec := httptest.NewRecorder()
	adminHandler(writer, nil, nil, usage).ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/metrics", nil))
	if rec.Code != http.StatusOK || rec.Header().Get("Content-Type") != metricsContentType {
		t.Fatalf("/metrics = %d %q", rec.Code, rec.Header().Get("Content-Type"))
	}
	metrics, order := parseExposition(t, rec.Body.String())
	if want := []string{"fi_collector_usage_events_enabled", "fi_collector_start_time_seconds",
		"fi_collector_session_id_non_scalar_total",
		"fi_collector_writer_dead_letter_write_failures_total", "fi_collector_writer_rows_lost_total",
		"fi_collector_writer_rows_accepted_total", "fi_collector_writer_rows_inserted_total",
		"fi_collector_writer_rows_dead_lettered_total", "fi_collector_writer_curated_rows_dead_lettered_total",
		"fi_collector_writer_curated_rows_lost_total", "fi_collector_auth_enabled",
		"fi_collector_auth_http_refused_invalid_key_total", "fi_collector_auth_http_refused_expired_key_total",
		"fi_collector_auth_http_refused_missing_credentials_total",
		"fi_collector_auth_grpc_refused_invalid_key_total", "fi_collector_auth_grpc_refused_expired_key_total",
		"fi_collector_auth_grpc_refused_missing_credentials_total"}; !slices.Equal(order, want) {
		t.Fatalf("series = %v, want %v", order, want)
	}
	for _, name := range []string{"fi_collector_writer_dead_letter_write_failures_total", "fi_collector_writer_rows_lost_total"} {
		if metrics[name].value != 0 {
			t.Fatalf("%s = %v, want 0 for an idle writer", name, metrics[name].value)
		}
	}
	if metrics["fi_collector_usage_events_enabled"].value != 0 {
		t.Fatalf("enabled = %v, want 0", metrics["fi_collector_usage_events_enabled"].value)
	}
	if got := metrics["fi_collector_start_time_seconds"].value; got != float64(processStart.Unix()) || got <= 0 {
		t.Fatalf("start time = %v, want %d", got, processStart.Unix())
	}
}

// authRouterStub is the authenticator as adminHandler receives it: a
// routingReporter that also reports the auth refusal counters.
type authRouterStub struct{ snapshot auth.AuthSnapshot }

func (authRouterStub) RoutingSnapshot() auth.RoutingSnapshot { return auth.RoutingSnapshot{} }
func (r authRouterStub) AuthSnapshot() auth.AuthSnapshot     { return r.snapshot }

// The auth refusal counters reach the real /metrics by transport and reason,
// with usage events disabled too.
func TestMetricsReportAuthRefusals(t *testing.T) {
	writer, err := chwriter.New(chwriter.Config{URL: "http://127.0.0.1:1", DeadLetterFile: t.TempDir() + "/dl.jsonl"})
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	router := authRouterStub{auth.AuthSnapshot{Enabled: true,
		HTTP: auth.RefusalCounts{InvalidKey: 7, ExpiredKey: 2, MissingCredentials: 5},
		GRPC: auth.RefusalCounts{InvalidKey: 3, MissingCredentials: 4}}}
	rec := httptest.NewRecorder()
	adminHandler(writer, router, nil, nil).ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/metrics", nil))
	metrics, _ := parseExposition(t, rec.Body.String())
	for name, want := range map[string]float64{
		"fi_collector_auth_enabled":                                1,
		"fi_collector_auth_http_refused_invalid_key_total":         7,
		"fi_collector_auth_http_refused_expired_key_total":         2,
		"fi_collector_auth_http_refused_missing_credentials_total": 5,
		"fi_collector_auth_grpc_refused_invalid_key_total":         3,
		"fi_collector_auth_grpc_refused_expired_key_total":         0,
		"fi_collector_auth_grpc_refused_missing_credentials_total": 4,
	} {
		if got, ok := metrics[name]; !ok || got.value != want {
			t.Errorf("%s = %+v, want %v", name, got, want)
		}
	}
}

// With auth disabled main passes a nil *auth.Authenticator, which is a non-nil
// routingReporter: /metrics then reports auth disabled and every refusal
// counter as 0, as it does with no reporter at all.
func TestMetricsAuthDisabledWritesZeros(t *testing.T) {
	writer, err := chwriter.New(chwriter.Config{URL: "http://127.0.0.1:1", DeadLetterFile: t.TempDir() + "/dl.jsonl"})
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	var disabled *auth.Authenticator
	for _, router := range []routingReporter{nil, disabled, routingStub{}} {
		rec := httptest.NewRecorder()
		adminHandler(writer, router, nil, nil).ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/metrics", nil))
		metrics, _ := parseExposition(t, rec.Body.String())
		for _, name := range []string{"fi_collector_auth_enabled",
			"fi_collector_auth_http_refused_invalid_key_total", "fi_collector_auth_http_refused_expired_key_total",
			"fi_collector_auth_http_refused_missing_credentials_total",
			"fi_collector_auth_grpc_refused_invalid_key_total", "fi_collector_auth_grpc_refused_expired_key_total",
			"fi_collector_auth_grpc_refused_missing_credentials_total"} {
			if got, ok := metrics[name]; !ok || got.value != 0 {
				t.Errorf("router %T: %s = %+v, want 0", router, name, got)
			}
		}
	}
}

// /metrics answers 200 while /healthz answers 503 for an unhealthy writer.
func TestMetricsServedWhileHealthUnhealthy(t *testing.T) {
	clickhouse := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		http.Error(w, "refused", http.StatusBadRequest)
	}))
	defer clickhouse.Close()
	writer, err := chwriter.New(chwriter.Config{URL: clickhouse.URL, DeadLetterFile: t.TempDir() + "/dl.jsonl"})
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	// More than 100 batches, over half of them failed: /healthz reports 503.
	for i := 0; i < 101; i++ {
		if err := writer.Insert(t.Context(), []map[string]any{{"n": i}}); err == nil {
			t.Fatal("a refused insert succeeded")
		}
	}
	handler := adminHandler(writer, nil, nil, usageStub{Queued: 1, Written: 2, Failed: 3, Dropped: 4})

	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/healthz", nil))
	if rec.Code != http.StatusServiceUnavailable || !strings.Contains(rec.Body.String(), `"status":"unhealthy"`) {
		t.Fatalf("/healthz = %d %s, want 503 unhealthy", rec.Code, rec.Body.String())
	}
	// Every refused batch was dead-lettered, so nothing was lost and the body
	// is not degraded.
	if strings.Contains(rec.Body.String(), `"degraded`) {
		t.Fatalf("/healthz degraded without loss: %s", rec.Body.String())
	}

	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/metrics", nil))
	if rec.Code != http.StatusOK || rec.Header().Get("Content-Type") != metricsContentType {
		t.Fatalf("/metrics = %d %q while /healthz is 503", rec.Code, rec.Header().Get("Content-Type"))
	}
	metrics, _ := parseExposition(t, rec.Body.String())
	for name, want := range map[string]float64{
		"fi_collector_usage_events_enabled":       1,
		"fi_collector_usage_events_dropped_total": 4,
		"fi_collector_usage_events_failed_total":  3,
		"fi_collector_usage_events_written_total": 2,
		"fi_collector_usage_queue_depth":          1,
		"fi_collector_start_time_seconds":         float64(processStart.Unix()),
		// Every refused batch was dead-lettered: nothing lost.
		"fi_collector_writer_dead_letter_write_failures_total": 0,
		"fi_collector_writer_rows_lost_total":                  0,
	} {
		if got, ok := metrics[name]; !ok || got.value != want {
			t.Errorf("%s = %+v, want %v", name, got, want)
		}
	}
}

// When the dead-letter writes fail, /metrics and /healthz report the failed
// writes and the rows lost.
func TestMetricsAndHealthReportDeadLetterLoss(t *testing.T) {
	clickhouse := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		http.Error(w, "refused", http.StatusBadRequest)
	}))
	defer clickhouse.Close()
	// A directory cannot be opened as the dead-letter file.
	writer, err := chwriter.New(chwriter.Config{URL: clickhouse.URL, DeadLetterFile: t.TempDir()})
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	for i := 0; i < 3; i++ {
		if err := writer.Insert(t.Context(), []map[string]any{{"n": i}, {"n": i + 100}}); err == nil {
			t.Fatal("a refused insert succeeded")
		}
	}
	handler := adminHandler(writer, nil, nil, nil)

	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/metrics", nil))
	metrics, _ := parseExposition(t, rec.Body.String())
	for name, want := range map[string]float64{
		"fi_collector_writer_dead_letter_write_failures_total": 3,
		"fi_collector_writer_rows_lost_total":                  6,
	} {
		if got, ok := metrics[name]; !ok || got.kind != "counter" || got.value != want {
			t.Errorf("%s = %+v, want counter %v", name, got, want)
		}
	}

	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/healthz", nil))
	var body struct {
		Stats chwriter.Stats `json:"stats"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatal(err)
	}
	if body.Stats.DeadLetterWriteFailures != 3 || body.Stats.RowsLost != 6 || body.Stats.RowsDeadLettered != 0 {
		t.Fatalf("/healthz stats = %+v, want 3 failed dead-letter writes, 6 rows lost", body.Stats)
	}
	for _, key := range []string{`"DeadLetterWriteFailures":3`, `"RowsLost":6`} {
		if !strings.Contains(rec.Body.String(), key) {
			t.Errorf("/healthz lacks %s: %s", key, rec.Body.String())
		}
	}
	// 3 of 3 batches failed: the status code stays 200 and only the body is
	// degraded.
	if rec.Code != http.StatusOK {
		t.Fatalf("/healthz = %d with lost rows, want 200: %s", rec.Code, rec.Body.String())
	}
	for _, key := range []string{`"status":"ok"`, `"degraded":true`, `"degraded_reasons":["rows_lost","dead_letter_write_failures"]`} {
		if !strings.Contains(rec.Body.String(), key) {
			t.Errorf("/healthz lacks %s: %s", key, rec.Body.String())
		}
	}
}

// One lost row is enough to mark the real /healthz degraded, and the status
// code stays 200.
func TestHealthDegradedOnOneLostRow(t *testing.T) {
	clickhouse := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		http.Error(w, "refused", http.StatusBadRequest)
	}))
	defer clickhouse.Close()
	// A directory cannot be opened as the dead-letter file.
	writer, err := chwriter.New(chwriter.Config{URL: clickhouse.URL, DeadLetterFile: t.TempDir()})
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	if err := writer.Insert(t.Context(), []map[string]any{{"n": 1}}); err == nil {
		t.Fatal("a refused insert succeeded")
	}
	rec := httptest.NewRecorder()
	adminHandler(writer, nil, nil, nil).ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/healthz", nil))
	// The setup must have lost exactly one row in one failed dead-letter write.
	for _, key := range []string{`"RowsLost":1,`, `"DeadLetterWriteFailures":1,`} {
		if !strings.Contains(rec.Body.String(), key) {
			t.Fatalf("/healthz lacks %s: %s", key, rec.Body.String())
		}
	}
	if rec.Code != http.StatusOK {
		t.Fatalf("/healthz = %d with one lost row, want 200: %s", rec.Code, rec.Body.String())
	}
	for _, key := range []string{`"status":"ok"`, `"degraded":true`, `"degraded_reasons":["rows_lost","dead_letter_write_failures"]`} {
		if !strings.Contains(rec.Body.String(), key) {
			t.Errorf("/healthz lacks %s: %s", key, rec.Body.String())
		}
	}
}

// The rows the server counts as accepted appear on the real /metrics.
func TestMetricsReportAcceptedRows(t *testing.T) {
	writer, err := chwriter.New(chwriter.Config{URL: "http://127.0.0.1:1", DeadLetterFile: t.TempDir() + "/dl.jsonl"})
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	writer.CountAccepted(3)
	writer.CountAccepted(4)
	writer.CountAccepted(0)
	rec := httptest.NewRecorder()
	adminHandler(writer, nil, nil, nil).ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/metrics", nil))
	metrics, _ := parseExposition(t, rec.Body.String())
	if got, ok := metrics["fi_collector_writer_rows_accepted_total"]; !ok || got.kind != "counter" || got.value != 7 {
		t.Fatalf("fi_collector_writer_rows_accepted_total = %+v, want counter 7", got)
	}
}
