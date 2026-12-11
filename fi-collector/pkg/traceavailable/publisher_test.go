package traceavailable

import (
	"encoding/json"
	"testing"
	"time"

	"github.com/google/uuid"
)

func TestExtractRootsRequiresScopeAndEndedRoot(t *testing.T) {
	org, project, trace := uuid.NewString(), uuid.NewString(), uuid.NewString()
	row := func(parent, end, p string) map[string]any {
		return map[string]any{"parent_span_id": parent, "project_id": p, "trace_id": trace, "id": "abcdef0123456789", "end_time": end}
	}
	rows := []map[string]any{
		row("", "2026-09-12 12:00:00.123456", project),
		row("parent", "2026-09-12 12:00:00", project),
		row("", "1970-01-01 00:00:00", project),
		row("", "2026-09-12 12:00:00", uuid.NewString()),
		row("", "", project),
	}
	roots := ExtractRoots(rows, org, "", map[string]struct{}{project: {}})
	if len(roots) != 1 || roots[0].TraceID != trace || roots[0].SpanID != "abcdef0123456789" {
		t.Fatalf("unexpected roots: %+v", roots)
	}
	if got := ExtractRoots(rows, "invalid", "", map[string]struct{}{project: {}}); len(got) != 0 {
		t.Fatal("accepted unauthenticated scope")
	}
}

func TestEventsBoundedScopedAndDeduplicated(t *testing.T) {
	now := time.Now().UTC()
	org, project, workspace := uuid.NewString(), uuid.NewString(), uuid.NewString()
	roots := make([]Root, 101)
	for i := range roots {
		roots[i] = Root{org, workspace, project, uuid.NewString(), "abcdef0123456789", now}
	}
	roots = append(roots, roots[0])
	other := roots[0]
	other.ProjectID = uuid.NewString()
	roots = append(roots, other)
	events, err := BuildEvents(roots, now)
	if err != nil || len(events) != 3 {
		t.Fatalf("events=%d err=%v", len(events), err)
	}
	count := 0
	for _, event := range events {
		raw, _ := json.Marshal(event)
		if len(raw) > maxBytes || len(event.Traces) > 100 || event.WorkspaceID == nil || *event.WorkspaceID != workspace {
			t.Fatal("unbounded or unscoped event")
		}
		count += len(event.Traces)
	}
	if count != 102 {
		t.Fatalf("deduplication count=%d", count)
	}
	again, _ := BuildEvents(roots, now)
	if events[0].EventID == again[0].EventID {
		t.Fatal("new canonical writes must have new event identity")
	}
	roots[0].TraceID = "invalid"
	if _, err = BuildEvents(roots, now); err == nil {
		t.Fatal("invalid trace accepted")
	}
}

func TestNotifierDisabledWithoutBrokerConfiguration(t *testing.T) {
	t.Setenv("FI_ERROR_FEED_KAFKA_BROKERS", "")
	if publisher, err := FromEnv(nil); err != nil || publisher != nil {
		t.Fatalf("unset broker must disable notifications, publisher=%v err=%v", publisher, err)
	}
	t.Setenv("FI_ERROR_FEED_KAFKA_BROKERS", "localhost:9092, ")
	if _, err := FromEnv(nil); err == nil {
		t.Fatal("invalid broker configuration must fail")
	}
}

func TestExtractRootsSkipsSimulatedSpans(t *testing.T) {
	org, project := uuid.NewString(), uuid.NewString()
	prodTrace := uuid.NewString()
	baseRow := func(traceID string) map[string]any {
		return map[string]any{
			"parent_span_id": "",
			"project_id":     project,
			"trace_id":       traceID,
			"id":             "abcdef0123456789",
			"end_time":       "2026-09-12 12:00:00.123456",
		}
	}

	resourceMarked := baseRow(uuid.NewString())
	resourceMarked["resource_attrs"] = map[string]any{"fi.simulation.origin": "simulation"}

	spanOriginMarked := baseRow(uuid.NewString())
	spanOriginMarked["attrs_string"] = map[string]string{"fi.simulation.origin": "simulation"}

	spanCallMarked := baseRow(uuid.NewString())
	spanCallMarked["attrs_string"] = map[string]string{"fi.simulator.call_execution_id": "exec-1"}

	anyMapMarked := baseRow(uuid.NewString())
	anyMapMarked["attrs_string"] = map[string]any{"fi.simulation.origin": "simulation"}

	prodRow := baseRow(prodTrace)
	prodRow["attrs_string"] = map[string]string{"service": "checkout"}
	prodRow["resource_attrs"] = map[string]any{"service.name": "checkout"}

	rows := []map[string]any{resourceMarked, spanOriginMarked, spanCallMarked, anyMapMarked, prodRow}
	roots := ExtractRoots(rows, org, "", map[string]struct{}{project: {}})
	if len(roots) != 1 || roots[0].TraceID != prodTrace {
		t.Fatalf("expected only unmarked production root %s, got %+v", prodTrace, roots)
	}
}

