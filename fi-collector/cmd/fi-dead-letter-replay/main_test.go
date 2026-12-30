package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/internal/tdbtest"
)

const (
	projectA = "11111111-1111-4111-8111-111111111111"
	marker   = "private-payload-marker"
)

// fakeDB answers the existence SELECT from present (and from the spans it was
// sent) and the deleted_traces SELECT from deleted, and records every INSERT.
type fakeDB struct {
	t            *testing.T
	mu           sync.Mutex
	present      map[string]bool // trace_id + "/" + id
	deleted      map[string]bool // trace ids in deleted_traces
	failStored   int             // store this many spans inserts, answering 500
	refuse       string          // refuse an insert holding this span id
	missing      string          // a table that does not exist
	keys         []string        // Idempotency-Key of each spans insert
	inserts      []insertCall
	selects      int
	failSelectAt int // 1-based SELECT call to fail; 0 never
	onInsert     func()
}

type insertCall struct {
	table  string
	rows   []map[string]any
	rawRow string
}

func newFakeDB(t *testing.T) (*fakeDB, *httptest.Server) {
	f := &fakeDB{t: t, present: map[string]bool{}, deleted: map[string]bool{}}
	srv := tdbtest.NewServer(http.HandlerFunc(f.serve))
	t.Cleanup(srv.Close)
	return f, srv
}

func (f *fakeDB) serve(w http.ResponseWriter, r *http.Request) {
	body, _ := io.ReadAll(r.Body)
	f.mu.Lock()
	defer f.mu.Unlock()
	if !tdbtest.IsInsert(r) {
		f.answerSelect(w, r, string(body))
		return
	}
	table := tdbtest.Table(r)
	if table == f.missing {
		w.Header().Set("X-TrajectDB-Error-Class", "not_found")
		http.Error(w, "no such table", http.StatusBadRequest)
		return
	}
	call := insertCall{table: table, rawRow: string(body)}
	sc := bufio.NewScanner(bytes.NewReader(body))
	sc.Buffer(nil, 1<<20)
	for sc.Scan() {
		var row map[string]any
		if err := json.Unmarshal(sc.Bytes(), &row); err != nil {
			f.t.Errorf("insert body is not JSONEachRow: %v", err)
		}
		call.rows = append(call.rows, row)
		if f.refuse != "" && row["id"] == f.refuse {
			// One bad row refuses the whole insert.
			http.Error(w, "cannot read "+marker, http.StatusBadRequest)
			return
		}
	}
	if table == "spans" {
		f.keys = append(f.keys, r.Header.Get("Idempotency-Key"))
		for _, row := range call.rows {
			f.present[row["trace_id"].(string)+"/"+row["id"].(string)] = true
		}
		if f.failStored > 0 {
			f.failStored--
			http.Error(w, "stored, answer lost", http.StatusInternalServerError)
			return
		}
	}
	f.inserts = append(f.inserts, call)
	if f.onInsert != nil {
		f.onInsert()
	}
}

func (f *fakeDB) answerSelect(w http.ResponseWriter, r *http.Request, sql string) {
	q := r.URL.Query()
	f.selects++
	if f.failSelectAt == f.selects {
		http.Error(w, "out of memory "+marker, http.StatusInternalServerError)
		return
	}
	list := func(param string) []string { return strings.Split(strings.Trim(q.Get(param), "[]'"), "','") }
	reply := func(row map[string]string) {
		b, _ := json.Marshal(row)
		w.Write(append(b, '\n'))
	}
	switch {
	case q.Get("readonly") != "1":
		f.t.Errorf("SELECT is not read-only: %s", sql)
	case strings.Contains(sql, "FROM deleted_traces"):
		if f.missing == "deleted_traces" {
			http.Error(w, "Code: 60. no such table", http.StatusNotFound)
			return
		}
		if q.Get("param_project_id") != projectA {
			f.t.Errorf("deleted-trace SELECT without its project: %v", q)
		}
		for _, trace := range list("param_trace_ids") {
			if f.deleted[trace] {
				reply(map[string]string{"trace_id": trace})
			}
		}
	case strings.Contains(sql, "FROM spans"):
		if q.Get("param_project") != projectA || strings.Contains(sql, "is_deleted") {
			f.t.Errorf("unexpected existence SELECT: %s %v", sql, q)
		}
		// The two lists select more than the pairs asked for.
		for _, trace := range list("param_traces") {
			for _, id := range list("param_ids") {
				if f.present[trace+"/"+id] {
					reply(map[string]string{"trace_id": trace, "span_id": id})
				}
			}
		}
	default:
		f.t.Errorf("unexpected SELECT: %s", sql)
	}
}

