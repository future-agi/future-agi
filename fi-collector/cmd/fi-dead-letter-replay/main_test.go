package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"maps"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

const (
	projectA = "11111111-1111-4111-8111-111111111111"
	marker   = "private-payload-marker"
)

// fakeCH answers the existence SELECT from present (and from the spans it
// was sent) and records every INSERT.
type fakeCH struct {
	t             *testing.T
	mu            sync.Mutex
	present       map[string]bool // trace_id + "/" + id
	deleted       map[string]bool // trace ids with a tombstoned span
	failStored    bool            // store the first spans insert, then answer 500
	inserts       []insertCall
	selects       int
	failSelectAt  int  // 1-based SELECT call to fail; 0 never
	refuseStrict  bool // refuse inserts with input_format_skip_unknown_fields=0
	onInsert      func()
	unknownCalled bool
}

type insertCall struct {
	query  string
	skip   string
	nulls  string
	rows   []map[string]any
	rawRow string
}

func newFakeCH(t *testing.T) (*fakeCH, *httptest.Server) {
	f := &fakeCH{t: t, present: map[string]bool{}, deleted: map[string]bool{}}
	srv := httptest.NewServer(http.HandlerFunc(f.serve))
	t.Cleanup(srv.Close)
	return f, srv
}

func (f *fakeCH) serve(w http.ResponseWriter, r *http.Request) {
	body, _ := io.ReadAll(r.Body)
	q := r.URL.Query()
	f.mu.Lock()
	defer f.mu.Unlock()
	if strings.HasPrefix(string(body), "SELECT ") {
		f.selects++
		if f.failSelectAt == f.selects {
			w.Header().Set("X-ClickHouse-Exception-Code", "241")
			http.Error(w, "Code: 241. memory limit "+marker, http.StatusInternalServerError)
			return
		}
		if strings.Contains(string(body), "is_deleted = 1") {
			if q.Get("readonly") != "1" || q.Get("param_project") == "" || !strings.Contains(string(body), "FROM spans") {
				f.t.Errorf("unexpected deleted-trace SELECT: %s %v", body, q)
			}
			for _, tr := range strings.Split(strings.Trim(q.Get("param_traces"), "[]'"), "','") {
				if f.deleted[tr] {
					b, _ := json.Marshal(map[string]string{"trace_id": tr})
					w.Write(append(b, '\n'))
				}
			}
			return
		}
		if q.Get("readonly") != "1" || q.Get("param_project") == "" || !strings.Contains(string(body), "FROM spans") ||
			strings.Contains(string(body), "FINAL") || strings.Contains(string(body), "is_deleted") {
			f.t.Errorf("unexpected existence SELECT: %s %v", body, q)
		}
		ids := strings.Split(strings.Trim(q.Get("param_ids"), "[]'"), "','")
		for _, id := range ids {
			for key := range f.present {
				if strings.HasSuffix(key, "/"+id) {
					trace := strings.TrimSuffix(key, "/"+id)
					b, _ := json.Marshal(map[string]string{"trace_id": trace, "id": id})
					w.Write(append(b, '\n'))
				}
			}
		}
		return
	}
	query := q.Get("query")
	if !strings.HasPrefix(query, "INSERT INTO ") {
		f.unknownCalled = true
		http.Error(w, "unexpected", http.StatusBadRequest)
		return
	}
	call := insertCall{query: query, skip: q.Get("input_format_skip_unknown_fields"), nulls: q.Get("input_format_null_as_default"), rawRow: string(body)}
	if f.refuseStrict && call.skip == "0" {
		w.Header().Set("X-ClickHouse-Exception-Code", "117")
		http.Error(w, "Code: 117. DB::Exception: Unknown field found while parsing JSONEachRow format: input_item_hashes", http.StatusBadRequest)
		return
	}
	if startDays(body) > 100 {
		// max_partitions_per_insert_block is 100 by default.
		http.Error(w, "Code: 252. DB::Exception: Too many partitions for single INSERT block (more than 100). (TOO_MANY_PARTS)", http.StatusInternalServerError)
		return
	}
	sc := bufio.NewScanner(bytes.NewReader(body))
	sc.Buffer(nil, 1<<20)
	for sc.Scan() {
		var row map[string]any
		if err := json.Unmarshal(sc.Bytes(), &row); err != nil {
			f.t.Errorf("insert body is not JSONEachRow: %v", err)
		}
		call.rows = append(call.rows, row)
		if query == "INSERT INTO spans FORMAT JSONEachRow" {
			f.present[row["trace_id"].(string)+"/"+row["id"].(string)] = true
		}
	}
	f.inserts = append(f.inserts, call)
	if f.failStored && query == "INSERT INTO spans FORMAT JSONEachRow" {
		f.failStored = false
		http.Error(w, "stored, answer lost", http.StatusInternalServerError)
		return
	}
	if f.onInsert != nil {
		f.onInsert()
	}
}