func TestExtractRootsSkipsUnmarkedRootWhenChildSpanIsSimulated(t *testing.T) {
	org, project := uuid.NewString(), uuid.NewString()
	simTrace := uuid.NewString()
	prodTrace := uuid.NewString()

	unmarkedSimRoot := map[string]any{
		"parent_span_id": "",
		"project_id":     project,
		"trace_id":       simTrace,
		"id":             "root000000000001",
		"end_time":       "2026-09-12 12:00:00.123456",
		"attrs_string":   map[string]string{"gateway": "edge"},
	}
	markedSimChild := map[string]any{
		"parent_span_id": "root000000000001",
		"project_id":     project,
		"trace_id":       simTrace,
		"id":             "chld000000000002",
		"end_time":       "2026-09-12 12:00:00.123456",
		"attrs_string":   map[string]string{"fi.simulation.origin": "simulation"},
	}
	prodRoot := map[string]any{
		"parent_span_id": "",
		"project_id":     project,
		"trace_id":       prodTrace,
		"id":             "prod000000000001",
		"end_time":       "2026-09-12 12:00:00.123456",
		"attrs_string":   map[string]string{"gateway": "edge"},
	}

	roots := ExtractRoots([]map[string]any{unmarkedSimRoot, markedSimChild, prodRoot}, org, "", map[string]struct{}{project: {}})
	if len(roots) != 1 || roots[0].TraceID != prodTrace {
		t.Fatalf("expected child-marked trace %s suppressed and only prod %s kept, got %+v", simTrace, prodTrace, roots)
	}
}

func TestSimulationMarkStaysInItsProject(t *testing.T) {
	org, simProject, prodProject := uuid.NewString(), uuid.NewString(), uuid.NewString()
	trace := uuid.NewString()

	simRoot := map[string]any{
		"parent_span_id": "",
		"project_id":     simProject,
		"trace_id":       trace,
		"id":             "root000000000001",
		"end_time":       "2026-09-12 12:00:00.123456",
		"attrs_string":   map[string]string{"gateway": "edge"},
	}
	simChild := map[string]any{
		"parent_span_id": "root000000000001",
		"project_id":     simProject,
		"trace_id":       trace,
		"id":             "chld000000000002",
		"end_time":       "2026-09-12 12:00:00.123456",
		"attrs_string":   map[string]string{"fi.simulation.origin": "simulation"},
	}
	prodRoot := map[string]any{
		"parent_span_id": "",
		"project_id":     prodProject,
		"trace_id":       trace,
		"id":             "prod000000000001",
		"end_time":       "2026-09-12 12:00:00.123456",
		"attrs_string":   map[string]string{"gateway": "edge"},
	}
	rows := []map[string]any{simRoot, simChild, prodRoot}

	marked := SimulatedTraceIDs(rows)
	if _, ok := marked[TraceKey{ProjectID: simProject, TraceID: trace}]; !ok || len(marked) != 1 {
		t.Fatalf("expected only the simulated project's trace marked, got %+v", marked)
	}
	if _, ok := marked[TraceKey{ProjectID: prodProject, TraceID: trace}]; ok {
		t.Fatalf("simulation mark in project %s leaked to project %s", simProject, prodProject)
	}

	projects := map[string]struct{}{simProject: {}, prodProject: {}}
	roots := ExtractRoots(rows, org, "", projects)
	if len(roots) != 1 || roots[0].ProjectID != prodProject || roots[0].TraceID != trace || roots[0].SpanID != "prod000000000001" {
		t.Fatalf("expected only project %s root kept, got %+v", prodProject, roots)
	}
}