func (f *fakeDB) insertedIDs(table string) []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	var ids []string
	for _, c := range f.inserts {
		if c.table == table {
			for _, r := range c.rows {
				if table == tracesTable {
					ids = append(ids, r["trace_id"].(string))
					continue
				}
				ids = append(ids, r["id"].(string))
			}
		}
	}
	return ids
}

func ts(d time.Duration) string {
	return time.Now().UTC().Add(-d).Format("2006-01-02 15:04:05.000000")
}

func spanLine(t *testing.T, id string, age time.Duration, extra map[string]any) string {
	t.Helper()
	row := map[string]any{
		"project_id": projectA, "trace_id": "t" + id, "id": id, "start_time": ts(age),
		"input": marker, "_version": json.Number("1765800000123456789"), "environment": "default",
	}
	for k, v := range extra {
		row[k] = v
	}
	b, err := json.Marshal(row)
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}

func writeSnapshot(t *testing.T, content string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "dead_letter.jsonl.replay-20261215T101500Z")
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

func runTool(t *testing.T, srv *httptest.Server, args ...string) (string, error) {
	t.Helper()
	var out, logs bytes.Buffer
	env := map[string]string{"FI_TRAJECTDB_URL": srv.URL}
	err := run(context.Background(), append([]string{"--rate", "0"}, args...), func(k string) string { return env[k] }, &out, slog.New(slog.NewTextHandler(&logs, nil)))
	all := out.String() + logs.String()
	if err != nil {
		all += err.Error()
	}
	if strings.Contains(all, marker) {
		t.Fatalf("output leaked row content:\n%s", all)
	}
	return out.String(), err
}

func lastSummary(t *testing.T, out string) summary {
	t.Helper()
	lines := strings.Split(strings.TrimSpace(out), "\n")
	var s summary
	if err := json.Unmarshal([]byte(lines[len(lines)-1]), &s); err != nil {
		t.Fatalf("no summary line in %q", out)
	}
	return s
}

func readLines(t *testing.T, path string) []string {
	t.Helper()
	b, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	return strings.Split(strings.TrimRight(string(b), "\n"), "\n")
}

