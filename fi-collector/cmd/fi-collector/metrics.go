package main

import (
	"bytes"
	"io"
	"maps"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"github.com/future-agi/future-agi/fi-collector/pkg/normalization"
	"github.com/future-agi/future-agi/fi-collector/pkg/server"
	"github.com/future-agi/future-agi/fi-collector/pkg/tdbwriter"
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

// writeAuthMetrics writes the auth enabled gauge and the auth refusal counters
// by transport and reason. They are always written: 0 while auth is disabled.
func writeAuthMetrics(w io.Writer, a auth.AuthSnapshot) {
	enabled := "0"
	if a.Enabled {
		enabled = "1"
	}
	writeMetric(w, "fi_collector_auth_enabled", "gauge",
		"1 when the collector checks API keys, 0 when auth is disabled and the auth refusal counters stay 0.", enabled)
	for _, t := range []struct {
		name, kind, refused string
		counts              auth.RefusalCounts
	}{
		{"http", "HTTP requests", "401", a.HTTP},
		{"grpc", "gRPC calls", "UNAUTHENTICATED", a.GRPC},
	} {
		writeMetric(w, "fi_collector_auth_"+t.name+"_refused_invalid_key_total", "counter",
			t.kind+" refused with "+t.refused+" during initial authentication because the presented key pair was not accepted for collector ingestion, including disallowed key types. Expiry refusals are counted separately.",
			strconv.FormatInt(t.counts.InvalidKey, 10))
		writeMetric(w, "fi_collector_auth_"+t.name+"_refused_expired_key_total", "counter",
			t.kind+" refused with "+t.refused+" during initial authentication because the API key has expired, since the process started.",
			strconv.FormatInt(t.counts.ExpiredKey, 10))
		writeMetric(w, "fi_collector_auth_"+t.name+"_refused_missing_credentials_total", "counter",
			t.kind+" refused with "+t.refused+" during initial authentication because the API key or the secret is missing, since the process started.",
			strconv.FormatInt(t.counts.MissingCredentials, 10))
	}
}

// writeMetrics renders the admin /metrics body. stats are the span writer's
// counters and authStats the auth refusal counters, always written. usage is
// nil when usage events are disabled: the enabled gauge is then 0 and no usage
// series is written. snapshots carries the writer's synchronized queue and
// timing observations when it is available.
func writeMetrics(w io.Writer, stats tdbwriter.Stats, authStats auth.AuthSnapshot, usage usageReporter, start time.Time, snapshots ...tdbwriter.WriterMetrics) {
	var writerMetrics tdbwriter.WriterMetrics
	if len(snapshots) > 0 {
		writerMetrics = snapshots[0]
	}
	enabled := "0"
	if usage != nil {
		enabled = "1"
	}
	writeMetric(w, "fi_collector_usage_events_enabled", "gauge",
		"1 when the collector writes usage events, 0 when usage events are disabled.", enabled)
	writeMetric(w, "fi_collector_start_time_seconds", "gauge",
		"Start time of the collector process since the Unix epoch, in seconds.",
		strconv.FormatInt(start.Unix(), 10))
	writeMetric(w, "fi_collector_quota_checks_failed_open_total", "counter",
		"Quota checks admitted without enforcing usage caps because the Redis usage counter store did not answer, since the process started.",
		strconv.FormatUint(auth.QuotaChecksFailedOpen(), 10))
	writeMetric(w, "fi_collector_session_id_non_scalar_total", "counter",
		"Span session.id values that were a list or a map and were read as no session since the process started.",
		strconv.FormatUint(normalization.NonScalarSessionIDs(), 10))
	writeMetric(w, "fi_collector_writer_dead_letter_write_failures_total", "counter",
		"Span dead-letter file writes that failed since the process started.",
		strconv.FormatUint(stats.DeadLetterWriteFailures, 10))
	writeMetric(w, "fi_collector_writer_rows_lost_total", "counter",
		"Span rows neither confirmed inserted nor durably dead-lettered since the process started.",
		strconv.FormatUint(stats.RowsLost, 10))
	writeMetric(w, "fi_collector_writer_rows_accepted_total", "counter",
		"Span rows acknowledged to clients and parked for the writer since the process started.",
		strconv.FormatUint(stats.RowsAccepted, 10))
	writeMetric(w, "fi_collector_writer_rows_inserted_total", "counter",
		"Span rows whose insert TrajectDB answered with success since the process started.",
		strconv.FormatUint(stats.RowsInserted, 10))
	writeMetric(w, "fi_collector_writer_rows_dead_lettered_total", "counter",
		"Span rows written to the dead-letter file since the process started.",
		strconv.FormatUint(stats.RowsDeadLettered, 10))
	writeMetric(w, "fi_collector_writer_batches_inserted_total", "counter",
		"Number of TrajectDB span batches whose insert completed successfully since the process started.",
		strconv.FormatUint(stats.BatchesInserted, 10))
	writeMetric(w, "fi_collector_writer_batches_retried_total", "counter",
		"Number of TrajectDB span batch retry attempts since the process started.",
		strconv.FormatUint(stats.BatchesRetried, 10))
	writeMetric(w, "fi_collector_writer_batches_failed_total", "counter",
		"Number of TrajectDB span batches that ended without a confirmed insert since the process started.",
		strconv.FormatUint(stats.BatchesFailed, 10))
	writeMetric(w, "fi_collector_writer_queue_depth", "gauge",
		"Span rows accepted by the writer and waiting to begin a TrajectDB flush.",
		strconv.FormatUint(writerMetrics.QueueDepth, 10))
	writeMetric(w, "fi_collector_writer_last_batch_flush_duration_seconds", "gauge",
		"Duration in seconds of the most recent TrajectDB span batch flush.",
		strconv.FormatFloat(writerMetrics.LastBatchFlushDurationSeconds, 'f', -1, 64))
	writeMetric(w, "fi_collector_writer_ingest_lag_seconds", "gauge",
		"Age in seconds of the oldest pending span row while rows are queued, or the age captured when the most recent non-empty flush began; 0 when idle or empty.",
		strconv.FormatFloat(writerMetrics.IngestLagSeconds, 'f', -1, 64))
	writeMetric(w, "fi_collector_writer_curated_rows_dead_lettered_total", "counter",
		"Curated rows written to the curated dead-letter file since the process started.",
		strconv.FormatUint(stats.CuratedRowsDeadLettered, 10))
	writeMetric(w, "fi_collector_writer_curated_rows_lost_total", "counter",
		"Curated rows whose insert and dead-letter write both failed since the process started.",
		strconv.FormatUint(stats.CuratedRowsLost, 10))
	writeMetric(w, "fi_collector_deleted_trace_lookup_failures_total", "counter",
		"Lookups of the deleted traces that got no answer since the process started; late spans of a deleted trace are stored again meanwhile.",
		strconv.FormatUint(stats.DeletedTraceLookupFailures, 10))
	// Before the usage series: with usage events disabled they are not written.
	writeAuthMetrics(w, authStats)
	if usage == nil {
		return
	}
	s := usage.UsageSnapshot()
	writeMetric(w, "fi_collector_usage_events_dropped_total", "counter",
		"Usage events dropped before reaching Redis since the process started.", strconv.FormatUint(s.Dropped, 10))
	writeMetric(w, "fi_collector_usage_events_failed_total", "counter",
		"Usage events lost after a failed Redis write since the process started.", strconv.FormatUint(s.Failed, 10))
	writeMetric(w, "fi_collector_usage_events_kept", "gauge",
		"Usage events that Redis did not take, waiting to be sent again.", strconv.Itoa(s.Kept))
	writeMetric(w, "fi_collector_usage_events_written_total", "counter",
		"Usage events written to Redis since the process started.", strconv.FormatUint(s.Written, 10))
	writeMetric(w, "fi_collector_usage_queue_depth", "gauge",
		"Usage events waiting in the write queue, excluding the batch in flight.", strconv.Itoa(s.Queued))
}

type piiReporter interface {
	PIIScrubMetrics() (server.PIIScrubStats, map[string]server.PIIScrubProjectStats)
}

func writePIIMetrics(w io.Writer, p server.PIIScrubStats) {
	counter := func(name, help string, n int64) {
		writeMetric(w, "fi_collector_pii_"+name+"_total", "counter", help, strconv.FormatInt(n, 10))
	}
	counter("scrubbed_spans", "Accepted spans scanned for redaction.", p.ScrubbedSpans)
	counter("dropped_spans", "Spans reported through partial success for an unresolved project setting.", p.DroppedSpans)
	counter("dropped_metadata", "Flattened metadata entries omitted at the map rename limit.", p.DroppedMetadata)
	counter("dropped_identities", "End-user identities omitted at the map rename limit, for a structured ID refused under a project key, or for disagreeing user.id.type values.", p.DroppedIdentities)
	counter("unscannable_values", "Values masked because they could not be scanned.", p.UnscannableValues)
	const masks = "fi_collector_pii_masked_values_total"
	_, _ = io.WriteString(w, "# HELP "+masks+" Unscannable values in accepted requests by reason.\n# TYPE "+masks+" counter\n")
	sample := func(reason string, n int64) {
		_, _ = io.WriteString(w, masks+`{reason="`+reason+`"} `+strconv.FormatInt(n, 10)+"\n")
	}
	sample("budget", p.BudgetMasks)
	sample("value_cap", p.ValueCapMasks)
	sample("other", p.UnscannableValues-p.BudgetMasks-p.ValueCapMasks)
	counter("refusals", "Requests refused because of redaction or unresolved settings.", p.Refusals)
	counter("stale_redacts", "Project decisions to redact because an off reading was too old.", p.StaleRedacts)
	counter("grace_passes", "Project decisions to use a known off setting within the failed-read grace interval.", p.GracePasses)
	counter("never_read_refusals", "Retryable refusals because a project had no settings reading and no project could be accepted.", p.NeverReadRefusals)
}

// Only the authenticated routing ID (or the bounded overflow bucket) labels
// these samples. The metrics snapshot owns its data; rendering holds no lock.
func writePIIProjectMetrics(w io.Writer, projects map[string]server.PIIScrubProjectStats) {
	if len(projects) == 0 {
		return
	}
	ids := slices.Sorted(maps.Keys(projects))
	escape := strings.NewReplacer(`\`, `\\`, `"`, `\"`, "\n", `\n`)
	counter := func(suffix, help string, get func(server.PIIScrubProjectStats) int64) {
		name := "fi_collector_pii_project_" + suffix + "_total"
		_, _ = io.WriteString(w, "# HELP "+name+" "+help+"\n# TYPE "+name+" counter\n")
		for _, id := range ids {
			_, _ = io.WriteString(w, name+`{project_id="`+escape.Replace(id)+`"} `+strconv.FormatInt(get(projects[id]), 10)+"\n")
		}
	}
	counter("scrubbed_spans", "Accepted spans scanned for redaction by project.", func(p server.PIIScrubProjectStats) int64 { return p.ScrubbedSpans })
	counter("dropped_spans", "Spans rejected through partial success by project.", func(p server.PIIScrubProjectStats) int64 { return p.DroppedSpans })
	counter("dropped_metadata", "Flattened metadata entries omitted at the map rename limit by project.", func(p server.PIIScrubProjectStats) int64 { return p.DroppedMetadata })
	counter("dropped_identities", "End-user identities omitted at the map rename limit, for a structured ID refused under a project key, or for disagreeing user.id.type values by project.", func(p server.PIIScrubProjectStats) int64 { return p.DroppedIdentities })
	counter("unscannable_values", "Values masked because scanning failed by project.", func(p server.PIIScrubProjectStats) int64 { return p.UnscannableValues })
	counter("stale_redacts", "Decisions to redact an aged off reading by project.", func(p server.PIIScrubProjectStats) int64 { return p.StaleRedacts })
	counter("grace_passes", "Decisions to pass within the failed-read grace interval by project.", func(p server.PIIScrubProjectStats) int64 { return p.GracePasses })
	counter("refusals", "Refusals attributed to an unresolved project setting.", func(p server.PIIScrubProjectStats) int64 { return p.Refusals })
}

func isBusyRejectionKey(key string) bool {
	return strings.HasSuffix(key, "/503") || strings.HasSuffix(key, "/Unavailable")
}

func writeIngestMetrics(w io.Writer, ingest server.IngestStats) {
	var busyTotal int64
	for k, n := range ingest.Rejected {
		if isBusyRejectionKey(k) {
			busyTotal += n
		}
	}
	writeMetric(w, "fi_collector_busy_refusals_total", "counter",
		"OTLP requests refused as busy (HTTP 503 or gRPC Unavailable) since the process started.",
		strconv.FormatInt(busyTotal, 10))
	if len(ingest.Rejected) == 0 {
		return
	}
	keys := slices.Sorted(maps.Keys(ingest.Rejected))
	escape := strings.NewReplacer(`\`, `\\`, `"`, `\"`, "\n", `\n`)
	const name = "fi_collector_ingest_rejected_total"
	_, _ = io.WriteString(w, "# HELP "+name+" Refused OTLP ingest requests by transport/reason/status since the process started.\n# TYPE "+name+" counter\n")
	for _, k := range keys {
		_, _ = io.WriteString(w, name+`{reason="`+escape.Replace(k)+`"} `+strconv.FormatInt(ingest.Rejected[k], 10)+"\n")
	}
}

// metricsHandler serves writeMetrics. It always answers 200: a scrape reports
// the writer and usage counters even while /healthz reports the writer
// unhealthy. A nil writer reports its counters as 0; a nil authStats reports
// auth disabled.
func metricsHandler(writer *tdbwriter.Writer, authStats authReporter, usage usageReporter, pii piiReporter) http.HandlerFunc {
	return func(rw http.ResponseWriter, _ *http.Request) {
		var stats tdbwriter.Stats
		if writer != nil {
			stats = writer.Snapshot()
		}
		var authSnap auth.AuthSnapshot
		if authStats != nil {
			authSnap = authStats.AuthSnapshot()
		}
		var body bytes.Buffer
		var writerMetrics tdbwriter.WriterMetrics
		if writer != nil {
			writerMetrics = writer.MetricsSnapshot()
		}
		writeMetrics(&body, stats, authSnap, usage, processStart, writerMetrics)
		var totals server.PIIScrubStats
		var projects map[string]server.PIIScrubProjectStats
		if pii != nil {
			totals, projects = pii.PIIScrubMetrics()
		}
		writePIIMetrics(&body, totals)
		writePIIProjectMetrics(&body, projects)
		var ingest server.IngestStats
		if ir, ok := pii.(ingestReporter); ok && ir != nil {
			ingest = ir.IngestStats()
		}
		writeIngestMetrics(&body, ingest)
		rw.Header().Set("Content-Type", metricsContentType)
		rw.WriteHeader(http.StatusOK)
		_, _ = rw.Write(body.Bytes())
	}
}
