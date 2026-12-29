package server

import (
	"context"
	"fmt"
	"strings"
	"testing"
	"time"

	chexp "github.com/future-agi/future-agi/fi-collector/exporter/clickhouse25exporter"
	"github.com/future-agi/future-agi/fi-collector/pkg/curatedwriter"
	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

// projectVersionSpan is one LLM span as the collector's auth stamp leaves it:
// stamp is the resolved fi.project_version_id (empty for an unversioned
// resource). The producer's raw project_version_id is always present and must
// never reach the column.
func projectVersionSpan(name string, spanID byte, stamp string) ptrace.Traces {
	traces := ptrace.NewTraces()
	rs := traces.ResourceSpans().AppendEmpty()
	res := rs.Resource().Attributes()
	res.PutStr("service.name", "project-version-it")
	res.PutStr("fi.project_id", "66666666-6666-4666-8666-666666666666")
	res.PutStr("fi.org_id", "77777777-7777-4777-8777-777777777777")
	res.PutStr("fi.semconv", "openinference")
	res.PutStr("project_version_id", "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
	if stamp != "" {
		res.PutStr("fi.project_version_id", stamp)
	}
	sp := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	sp.SetTraceID([16]byte{0x70, 0x76, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, spanID})
	sp.SetSpanID([8]byte{0x70, 0x76, 0, 0, 0, 0, 0, spanID})
	sp.SetName(name)
	sp.SetStartTimestamp(pcommon.NewTimestampFromTime(time.Now().Add(-time.Second)))
	sp.SetEndTimestamp(pcommon.NewTimestampFromTime(time.Now()))
	sp.Status().SetCode(ptrace.StatusCodeOk)
	sp.Attributes().PutStr("openinference.span.kind", "LLM")
	return traces
}

// TestClickHouseProjectVersionLandsInSpansAndTracesRows writes spans through
// the exporter's converter and the chwriter into the canonical spans table on
// a real ClickHouse, and the root's trace through the curated writer into the
// traces table, then reads project_version_id back from both: the resolved
// stamp lands in the rows, an unversioned (observe) resource leaves them NULL,
// and the producer's own project_version_id is never promoted.
func TestClickHouseProjectVersionLandsInSpansAndTracesRows(t *testing.T) {
	e := requireLiveTrajectoryEnv(t)
	db := "pv_it_" + e.suffix
	observedDatabases(t, e.origin, db)
	tracesDDL, _, found := strings.Cut(observedDDL(t, "schema", "015_traces_and_trace_dict.sql"), ";")
	if !found || !strings.Contains(tracesDDL, "CREATE TABLE IF NOT EXISTS traces") {
		t.Fatal("015 no longer starts with the traces table")
	}
	observedLocalSQL(t, e.origin, db, tracesDDL)
	w := e.writer(t, db, "", "")
	curated := curatedwriter.New(w)

	const resolved = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
	for i, tc := range []struct{ name, stamp, want string }{
		{"pv-it-versioned", resolved, resolved},
		{"pv-it-observe-unversioned", "", "NULL"},
	} {
		rows, ids, err := chexp.ConvertWithIdentities(context.Background(), projectVersionSpan(tc.name, byte(i+1), tc.stamp), nil)
		if err != nil || len(rows) != 1 || len(ids.Traces()) != 1 {
			t.Fatalf("%s: convert rows=%d err=%v", tc.name, len(rows), err)
		}
		if err := w.Insert(context.Background(), rows); err != nil {
			t.Fatalf("%s: insert: %v", tc.name, err)
		}
		if err := curated.Write(context.Background(), ids, time.Now().UTC()); err != nil {
			t.Fatalf("%s: traces insert: %v", tc.name, err)
		}
		traceID, _ := rows[0]["trace_id"].(string)
		for table, query := range map[string]string{
			"spans":  fmt.Sprintf("SELECT ifNull(toString(project_version_id), 'NULL') FROM spans FINAL WHERE name = '%s'", tc.name),
			"traces": fmt.Sprintf("SELECT ifNull(toString(project_version_id), 'NULL') FROM traces FINAL WHERE id = toUUID('%s')", traceID),
		} {
			var got string
			for deadline := time.Now().Add(10 * time.Second); got == "" && time.Now().Before(deadline); time.Sleep(200 * time.Millisecond) {
				got = strings.TrimSpace(observedLocalSQL(t, e.origin, db, query))
			}
			if got != tc.want {
				t.Errorf("%s: stored %s project_version_id = %q, want %q", tc.name, table, got, tc.want)
			}
		}
	}
	if stats := w.Snapshot(); stats.RowsDeadLettered != 0 {
		t.Fatalf("writer dead-lettered rows: %+v", stats)
	}
}