func TestApplySkipsPresentRoutesAndKeepsRemainder(t *testing.T) {
	db, srv := newFakeDB(t)
	db.present["tkept/kept"] = true
	content := strings.Join([]string{
		spanLine(t, "kept", time.Hour, nil),
		spanLine(t, "inline", time.Hour, map[string]any{"_dead_letter_reason": "unencodable: x"}),
		spanLine(t, "pointer", time.Hour, map[string]any{"input_item_hashes": []string{"h"}, "payload_encoding": "pointer"}),
		spanLine(t, "old", 200*24*time.Hour, nil),
		`{"trace_id":"tr1","project_id":"` + projectA + `","created_at":"` + ts(time.Hour) + `","version":7,"_dead_letter_table":"curated_traces"}`,
		`{"id":"x","_dead_letter_table":"spans_v2; DROP TABLE spans"}`,
		`{not json ` + marker,
		"",
		spanLine(t, "inline", time.Hour, nil), // duplicate in the snapshot
	}, "\n") + "\n"
	path := writeSnapshot(t, content)
	started := time.Now().UnixNano()
	out, err := runTool(t, srv, "--file", path, "--apply")
	if err != nil {
		t.Fatal(err)
	}
	s := lastSummary(t, out)
	if !s.Done || s.AlreadyPresent != 1 || s.Duplicates != 1 {
		t.Errorf("summary %+v", s)
	}
	if got := db.insertedIDs("spans"); strings.Join(got, ",") != "inline" {
		t.Errorf("spans inserted %v, want inline once", got)
	}
	if got := db.insertedIDs(tracesTable); strings.Join(got, ",") != "tr1" {
		t.Errorf("traces inserted %v", got)
	}
	for _, c := range db.inserts {
		if strings.Contains(c.rawRow, "_dead_letter_reason") || strings.Contains(c.rawRow, "_dead_letter_table") {
			t.Error("collector dead-letter keys were sent to TrajectDB")
		}
		// A replayed span arrives now: continuous evaluation finds new spans
		// by _version and ingested_at_ns. A curated row keeps its own version,
		// or it could beat a newer one.
		for _, row := range c.rows {
			version, _ := row["_version"].(float64)
			ingested, _ := row["ingested_at_ns"].(float64)
			if c.table == "spans" && (version < float64(started) || ingested < float64(started)) {
				t.Errorf("span _version %v or ingested_at_ns %v is before the replay", version, ingested)
			}
			if c.table == tracesTable && row["version"] != 7.0 {
				t.Errorf("trace version %v, want its own", row["version"])
			}
		}
	}
	if _, err := os.Stat(path + doneSuffix); err != nil {
		t.Error("snapshot was not renamed .done")
	}
	if _, err := os.Stat(path + progressSuffix); !os.IsNotExist(err) {
		t.Error("progress file left behind after a complete run")
	}
	rem := readLines(t, path+remainderSuffix)
	if len(rem) != 4 || !strings.Contains(rem[0], `"id":"pointer"`) || !strings.Contains(rem[1], `"id":"old"`) ||
		!strings.Contains(rem[2], "DROP TABLE") || !strings.HasPrefix(rem[3], "{not json") {
		t.Errorf("remainder %q", rem)
	}
	if want := map[string]int64{reasonPayloadGone: 1, reasonTooOld: 1, reasonUnknownTable: 1, reasonMalformed: 1}; !reflect.DeepEqual(s.Remainder, want) {
		t.Errorf("remainder reasons %v, want %v", s.Remainder, want)
	}
	info, err := os.Stat(path + remainderSuffix)
	if err != nil || info.Mode().Perm() != 0o600 {
		t.Error("remainder file must be 0600")
	}
}

// Lines the collector dead-lettered for TrajectDB arrive as today's rows.
func TestRowsFromBeforeTheCutoverAreRewritten(t *testing.T) {
	db, srv := newFakeDB(t)
	seen := ts(time.Hour)
	at, err := time.Parse(rowTime, seen)
	if err != nil {
		t.Fatal(err)
	}
	span := map[string]any{
		"project_id": projectA, "trace_id": "t1", "id": "s1", "start_time": seen, "tags": `["a","b"]`,
		"span_events":    `[{"name":"e","timestamp":"` + seen + `","attributes":{"n":9007199254740993},"dropped_attributes_count":0}]`,
		"attrs_string":   map[string]any{"langfuse.release": "v1", "project_id": "sent", "metadata": "{}"},
		"resource_attrs": map[string]any{"deployment.environment": "prod"},
		"metadata":       map[string]any{},
	}
	line, err := json.Marshal(span)
	if err != nil {
		t.Fatal(err)
	}
	path := writeSnapshot(t, strings.Join([]string{
		string(line),
		`{"_dead_letter_table":"end_users","project_id":"p","end_user_id":"u1","organization_id":"o","user_id_type":null,"first_seen":"` + seen + `","version":"` + seen + `"}`,
		`{"_dead_letter_table":"end_users","project_id":"p","end_user_id":"u2","first_seen":"` + seen + `","version":"1970-01-01 00:00:00.000000"}`,
		`{"_dead_letter_table":"trace_sessions","project_id":"p","trace_session_id":"s","first_seen":"` + seen + `","version":"` + seen + `"}`,
		`{"_dead_letter_table":"traces","project_id":"` + projectA + `","id":"t1","session_id":"s","created_at":"` + seen + `","_version":9007199254740993}`,
	}, "\n")+"\n")
	out, err := runTool(t, srv, "--file", path, "--apply")
	if err != nil {
		t.Fatal(err)
	}
	if s := lastSummary(t, out); !s.Done || !reflect.DeepEqual(s.Inserted, map[string]int64{"spans": 1, "curated_end_users": 2, "curated_trace_sessions": 1, tracesTable: 1}) {
		t.Fatalf("summary %+v", s)
	}
	raw := map[string]string{}
	rows := map[string][]map[string]any{}
	for _, c := range db.inserts {
		raw[c.table], rows[c.table] = c.rawRow, c.rows
	}
	stored := rows["spans"][0]
	if !reflect.DeepEqual(stored["tags"], []any{"a", "b"}) || stored["environment"] != "prod" || stored["release"] != "v1" || stored["span_events"] != nil {
		t.Errorf("span = %v", stored)
	}
	if want := map[string]any{"langfuse.release": "v1", "attr.project_id": "sent", "metadata": "{}"}; !reflect.DeepEqual(stored["attrs_string"], want) ||
		stored["metadata"] != nil || !reflect.DeepEqual(stored["attributes"], map[string]any{}) {
		t.Errorf("attributes were not made safe: %v", stored)
	}
	event, _ := json.Marshal(map[string]any{"name": "e", "timestamp_ns": at.UnixNano(), "attributes": json.RawMessage(`{"n":9007199254740993}`)})
	if !strings.Contains(raw["spans"], `"events":[`+string(event)+`]`) {
		t.Errorf("events were not rewritten to %s: %s", event, raw["spans"])
	}
	users := rows["curated_end_users"]
	if users[0]["org_id"] != "o" || users[0]["organization_id"] != nil || users[0]["user_id_type"] != "" ||
		users[0]["version"] != float64(at.UnixNano()) || users[1]["version"] != 0.0 {
		t.Errorf("end users = %v", users)
	}
	if rows["curated_trace_sessions"][0]["version"] != float64(at.UnixNano()) {
		t.Errorf("sessions = %v", rows["curated_trace_sessions"])
	}
	if want := `{"created_at":"` + seen + `","project_id":"` + projectA + `","trace_id":"t1","trace_session_id":"s","version":9007199254740993}`; strings.TrimSpace(raw[tracesTable]) != want {
		t.Errorf("trace = %s, want %s", raw[tracesTable], want)
	}
}

