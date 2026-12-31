package server

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/exporter/trajectdbexporter"
	"github.com/future-agi/future-agi/fi-collector/internal/tdbtest"
	"github.com/future-agi/future-agi/fi-collector/pkg/curatedwriter"
	"github.com/future-agi/future-agi/fi-collector/pkg/tdbwriter"
	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

// drainNamed drains two spans of two traces that name a simulation call, one
// trace deleted, and returns the inserts in order and the dead-letter directory.
func drainNamed(t *testing.T, provenanceStatus int) (inserts []string, bodies map[string]string, dir string) {
	t.Helper()
	const project = "11111111-1111-1111-1111-111111111111"
	var mu sync.Mutex
	bodies = map[string]string{}
	db := tdbtest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		_, into, _ := strings.Cut(r.URL.Query().Get("query"), "INTO ")
		table, _, _ := strings.Cut(into, " ")
		mu.Lock()
		defer mu.Unlock()
		inserts = append(inserts, table)
		bodies[table] += string(body)
		if table == curatedwriter.TableProvenance {
			w.WriteHeader(provenanceStatus)
		}
	}))
	defer db.Close()
	dir = t.TempDir()
	writer, err := tdbwriter.New(tdbwriter.Config{
		URL: db.URL, MaxRetries: 1, InitialBackoff: time.Millisecond, MaxBackoff: time.Millisecond,
		RequestTimeout: 2 * time.Second, DeadLetterFile: filepath.Join(dir, "dl.jsonl"),
	})
	if err != nil {
		t.Fatal(err)
	}
	s := New(Config{}, writer, nil, nil, nil, WithDeletedTraceLookup(&stubDeletedTraceLookup{
		deleted: map[string]map[string]bool{project: {"gone": true}},
	}))
	for _, trace := range []string{"live", "gone"} {
		ids := curatedwriter.NewBatch()
		ids.AddProvenance(curatedwriter.Provenance{ProjectID: project, TraceID: trace, SpanID: "s", CallLinks: []string{"c-1"}})
		s.enqueue([]map[string]any{{"project_id": project, "trace_id": trace, "id": "s"}}, ids)
	}
	s.drainNow(context.Background())
	mu.Lock()
	defer mu.Unlock()
	return inserts, bodies, dir
}

func TestDrainRecordsNamesBeforeTheSpans(t *testing.T) {
	inserts, bodies, _ := drainNamed(t, http.StatusOK)
	if want := []string{curatedwriter.TableProvenance, "spans"}; !reflect.DeepEqual(inserts, want) {
		t.Fatalf("inserts %v, want %v", inserts, want)
	}
	var row map[string]any
	// One line: the deleted trace's row would bring its names back.
	if err := json.Unmarshal([]byte(bodies[curatedwriter.TableProvenance]), &row); err != nil {
		t.Fatalf("not one row: %v", err)
	}
	want := map[string]any{
		"project_id": "11111111-1111-1111-1111-111111111111", "trace_id": "live", "span_id": "s",
		"call_links": []any{"c-1"}, "provider_call_id": "", "simulation_origin": 0.0,
		"run_ids": []any{}, "run_test_ids": []any{},
	}
	if !reflect.DeepEqual(row, want) {
		t.Errorf("row %v, want %v", row, want)
	}
}

// The names of a span's first state are still there once its second state, sent
// without them, has replaced it. Needs tdbtest.BinaryEnv.
func TestNamesOutliveAnOverwriteLive(t *testing.T) {
	db := tdbtest.StartWithSchema(t)
	writer, err := tdbwriter.New(tdbwriter.Config{URL: db.URL, RequestTimeout: 10 * time.Second, DeadLetterFile: filepath.Join(t.TempDir(), "dl.jsonl")})
	if err != nil {
		t.Fatal(err)
	}
	s := New(Config{}, writer, nil, nil, nil, WithDeletedTraceLookup(writer))
	send := func(attributes map[string]any) {
		t.Helper()
		traces := ptrace.NewTraces()
		rs := traces.ResourceSpans().AppendEmpty()
		rs.Resource().Attributes().PutStr("fi.project_id", "11111111-1111-1111-1111-111111111111")
		span := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
		span.SetTraceID([16]byte{7})
		span.SetSpanID([8]byte{8})
		span.SetStartTimestamp(pcommon.NewTimestampFromTime(time.Now()))
		if err := span.Attributes().FromRaw(attributes); err != nil {
			t.Fatal(err)
		}
		rows, ids, err := trajectdbexporter.ConvertWithIdentities(context.Background(), traces, nil)
		if err != nil {
			t.Fatal(err)
		}
		s.enqueue(rows, ids)
		s.drainNow(context.Background())
	}
	send(map[string]any{"fi.simulator.call_execution_id": "c-1", "raw_log": `{"id": "vapi-1"}`, "recording_url": "https://e.example/a.mp3"})
	send(map[string]any{"recording_url": "https://e.example/a.mp3"})

	spans := db.Rows(t, "SELECT toString(mapKeys(attributes)) AS keys, trace_id, span_id FROM spans")
	if len(spans) != 1 || strings.Contains(spans[0]["keys"].(string), "simulator") || !strings.Contains(spans[0]["keys"].(string), "recording_url") {
		t.Fatalf("spans %v, want the second state only", spans)
	}
	names := db.Rows(t, "SELECT * FROM "+curatedwriter.TableProvenance)
	want := []map[string]any{{
		"project_id": "11111111-1111-1111-1111-111111111111", "trace_id": spans[0]["trace_id"], "span_id": spans[0]["span_id"],
		"call_links": []any{"c-1"}, "provider_call_id": "vapi-1", "simulation_origin": json.Number("0"),
		"run_ids": []any{}, "run_test_ids": []any{},
	}}
	if !reflect.DeepEqual(names, want) {
		t.Errorf("names %v, want %v", names, want)
	}
	if st := writer.Snapshot(); st.RowsDeadLettered+st.CuratedRowsDeadLettered != 0 {
		t.Errorf("rows were dead-lettered: %+v", st)
	}
}

func TestNamesThatCannotBeStoredAreKeptForReplay(t *testing.T) {
	inserts, _, dir := drainNamed(t, http.StatusBadRequest)
	if slices.Contains(inserts, "spans") {
		t.Errorf("inserts %v, want no spans after provenance failure", inserts)
	}
	spanDL, err := os.ReadFile(filepath.Join(dir, "dl.jsonl"))
	if err != nil || !strings.Contains(string(spanDL), `"trace_id":"live"`) {
		t.Errorf("span dead letter %q (%v), want the rejected span", spanDL, err)
	}
	files, _ := filepath.Glob(filepath.Join(dir, "curated_*"))
	if len(files) != 1 {
		t.Fatalf("curated dead-letter files %v, want one", files)
	}
	kept, err := os.ReadFile(files[0])
	if err != nil || !strings.Contains(string(kept), `"_dead_letter_table":"`+curatedwriter.TableProvenance+`"`) || !strings.Contains(string(kept), "c-1") {
		t.Errorf("dead letter %q (%v), want the row and its table", kept, err)
	}
}
