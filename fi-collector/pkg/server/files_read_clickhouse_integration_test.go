package server

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"reflect"
	"sort"
	"strings"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
)

// TestClickHouseFileReadEvidenceStoredRows replays the wire facts of the
// SKILLS-E2E-150 flow (e2e/flows/skills/files-read.spec.ts) through the OTLP
// JSON receiver into the canonical spans table on a real ClickHouse, then reads
// the load spans back with the flow's own query: the winning revision of each
// load keeps exactly its integer ordinals and counts as its only file-read
// keys, and each event keeps only its allowlisted control value.
func TestClickHouseFileReadEvidenceStoredRows(t *testing.T) {
	origin := observedIntegrationOrigin(t)
	suffix := fmt.Sprint(time.Now().UnixNano())
	db := "files_read_it_" + suffix
	observedDatabases(t, origin, db)
	observedLocalSQL(t, origin, db, strings.TrimSuffix(strings.TrimSpace(observedDDL(t, "schema", "013_attributes_extra_as_string.sql")), ";"))
	w := (&liveTrajectoryEnv{origin: origin}).writer(t, db, "", "")
	srv := New(Config{BatchMaxRows: 1000, BatchMaxAge: time.Minute}, w, nil, NoopUsageEmitter{}, NoopMetering{},
		WithLogger(slog.New(slog.NewTextHandler(io.Discard, nil))))

	const (
		ordinalKey   = "fi.skill.files_read.ordinal"
		unmanagedKey = "fi.skill.files_read.unmanaged_count"
		droppedKey   = "fi.skill.files_read.dropped_count"
		root         = "0000000000000001"
		marker       = "reported_file_text_0-1_2_3"
		control      = "stored_control_0-1_2_3"
		projectName  = "files-read-it-support"
		projectID    = "12121212-1212-4212-8212-121212121212"
		orgID        = "34343434-3434-4434-8434-343434343434"
		// Events keep only allowlisted keys (profiles.json event_attribute_keys).
		eventControl = "fi.capture.missing_reason"
	)
	order := []string{"SKILL.md", "references/refund-steps.md", "references/tone.md"}
	text := func(k, v string) map[string]any {
		return map[string]any{"key": k, "value": map[string]any{"stringValue": v}}
	}
	integer := func(k string, v int) map[string]any {
		return map[string]any{"key": k, "value": map[string]any{"intValue": fmt.Sprint(v)}}
	}
	ints := func(k string, vs []int) map[string]any {
		items := []any{}
		for _, v := range vs {
			items = append(items, map[string]any{"intValue": fmt.Sprint(v)})
		}
		return map[string]any{"key": k, "value": map[string]any{"arrayValue": map[string]any{"values": items}}}
	}
	texts := func(k string, vs []string) map[string]any {
		items := []any{}
		for _, v := range vs {
			items = append(items, map[string]any{"stringValue": v})
		}
		return map[string]any{"key": k, "value": map[string]any{"arrayValue": map[string]any{"values": items}}}
	}
	traces := []string{
		"aaaaaaaa-0000-4000-8000-" + suffix[len(suffix)-12:],
		"bbbbbbbb-0000-4000-8000-" + suffix[len(suffix)-12:],
		"cccccccc-0000-4000-8000-" + suffix[len(suffix)-12:],
	}
	overlap, repeat, countOnly := traces[0], traces[1], traces[2]
	type batch struct {
		trace, span        string
		offset             int64
		ordinals           []int
		unmanaged, dropped int
	}
	batches := []batch{
		{overlap, "0000000000000002", 100, []int{0, 1}, 1, 0},
		{overlap, "0000000000000003", 400, []int{1, 2}, 0, 2},
		{repeat, "0000000000000002", 100, []int{1}, 0, 0},
		{repeat, "0000000000000003", 400, []int{1}, 0, 0},
	}
	ctrl := batch{countOnly, "0000000000000002", 100, nil, 3, 1}
	base := time.Now().Add(-time.Minute).UnixNano()
	at := func(ms int64) string { return fmt.Sprint(base + ms*1_000_000) }
	wire := func(id string) string { return strings.ReplaceAll(id, "-", "") }
	identity := []any{
		text("fi.skill.id", "56565656-5656-4656-8656-565656565656"), text("fi.skill.version_id", "78787878-7878-4878-8878-787878787878"),
		text("fi.skill.name", "files-read-it"), integer("fi.skill.version", 1), text("fi.skill.digest", "sha256:"+strings.Repeat("ab", 32)),
		text("fi.skill.load.evidence", "agent_read"), text("fi.skill.load.via", "sdk.read_file"),
		text("gen_ai.agent.name", "support"), text("e2e.note", control),
	}
	rootSpan := func(trace string) map[string]any {
		return map[string]any{"traceId": wire(trace), "spanId": root, "name": "files-read-it request",
			"startTimeUnixNano": at(0), "endTimeUnixNano": at(2000), "status": map[string]any{"code": 1},
			"attributes": []any{text("e2e.note", control)}}
	}
	load := func(b batch) map[string]any {
		attrs := append([]any{}, identity...)
		if b.ordinals != nil {
			attrs = append(attrs, ints(ordinalKey, b.ordinals))
		}
		if b.unmanaged != 0 {
			attrs = append(attrs, integer(unmanagedKey, b.unmanaged))
		}
		if b.dropped != 0 {
			attrs = append(attrs, integer(droppedKey, b.dropped))
		}
		span := map[string]any{"traceId": wire(b.trace), "spanId": b.span, "parentSpanId": root, "name": "skill.load",
			"startTimeUnixNano": at(b.offset), "endTimeUnixNano": at(b.offset + 50), "status": map[string]any{"code": 1}}
		if b.ordinals != nil {
			paths := []string{}
			for _, i := range b.ordinals {
				paths = append(paths, marker+"/"+order[i])
			}
			attrs = append(attrs, texts("fi.skill.files_read.path", paths), text("fi.skill.files_read.name", marker))
			span["events"] = []any{map[string]any{"name": "skill.file.read", "timeUnixNano": at(b.offset + 10),
				"attributes": []any{text("fi.skill.files_read.path", marker), text(eventControl, control)}}}
		}
		span["attributes"] = attrs
		return span
	}
	exportOf := func(spans ...map[string]any) []byte {
		body, err := json.Marshal(map[string]any{"resourceSpans": []any{map[string]any{
			"resource": map[string]any{"attributes": []any{text("project_name", projectName), text("project_type", "observe"),
				text("service.name", projectName), text("fi.skill.files_read.path", marker)}},
			"scopeSpans": []any{map[string]any{"scope": map[string]any{"name": "e2e-skill-files-read"}, "spans": spans}},
		}}})
		if err != nil {
			t.Fatal(err)
		}
		return body
	}
	post := func(body []byte) {
		r := httptest.NewRequest(http.MethodPost, "/v1/traces", bytes.NewReader(body))
		r.Header.Set("Content-Type", "application/json")
		r = r.WithContext(auth.WithResolvedContext(r.Context(), &auth.ResolveResult{
			OrgID: orgID, WorkspaceID: "88888888-8888-4888-8888-888888888888",
			Projects: map[string]string{projectName: projectID},
		}, "test-key"))
		rec := httptest.NewRecorder()
		srv.handleHTTPTraces(rec, r)
		if rec.Code != http.StatusOK {
			t.Fatalf("POST /v1/traces status=%d body=%s", rec.Code, rec.Body.String())
		}
		srv.drainNow(context.Background())
	}
	post(exportOf(rootSpan(overlap), rootSpan(repeat), rootSpan(countOnly), load(batches[0]), load(batches[2]), load(ctrl)))
	post(exportOf(load(batches[0]), load(batches[1]), load(batches[3])))

	raw := observedLocalSQL(t, origin, db, fmt.Sprintf(`SELECT trace_id, id, toString(attributes_extra) AS extra, span_events AS events,
		attrs_number['%s'] AS unmanaged, attrs_number['%s'] AS dropped,
		arrayConcat(mapKeys(attrs_string), mapKeys(attrs_number), mapKeys(attrs_bool)) AS map_keys
		FROM spans FINAL WHERE project_id = '%s' AND name = 'skill.load' FORMAT JSONEachRow`, unmanagedKey, droppedKey, projectID))
	type stored struct {
		Load      string
		Ordinals  any
		Unmanaged float64
		Dropped   float64
		Keys      []string
		Events    []any
	}
	var got []stored
	for _, line := range strings.Split(raw, "\n") {
		var row struct {
			TraceID   string   `json:"trace_id"`
			ID        string   `json:"id"`
			Extra     string   `json:"extra"`
			Events    string   `json:"events"`
			Unmanaged float64  `json:"unmanaged"`
			Dropped   float64  `json:"dropped"`
			MapKeys   []string `json:"map_keys"`
		}
		if err := json.Unmarshal([]byte(line), &row); err != nil {
			t.Fatalf("row %q: %v", line, err)
		}
		extra := map[string]any{}
		if row.Extra != "" {
			if err := json.Unmarshal([]byte(row.Extra), &extra); err != nil {
				t.Fatalf("extra %q: %v", row.Extra, err)
			}
		}
		keys := []string{}
		for _, k := range row.MapKeys {
			if strings.HasPrefix(k, "fi.skill.files_read") {
				keys = append(keys, k)
			}
		}
		for k := range extra {
			if strings.HasPrefix(k, "fi.skill.files_read") {
				keys = append(keys, k)
			}
		}
		sort.Strings(keys)
		var events []map[string]any
		if row.Events != "" {
			if err := json.Unmarshal([]byte(row.Events), &events); err != nil {
				t.Fatalf("events %q: %v", row.Events, err)
			}
		}
		eventAttrs := []any{}
		for _, ev := range events {
			eventAttrs = append(eventAttrs, ev["attributes"])
		}
		got = append(got, stored{row.TraceID + ":" + row.ID, extra[ordinalKey], row.Unmanaged, row.Dropped, keys, eventAttrs})
	}
	var want []stored
	for _, b := range append(append([]batch{}, batches...), ctrl) {
		keys := []string{}
		var ordinals any
		eventAttrs := []any{}
		if b.ordinals != nil {
			keys = append(keys, ordinalKey)
			list := []any{}
			for _, o := range b.ordinals {
				list = append(list, float64(o))
			}
			ordinals = list
			eventAttrs = append(eventAttrs, map[string]any{eventControl: control})
		}
		if b.unmanaged != 0 {
			keys = append(keys, unmanagedKey)
		}
		if b.dropped != 0 {
			keys = append(keys, droppedKey)
		}
		sort.Strings(keys)
		want = append(want, stored{b.trace + ":" + b.span, ordinals, float64(b.unmanaged), float64(b.dropped), keys, eventAttrs})
	}
	sortStored := func(s []stored) { sort.Slice(s, func(i, j int) bool { return s[i].Load < s[j].Load }) }
	sortStored(got)
	sortStored(want)
	if !reflect.DeepEqual(got, want) {
		g, _ := json.MarshalIndent(got, "", " ")
		x, _ := json.MarshalIndent(want, "", " ")
		t.Fatalf("stored load rows differ\n got: %s\nwant: %s\nraw: %s", g, x, raw)
	}
	if dump := observedLocalSQL(t, origin, db, "SELECT * FROM spans FORMAT JSONEachRow"); strings.Contains(dump, marker) || !strings.Contains(dump, control) {
		t.Fatalf("physical rows: marker present=%v control present=%v", strings.Contains(dump, marker), strings.Contains(dump, control))
	}
}