// What a span named of a simulation call has no time, so it is never too old,
// and it stays out when its trace was deleted.
func TestRecordedNamesAreReplayed(t *testing.T) {
	db, srv := newFakeDB(t)
	db.deleted["tgone"] = true
	named := func(trace string) string {
		return `{"_dead_letter_table":"` + provenanceTable + `","project_id":"` + projectA + `","trace_id":"` + trace + `","span_id":"s","call_links":["c-1"]}`
	}
	path := writeSnapshot(t, named("tlive")+"\n"+named("tgone")+"\n")
	out, err := runTool(t, srv, "--file", path, "--apply")
	if err != nil {
		t.Fatal(err)
	}
	s := lastSummary(t, out)
	if !s.Done || !reflect.DeepEqual(s.Inserted, map[string]int64{provenanceTable: 1}) || !reflect.DeepEqual(s.Remainder, map[string]int64{reasonTraceDeleted: 1}) {
		t.Fatalf("summary %+v", s)
	}
	if len(db.inserts) != 1 || !strings.Contains(db.inserts[0].rawRow, "tlive") {
		t.Errorf("inserts %+v, want the live trace's row", db.inserts)
	}
}

func TestIncludeOlderThanRetention(t *testing.T) {
	db, srv := newFakeDB(t)
	path := writeSnapshot(t, spanLine(t, "old", 200*24*time.Hour, nil)+"\n")
	if _, err := runTool(t, srv, "--file", path, "--apply", "--include-older-than-retention"); err != nil {
		t.Fatal(err)
	}
	if got := db.insertedIDs("spans"); len(got) != 1 {
		t.Errorf("confirmed old row not replayed: %v", got)
	}
	db2, srv2 := newFakeDB(t)
	path2 := writeSnapshot(t, spanLine(t, "old", 10*24*time.Hour, nil)+"\n")
	if _, err := runTool(t, srv2, "--file", path2, "--apply", "--max-age", "168h"); err != nil {
		t.Fatal(err)
	}
	if got := db2.insertedIDs("spans"); len(got) != 0 {
		t.Errorf("row older than --max-age replayed: %v", got)
	}
}