// startDays counts the distinct start_time days of an insert body.
func startDays(body []byte) int {
	days := map[string]bool{}
	for _, l := range bytes.Split(bytes.TrimSpace(body), []byte("\n")) {
		var row struct {
			Start string `json:"start_time"`
		}
		if json.Unmarshal(l, &row) == nil {
			day, _, _ := strings.Cut(row.Start, " ")
			days[day] = true
		}
	}
	return len(days)
}

func (f *fakeCH) insertedIDs(table string) []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	var ids []string
	for _, c := range f.inserts {
		if c.query == "INSERT INTO "+table+" FORMAT JSONEachRow" {
			for _, r := range c.rows {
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
		"input": marker, "_version": json.Number("1765800000123456789"),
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
	env := map[string]string{"FI_CH_URL": srv.URL, "FI_CH_DATABASE": "default"}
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
	ch, srv := newFakeCH(t)
	ch.present["tkept/kept"] = true // stored, or tombstoned: either way present
	content := strings.Join([]string{
		spanLine(t, "kept", time.Hour, nil),
		spanLine(t, "inline", time.Hour, map[string]any{"_dead_letter_reason": "unencodable: x"}),
		spanLine(t, "pointer", time.Hour, map[string]any{"input_item_hashes": []string{"h"}, "payload_encoding": "pointer"}),
		spanLine(t, "old", 200*24*time.Hour, nil),
		`{"id":"tr1","project_id":"` + projectA + `","created_at":"` + ts(time.Hour) + `","_version":7,"_dead_letter_table":"traces"}`,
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
	if got := ch.insertedIDs("spans"); strings.Join(got, ",") != "inline,pointer" {
		t.Errorf("spans inserted %v, want inline and pointer once each", got)
	}
	if got := ch.insertedIDs("traces"); strings.Join(got, ",") != "tr1" {
		t.Errorf("traces inserted %v", got)
	}
	for _, c := range ch.inserts {
		if strings.Contains(c.rawRow, "_dead_letter_reason") || strings.Contains(c.rawRow, "_dead_letter_table") {
			t.Error("collector dead-letter keys were sent to ClickHouse")
		}
		// A replayed span arrives now: continuous evaluation finds new spans
		// by _version. A curated row keeps its own, or it could beat a newer one.
		for _, row := range c.rows {
			version, _ := row["_version"].(float64)
			if c.query == "INSERT INTO spans FORMAT JSONEachRow" && version < float64(started) {
				t.Errorf("span _version %v is before the replay", version)
			}
			if c.query == "INSERT INTO traces FORMAT JSONEachRow" && version != 7 {
				t.Errorf("traces _version %v, want its own", version)
			}
		}
		pointer := strings.Contains(c.rawRow, "input_item_hashes")
		if (pointer && c.skip != "0") || (!pointer && c.skip != "1") || c.nulls != "1" {
			t.Errorf("insert %q pointer=%v with skip_unknown_fields=%q null_as_default=%q", c.query, pointer, c.skip, c.nulls)
		}
		if pointer && len(c.rows) != 1 {
			t.Error("pointer rows must be sent apart from inline rows")
		}
	}
	if ch.unknownCalled {
		t.Error("the tool sent a request that is neither the existence SELECT nor an INSERT")
	}
	if _, err := os.Stat(path + doneSuffix); err != nil {
		t.Error("snapshot was not renamed .done")
	}
	if _, err := os.Stat(path + progressSuffix); !os.IsNotExist(err) {
		t.Error("progress file left behind after a complete run")
	}
	rem := readLines(t, path+remainderSuffix)
	if len(rem) != 3 || !strings.Contains(rem[0], `"id":"old"`) || !strings.Contains(rem[1], "DROP TABLE") || !strings.HasPrefix(rem[2], "{not json") {
		t.Errorf("remainder %q", rem)
	}
	if s.Remainder[reasonTooOld] != 1 || s.Remainder[reasonUnknownTable] != 1 || s.Remainder[reasonMalformed] != 1 {
		t.Errorf("remainder reasons %v", s.Remainder)
	}
	info, err := os.Stat(path + remainderSuffix)
	if err != nil || info.Mode().Perm() != 0o600 {
		t.Error("remainder file must be 0600")
	}
}

func TestIncludeOlderThanRetention(t *testing.T) {
	ch, srv := newFakeCH(t)
	path := writeSnapshot(t, spanLine(t, "old", 200*24*time.Hour, nil)+"\n")
	if _, err := runTool(t, srv, "--file", path, "--apply", "--include-older-than-retention"); err != nil {
		t.Fatal(err)
	}
	if got := ch.insertedIDs("spans"); len(got) != 1 {
		t.Errorf("confirmed old row not replayed: %v", got)
	}
	ch2, srv2 := newFakeCH(t)
	path2 := writeSnapshot(t, spanLine(t, "old", 10*24*time.Hour, nil)+"\n")
	if _, err := runTool(t, srv2, "--file", path2, "--apply", "--max-age", "168h"); err != nil {
		t.Fatal(err)
	}
	if got := ch2.insertedIDs("spans"); len(got) != 0 {
		t.Errorf("row older than --max-age replayed: %v", got)
	}
}

// manyDaysSnapshot is a snapshot of 260 spans, s0 to s259, that go twice
// through the same 130 start_time days.
func manyDaysSnapshot(t *testing.T, extra map[string]any) string {
	t.Helper()
	var content strings.Builder
	for i := range 260 {
		row := map[string]any{"start_time": time.Date(2025, 1, 1, 12, 0, 0, 0, time.UTC).AddDate(0, 0, i%130).Format(rowTime)}
		maps.Copy(row, extra)
		content.WriteString(spanLine(t, fmt.Sprintf("s%d", i), 0, row) + "\n")
	}
	return writeSnapshot(t, content.String())
}

// Spans over more than 100 start_time days go out as inserts of at most 100
// days each: every span is stored once and none is left over.
func TestSpansOverManyDaysAreSplit(t *testing.T) {
	for _, tc := range []struct {
		name, group, skip string
		extra             map[string]any
	}{
		{"inline", "spans", "1", nil},
		{"pointer", "spans_pointer", "0", map[string]any{"payload_envelope": "x"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ch, srv := newFakeCH(t)
			path := manyDaysSnapshot(t, tc.extra)
			out, err := runTool(t, srv, "--file", path, "--apply", "--include-older-than-retention")
			if err != nil {
				t.Fatal(err)
			}
			if s := lastSummary(t, out); !s.Done || s.Inserted[tc.group] != 260 || len(s.Remainder) != 0 {
				t.Errorf("summary %+v, want all 260 spans inserted", s)
			}
			if len(ch.inserts) != 2 {
				t.Errorf("%d inserts, want 2", len(ch.inserts))
			}
			for _, c := range ch.inserts {
				if c.skip != tc.skip {
					t.Errorf("skip_unknown_fields=%q, want %q", c.skip, tc.skip)
				}
			}
			times := map[string]int{}
			for _, id := range ch.insertedIDs("spans") {
				times[id]++
			}
			for i := range 260 {
				if id := fmt.Sprintf("s%d", i); times[id] != 1 {
					t.Errorf("span %s inserted %d times, want once", id, times[id])
				}
			}
		})
	}
}

// When one of those inserts fails, only its own lines go to the remainder.
func TestSpansOverManyDaysKeepOnlyTheFailedInsert(t *testing.T) {
	ch, srv := newFakeCH(t)
	ch.failStored = true // the first insert: the first 100 days, 200 spans
	path := manyDaysSnapshot(t, nil)
	out, err := runTool(t, srv, "--file", path, "--apply", "--include-older-than-retention")
	if err != nil {
		t.Fatal(err)
	}
	if s := lastSummary(t, out); s.Remainder[reasonInsertFailed] != 200 || s.Inserted["spans"] != 60 {
		t.Errorf("summary %+v, want 200 spans in the remainder and 60 inserted", s)
	}
	if rem := readLines(t, path+remainderSuffix); len(rem) != 200 {
		t.Errorf("remainder has %d lines, want 200", len(rem))
	}
}

func TestPreviewWritesNothing(t *testing.T) {
	ch, srv := newFakeCH(t)
	path := writeSnapshot(t, spanLine(t, "a", time.Hour, nil)+"\n"+spanLine(t, "old", 200*24*time.Hour, nil)+"\n")
	out, err := runTool(t, srv, "--file", path)
	if err != nil {
		t.Fatal(err)
	}
	s := lastSummary(t, out)
	if s.Mode != "preview" || s.Inserted["spans"] != 1 || s.Remainder[reasonTooOld] != 1 || s.Done {
		t.Errorf("summary %+v", s)
	}
	if len(ch.inserts) != 0 {
		t.Error("preview inserted rows")
	}
	entries, _ := os.ReadDir(filepath.Dir(path))
	if len(entries) != 1 {
		t.Errorf("preview created files: %v", entries)
	}
}

func TestResumeAfterFailedBatchInsertsOnce(t *testing.T) {
	ch, srv := newFakeCH(t)
	path := writeSnapshot(t, spanLine(t, "a", time.Hour, nil)+"\n"+spanLine(t, "old", 200*24*time.Hour, nil)+"\n"+spanLine(t, "b", time.Hour, nil)+"\n")
	ch.failSelectAt = 3 // the second batch's existence check (two SELECTs a batch)
	if _, err := runTool(t, srv, "--file", path, "--apply", "--batch-rows", "2"); err == nil {
		t.Fatal("a failed existence check must stop the run")
	}
	p, err := loadProgress(path + progressSuffix)
	if err != nil || p.Line != 2 {
		t.Fatalf("progress %+v, %v", p, err)
	}
	ch.failSelectAt = 0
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
	if got := ch.insertedIDs("spans"); strings.Join(got, ",") != "a,b" {
		t.Errorf("spans inserted %v, want each once", got)
	}
	if rem := readLines(t, path+remainderSuffix); len(rem) != 1 {
		t.Errorf("remainder has %d lines, want the old row once", len(rem))
	}
}

func TestPointerSchemaRefusalGoesToRemainder(t *testing.T) {
	ch, srv := newFakeCH(t)
	ch.refuseStrict = true
	path := writeSnapshot(t, spanLine(t, "p", time.Hour, map[string]any{"payload_envelope": "x"})+"\n"+spanLine(t, "i", time.Hour, nil)+"\n")
	out, err := runTool(t, srv, "--file", path, "--apply")
	if err != nil {
		t.Fatal(err)
	}
	if s := lastSummary(t, out); s.Remainder[reasonSchemaRefused] != 1 || s.Inserted["spans"] != 1 {
		t.Errorf("summary %+v", s)
	}
	for _, c := range ch.inserts {
		if strings.Contains(c.rawRow, "payload_envelope") {
			t.Error("a refused pointer row was sent again on the lenient URL")
		}
	}
	if rem := readLines(t, path+remainderSuffix); len(rem) != 1 || !strings.Contains(rem[0], `"id":"p"`) {
		t.Errorf("remainder %q", rem)
	}
}

func TestPartialTrailingLineAndGrowthKeepSnapshot(t *testing.T) {
	_, srv := newFakeCH(t)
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

	ch, srv2 := newFakeCH(t)
	grow := writeSnapshot(t, spanLine(t, "b", time.Hour, nil)+"\n")
	late := spanLine(t, "late", time.Hour, nil) + "\n"
	var once sync.Once
	ch.onInsert = func() {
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
	_, srv := newFakeCH(t)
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
	env := func(k string) string { return map[string]string{"FI_CH_URL": "http://ch:8123"}[k] }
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
		t.Error("missing FI_CH_URL accepted")
	}
	o, err := parseOptions([]string{"--file", "x"}, env)
	if err != nil || o.apply || o.maxAge != 120*24*time.Hour {
		t.Errorf("defaults: apply=%v maxAge=%v err=%v", o.apply, o.maxAge, err)
	}
}

func TestSpanInsertSentOnceAndRemainderRechecks(t *testing.T) {
	ch, srv := newFakeCH(t)
	ch.failStored = true // stored, but the answer is a 500: a retry would double-count
	path := writeSnapshot(t, spanLine(t, "a", time.Hour, nil)+"\n")
	out, err := runTool(t, srv, "--file", path, "--apply")
	if err != nil {
		t.Fatal(err)
	}
	if s := lastSummary(t, out); s.Remainder[reasonInsertFailed] != 1 {
		t.Errorf("summary %+v", s)
	}
	if got := ch.insertedIDs("spans"); len(got) != 1 {
		t.Fatalf("spans insert sent %d times, want once", len(got))
	}
	out, err = runTool(t, srv, "--file", path+remainderSuffix, "--apply")
	if err != nil {
		t.Fatal(err)
	}
	if s := lastSummary(t, out); !s.Done || s.AlreadyPresent != 1 {
		t.Errorf("remainder replay summary %+v", s)
	}
	if got := ch.insertedIDs("spans"); len(got) != 1 {
		t.Errorf("stored span inserted again: %v", got)
	}
}

func TestDeletedTraceIsNotBroughtBack(t *testing.T) {
	ch, srv := newFakeCH(t)
	ch.deleted["tgone"] = true
	content := strings.Join([]string{
		spanLine(t, "gone", time.Hour, nil),
		spanLine(t, "live", time.Hour, nil),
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
	if s.Remainder[reasonTraceDeleted] != 2 || s.Remainder[reasonInvalidSpan] != 1 {
		t.Errorf("summary %+v", s)
	}
	if got := ch.insertedIDs("spans"); strings.Join(got, ",") != "live" {
		t.Errorf("spans inserted %v, want only the live trace's span", got)
	}
	if got := ch.insertedIDs("traces"); strings.Join(got, ",") != "tlive" {
		t.Errorf("traces inserted %v, want only the live trace", got)
	}
}

func TestRemainderBeingWrittenIsNotReplayed(t *testing.T) {
	_, srv := newFakeCH(t)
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
