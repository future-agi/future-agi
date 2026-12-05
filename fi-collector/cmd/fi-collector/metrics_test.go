package main

import (
	"bytes"
	"io"
	"net/http"
	"net/http/httptest"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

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
	writeMetrics(&buf, usageStub{Queued: 7, Written: 12345678901, Failed: 3, Dropped: 5}, time.Unix(1700000000, 250_000_000))
	if buf.String() != goldenMetrics {
		t.Fatalf("/metrics body:\n%s\nwant:\n%s", buf.String(), goldenMetrics)
	}
	metrics, order := parseExposition(t, buf.String())
	want := map[string]parsedMetric{
		"fi_collector_usage_events_enabled":       {kind: "gauge", value: 1},
		"fi_collector_start_time_seconds":         {kind: "gauge", value: 1700000000},
		"fi_collector_usage_events_dropped_total": {kind: "counter", value: 5},
		"fi_collector_usage_events_failed_total":  {kind: "counter", value: 3},
		"fi_collector_usage_events_written_total": {kind: "counter", value: 12345678901},
		"fi_collector_usage_queue_depth":          {kind: "gauge", value: 7},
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
// usageReporter: /metrics then reports usage events off and nothing else.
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
	if want := []string{"fi_collector_usage_events_enabled", "fi_collector_start_time_seconds"}; !slices.Equal(order, want) {
		t.Fatalf("series = %v, want %v", order, want)
	}
	if metrics["fi_collector_usage_events_enabled"].value != 0 {
		t.Fatalf("enabled = %v, want 0", metrics["fi_collector_usage_events_enabled"].value)
	}
	if got := metrics["fi_collector_start_time_seconds"].value; got != float64(processStart.Unix()) || got <= 0 {
		t.Fatalf("start time = %v, want %d", got, processStart.Unix())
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
	} {
		if got, ok := metrics[name]; !ok || got.value != want {
			t.Errorf("%s = %+v, want %v", name, got, want)
		}
	}
}