func TestPreviewWritesNothing(t *testing.T) {
	db, srv := newFakeDB(t)
	path := writeSnapshot(t, spanLine(t, "a", time.Hour, nil)+"\n"+spanLine(t, "old", 200*24*time.Hour, nil)+"\n")
	out, err := runTool(t, srv, "--file", path)
	if err != nil {
		t.Fatal(err)
	}
	s := lastSummary(t, out)
	if s.Mode != "preview" || s.Inserted["spans"] != 1 || s.Remainder[reasonTooOld] != 1 || s.Done {
		t.Errorf("summary %+v", s)
	}
	if len(db.inserts) != 0 {
		t.Error("preview inserted rows")
	}
	entries, _ := os.ReadDir(filepath.Dir(path))
	if len(entries) != 1 {
		t.Errorf("preview created files: %v", entries)
	}
}

func TestResumeAfterFailedBatchInsertsOnce(t *testing.T) {
	db, srv := newFakeDB(t)
	path := writeSnapshot(t, spanLine(t, "a", time.Hour, nil)+"\n"+spanLine(t, "old", 200*24*time.Hour, nil)+"\n"+spanLine(t, "b", time.Hour, nil)+"\n")
	db.failSelectAt = 3 // the second batch's existence check (two SELECTs a batch)
	if _, err := runTool(t, srv, "--file", path, "--apply", "--batch-rows", "2"); err == nil {
		t.Fatal("a failed existence check must stop the run")
	}
	p, err := loadProgress(path + progressSuffix)
	if err != nil || p.Line != 2 {
		t.Fatalf("progress %+v, %v", p, err)
	}
	db.failSelectAt = 0
	// A crash after inserting but before saving progress: replay batch 1 too.
	if err := saveProgress(path+progressSuffix, progress{}); err != nil {
		t.Fatal(err)
	}
	out, err := runTool(t, srv, "--file", path, "--apply", "--batch-rows", "2")
	if err != nil {
		t.Fatal(err)
	}
	if s := lastSummary(t, out); !s.Done || s.AlreadyPresent != 1 {
		t.Errorf("summary %+v", s)
	}
	if got := db.insertedIDs("spans"); strings.Join(got, ",") != "a,b" {
		t.Errorf("spans inserted %v, want each once", got)
	}
	if rem := readLines(t, path+remainderSuffix); len(rem) != 1 {
		t.Errorf("remainder has %d lines, want the old row once", len(rem))
	}
}

func TestPartialTrailingLineAndGrowthKeepSnapshot(t *testing.T) {
	_, srv := newFakeDB(t)
	path := writeSnapshot(t, spanLine(t, "a", time.Hour, nil)+"\n"+`{"id":"half`)
	out, err := runTool(t, srv, "--file", path, "--apply")
	if err != nil {
		t.Fatal(err)
	}
	if s := lastSummary(t, out); !s.PartialLine || s.Done || s.Lines != 1 {
		t.Errorf("summary %+v", s)
	}
	if _, err := os.Stat(path); err != nil {
		t.Error("snapshot with a partial line must not be renamed")
	}

	db, srv2 := newFakeDB(t)
	grow := writeSnapshot(t, spanLine(t, "b", time.Hour, nil)+"\n")
	late := spanLine(t, "late", time.Hour, nil) + "\n"
	var once sync.Once
	db.onInsert = func() {
		// A collector still appending through a descriptor opened before the rotation.
		once.Do(func() {
			f, _ := os.OpenFile(grow, os.O_APPEND|os.O_WRONLY, 0)
			f.WriteString(late)
			f.Close()
		})
	}
	out, err = runTool(t, srv2, "--file", grow, "--apply", "--batch-rows", "1")
	if err != nil {
		t.Fatal(err)
	}
	if s := lastSummary(t, out); !s.Grew || s.Done {
		t.Errorf("summary %+v", s)
	}
}

