package main

import (
	"bytes"
	"io"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
)

// metricsContentType is the Prometheus text exposition format, version 0.0.4.
const metricsContentType = "text/plain; version=0.0.4; charset=utf-8"

// processStart is when the collector process started, for
// fi_collector_start_time_seconds. It is the same value the usage loss line
// reports.
var processStart = auth.ProcessStart

// helpEscaper escapes HELP text as the exposition format requires: a
// backslash as \\ and a line feed as \n.
var helpEscaper = strings.NewReplacer(`\`, `\\`, "\n", `\n`)

// writeMetric writes one unlabelled series with its HELP and TYPE lines.
func writeMetric(w io.Writer, name, kind, help, value string) {
	_, _ = io.WriteString(w, "# HELP "+name+" "+helpEscaper.Replace(help)+"\n# TYPE "+name+" "+kind+"\n"+name+" "+value+"\n")
}

// writeMetrics renders the admin /metrics body. usage is nil when usage events
// are disabled: the enabled gauge is then 0 and no usage series is written.
func writeMetrics(w io.Writer, usage usageReporter, start time.Time) {
	enabled := "0"
	if usage != nil {
		enabled = "1"
	}
	writeMetric(w, "fi_collector_usage_events_enabled", "gauge",
		"1 when the collector writes usage events, 0 when usage events are disabled.", enabled)
	writeMetric(w, "fi_collector_start_time_seconds", "gauge",
		"Start time of the collector process since the Unix epoch, in seconds.",
		strconv.FormatInt(start.Unix(), 10))
	if usage == nil {
		return
	}
	s := usage.UsageSnapshot()
	writeMetric(w, "fi_collector_usage_events_dropped_total", "counter",
		"Usage events dropped before reaching Redis since the process started.", strconv.FormatUint(s.Dropped, 10))
	writeMetric(w, "fi_collector_usage_events_failed_total", "counter",
		"Usage events whose Redis write failed since the process started.", strconv.FormatUint(s.Failed, 10))
	writeMetric(w, "fi_collector_usage_events_written_total", "counter",
		"Usage events written to Redis since the process started.", strconv.FormatUint(s.Written, 10))
	writeMetric(w, "fi_collector_usage_queue_depth", "gauge",
		"Usage events waiting in the write queue, excluding the batch in flight.", strconv.Itoa(s.Queued))
}

// metricsHandler serves writeMetrics. It always answers 200: a scrape reports
// the usage counters even while /healthz reports the writer unhealthy.
func metricsHandler(usage usageReporter) http.HandlerFunc {
	return func(rw http.ResponseWriter, _ *http.Request) {
		var body bytes.Buffer
		writeMetrics(&body, usage, processStart)
		rw.Header().Set("Content-Type", metricsContentType)
		rw.WriteHeader(http.StatusOK)
		_, _ = rw.Write(body.Bytes())
	}
}