func TestRefusesLivePathAndRotates(t *testing.T) {
	_, srv := newFakeDB(t)
	dir := t.TempDir()
	live := filepath.Join(dir, "dead_letter.jsonl")
	if err := os.WriteFile(live, []byte(spanLine(t, "a", time.Hour, nil)+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := runTool(t, srv, "--file", live, "--apply"); err == nil || !strings.Contains(err.Error(), "not a replay snapshot") {
		t.Fatalf("live file accepted: %v", err)
	}
	link := filepath.Join(dir, "x.replay-20261215T101500Z")
	if err := os.Symlink(live, link); err != nil {
		t.Fatal(err)
	}
	if _, err := runTool(t, srv, "--file", link, "--apply"); err == nil {
		t.Fatal("symlinked snapshot accepted")
	}
	// A setting the client refuses must not leave a rotated file behind.
	bad := func(k string) string {
		return map[string]string{"FI_TRAJECTDB_URL": "http://user:secret@db:4318"}[k]
	}
	if err := run(context.Background(), []string{"--file", live, "--rotate", "--settle", "0s"}, bad, io.Discard, slog.New(slog.DiscardHandler)); err == nil || strings.Contains(err.Error(), "secret") {
		t.Fatalf("URL with credentials: %v", err)
	}
	if _, err := os.Stat(live); err != nil {
		t.Fatal("the live file was rotated before the settings were checked")
	}
	out, err := runTool(t, srv, "--file", live, "--rotate", "--settle", "0s", "--apply")
	if err != nil {
		t.Fatal(err)
	}
	s := lastSummary(t, out)
	if !s.Done || !snapshotName.MatchString(s.Snapshot) || !strings.HasPrefix(s.Snapshot, live+".replay-") {
		t.Errorf("summary %+v", s)
	}
	if _, err := os.Stat(live); !os.IsNotExist(err) {
		t.Error("--rotate left the live file in place")
	}
}

func TestParseOptionsBounds(t *testing.T) {
	env := func(k string) string { return map[string]string{"FI_TRAJECTDB_URL": "http://db:4318"}[k] }
	for _, args := range [][]string{
		{},
		{"--file", "x", "--batch-rows", "0"},
		{"--file", "x", "--max-age", "0s"},
		{"--file", "x", "extra"},
	} {
		if _, err := parseOptions(args, env); err == nil {
			t.Errorf("parseOptions(%q) accepted", args)
		}
	}
	if _, err := parseOptions([]string{"--file", "x"}, func(string) string { return "" }); err == nil {
		t.Error("missing FI_TRAJECTDB_URL accepted")
	}
	o, err := parseOptions([]string{"--file", "x"}, env)
	if err != nil || o.apply || o.maxAge != 120*24*time.Hour || o.db.URL != "http://db:4318" {
		t.Errorf("defaults: apply=%v maxAge=%v url=%q err=%v", o.apply, o.maxAge, o.db.URL, err)
	}
}

// An insert whose answer was lost is sent again under the same
// Idempotency-Key, so TrajectDB does not apply it twice.
func TestLostAnswerIsRetriedWithTheSameKey(t *testing.T) {
	db, srv := newFakeDB(t)
	db.failStored = 1
	path := writeSnapshot(t, spanLine(t, "a", time.Hour, nil)+"\n")
	out, err := runTool(t, srv, "--file", path, "--apply")
	if err != nil {
		t.Fatal(err)
	}
	if s := lastSummary(t, out); !s.Done || s.Inserted["spans"] != 1 || len(s.Remainder) != 0 {
		t.Errorf("summary %+v", s)
	}
	if len(db.keys) != 2 || db.keys[0] == "" || db.keys[0] != db.keys[1] {
		t.Errorf("Idempotency-Keys %q, want the same one twice", db.keys)
	}
}

// Rows TrajectDB cannot read stay in the remainder; the rest of their batch is
// stored, and the remainder's own replay checks existence again.
func TestRefusedRowGoesToTheRemainderAlone(t *testing.T) {
	db, srv := newFakeDB(t)
	db.refuse = "bad"
	path := writeSnapshot(t, spanLine(t, "a", time.Hour, nil)+"\n"+spanLine(t, "bad", time.Hour, nil)+"\n"+spanLine(t, "b", time.Hour, nil)+"\n")
	out, err := runTool(t, srv, "--file", path, "--apply")
	if err != nil {
		t.Fatal(err)
	}
	if s := lastSummary(t, out); s.Inserted["spans"] != 2 || s.Remainder[reasonInsertFailed] != 1 {
		t.Errorf("summary %+v", s)
	}
	if rem := readLines(t, path+remainderSuffix); len(rem) != 1 || !strings.Contains(rem[0], `"id":"bad"`) {
		t.Errorf("remainder %q", rem)
	}
	db.refuse = ""
	out, err = runTool(t, srv, "--file", path+remainderSuffix, "--apply")
	if err != nil {
		t.Fatal(err)
	}
	if s := lastSummary(t, out); !s.Done || s.Inserted["spans"] != 1 {
		t.Errorf("remainder replay summary %+v", s)
	}
}

func TestDeletedTraceIsNotBroughtBack(t *testing.T) {
	db, srv := newFakeDB(t)
	db.deleted["tgone"] = true
	content := strings.Join([]string{
		spanLine(t, "gone", time.Hour, nil),
		spanLine(t, "live", time.Hour, nil),
		// An id the lookup cannot take must not count as not deleted.
		spanLine(t, "odd", time.Hour, map[string]any{"trace_id": "t:odd"}),
		`{"id":"tgone","project_id":"` + projectA + `","created_at":"` + ts(time.Hour) + `","_version":7,"_dead_letter_table":"traces"}`,
		`{"id":"tlive","project_id":"` + projectA + `","created_at":"` + ts(time.Hour) + `","_version":7,"_dead_letter_table":"traces"}`,
		`{"id":"bad id","project_id":"` + projectA + `","created_at":"` + ts(time.Hour) + `","_dead_letter_table":"traces"}`,
	}, "\n") + "\n"
	path := writeSnapshot(t, content)
	out, err := runTool(t, srv, "--file", path, "--apply")
	if err != nil {
		t.Fatal(err)
	}
	s := lastSummary(t, out)
	if s.Remainder[reasonTraceDeleted] != 2 || s.Remainder[reasonInvalidSpan] != 2 {
		t.Errorf("summary %+v", s)
	}
	if got := db.insertedIDs("spans"); strings.Join(got, ",") != "live" {
		t.Errorf("spans inserted %v, want only the live trace's span", got)
	}
	if got := db.insertedIDs(tracesTable); strings.Join(got, ",") != "tlive" {
		t.Errorf("traces inserted %v, want only the live trace", got)
	}
}

// Without the deleted_traces answer nothing is inserted on a guess.
func TestUnknownDeletedTracesStopTheRun(t *testing.T) {
	for name, prepare := range map[string]func(*fakeDB){
		"table missing": func(db *fakeDB) { db.missing = "deleted_traces" },
		"lookup fails":  func(db *fakeDB) { db.failSelectAt = 2 },
	} {
		t.Run(name, func(t *testing.T) {
			db, srv := newFakeDB(t)
			prepare(db)
			path := writeSnapshot(t, spanLine(t, "a", time.Hour, nil)+"\n")
			if _, err := runTool(t, srv, "--file", path, "--apply"); err == nil || !strings.Contains(err.Error(), "progress kept") {
				t.Fatalf("err = %v, want the run stopped", err)
			}
			if len(db.inserts) != 0 {
				t.Error("rows were inserted without the deleted-trace check")
			}
		})
	}
}

// Rows for a table that does not exist yet are kept for another run.
func TestRowsOfAMissingTableAreKept(t *testing.T) {
	db, srv := newFakeDB(t)
	db.missing = tracesTable
	path := writeSnapshot(t, `{"id":"tr1","project_id":"`+projectA+`","created_at":"`+ts(time.Hour)+`","_version":7,"_dead_letter_table":"traces"}`+"\n")
	out, err := runTool(t, srv, "--file", path, "--apply")
	if err != nil {
		t.Fatal(err)
	}
	if s := lastSummary(t, out); s.Remainder[reasonInsertFailed] != 1 || len(s.Inserted) != 0 {
		t.Errorf("summary %+v", s)
	}
}

func TestRemainderBeingWrittenIsNotReplayed(t *testing.T) {
	_, srv := newFakeDB(t)
	path := writeSnapshot(t, spanLine(t, "a", time.Hour, nil)+"\n")
	rem, err := openRemainder(path+remainderSuffix, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer rem.close()
	if err := rem.add([]byte(spanLine(t, "b", time.Hour, nil))); err != nil {
		t.Fatal(err)
	}
	if _, err := runTool(t, srv, "--file", path+remainderSuffix, "--apply"); err == nil || !strings.Contains(err.Error(), "another replay") {
		t.Fatalf("a remainder still being written was replayed: %v", err)
	}
	if _, err := os.Stat(path + remainderSuffix); err != nil {
		t.Error("the remainder being written was renamed")
	}
}
