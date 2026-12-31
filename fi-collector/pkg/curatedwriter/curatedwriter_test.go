package curatedwriter

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/internal/tdbtest"
	"github.com/future-agi/future-agi/fi-collector/pkg/tdbwriter"
)

// newTestWriter builds a tdbwriter.Writer pointed at the given httptest URL.
func newTestWriter(t *testing.T, url string) *tdbwriter.Writer {
	t.Helper()
	w, err := tdbwriter.New(tdbwriter.Config{
		URL:            url,
		Database:       "default",
		Table:          "spans",
		MaxRetries:     2,
		InitialBackoff: 2 * time.Millisecond,
		MaxBackoff:     10 * time.Millisecond,
		RequestTimeout: time.Second,
		DeadLetterFile: filepath.Join(t.TempDir(), "dead.jsonl"),
	})
	if err != nil {
		t.Fatalf("tdbwriter.New: %v", err)
	}
	// Close the dead-letter files before t.TempDir is removed.
	t.Cleanup(func() { _ = w.Close() })
	return w
}

// captured is one insert the fake TrajectDB received.
type captured struct {
	table string
	rows  []map[string]any
}

// fakeTrajectDB returns an httptest server that records each INSERT's target
// table and decoded JSONEachRow rows. `fail` (if set) forces an HTTP 500 so the
// best-effort path can be exercised.
func fakeTrajectDB(t *testing.T, fail bool, sink *[]captured) *httptest.Server {
	t.Helper()
	return tdbtest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		table := tdbtest.Table(r)
		body, _ := io.ReadAll(r.Body)
		if !tdbtest.IsInsert(r) { // the read of the stored first_seen
			if fail {
				w.WriteHeader(http.StatusInternalServerError)
			}
			return
		}
		var rows []map[string]any
		for _, line := range strings.Split(strings.TrimSpace(string(body)), "\n") {
			if line == "" {
				continue
			}
			var m map[string]any
			if err := json.Unmarshal([]byte(line), &m); err != nil {
				t.Errorf("server: bad JSONEachRow line %q: %v", line, err)
				continue
			}
			rows = append(rows, m)
		}
		*sink = append(*sink, captured{table: table, rows: rows})
		if fail {
			w.WriteHeader(http.StatusInternalServerError)
			_, _ = w.Write([]byte("forced"))
		}
	}))
}

func find(sink []captured, table string) (captured, bool) {
	for _, c := range sink {
		if c.table == table {
			return c, true
		}
	}
	return captured{}, false
}

// statefulDimensionDB is a small ReplacingMergeTree-like fake used by the
// concurrency tests. It answers stored-row lookups and applies only the
// highest-version insert for each dimension id.
type statefulDimensionDB struct {
	sync.Mutex
	rows map[string]map[string]map[string]any
}

func newStatefulDimensionDB(t *testing.T) (*statefulDimensionDB, *httptest.Server) {
	t.Helper()
	state := &statefulDimensionDB{rows: map[string]map[string]map[string]any{
		tableEndUsers: {}, tableTraceSessions: {},
	}}
	srv := tdbtest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		if tdbtest.IsInsert(r) {
			table := tdbtest.Table(r)
			lines := 0
			state.Lock()
			for _, line := range strings.Split(strings.TrimSpace(string(body)), "\n") {
				if line == "" {
					continue
				}
				lines++
				var row map[string]any
				if err := json.Unmarshal([]byte(line), &row); err != nil {
					t.Errorf("stateful server: bad row: %v", err)
					continue
				}
				idColumn := "end_user_id"
				if table == tableTraceSessions {
					idColumn = "trace_session_id"
				}
				id, _ := row[idColumn].(string)
				version, _ := row["version"].(float64)
				old, exists := state.rows[table][id]
				oldVersion, _ := old["version"].(float64)
				if !exists || version >= oldVersion {
					state.rows[table][id] = row
				}
			}
			state.Unlock()
			_, _ = fmt.Fprintf(w, "OK %d\n", lines)
			return
		}
		table := ""
		if strings.Contains(string(body), "FROM "+tableEndUsers) {
			table = tableEndUsers
		} else if strings.Contains(string(body), "FROM "+tableTraceSessions) {
			table = tableTraceSessions
		}
		if table == "" {
			return
		}
		state.Lock()
		defer state.Unlock()
		for id, row := range state.rows[table] {
			out := map[string]any{
				"id":      id,
				"seen":    row["first_seen"],
				"deleted": row["is_deleted"],
			}
			if table == tableEndUsers {
				out["hash"], out["traits"] = row["user_id_hash"], row["metadata"]
			}
			encoded, _ := json.Marshal(out)
			_, _ = w.Write(append(encoded, '\n'))
		}
	}))
	return state, srv
}

// --------------------------------------------------------------------------
// Dedup: N identities across M distinct → exactly M rows.
// --------------------------------------------------------------------------

func TestBatch_DedupWithinBatch(t *testing.T) {
	b := NewBatch()
	// 5 "spans" across 2 distinct end_users and 3 distinct sessions. Duplicate
	// ids repeat; the batch must collapse to one row per distinct id.
	euA := EndUser{ProjectID: "p", EndUserID: "eu-A", OrganizationID: "o", UserID: "ua", UserIDType: "email"}
	euB := EndUser{ProjectID: "p", EndUserID: "eu-B", OrganizationID: "o", UserID: "ub"}
	b.AddEndUser(euA)
	b.AddEndUser(euA) // dup
	b.AddEndUser(euB)
	b.AddEndUser(euA) // dup
	b.AddEndUser(euB) // dup

	b.AddSession(Session{ProjectID: "p", TraceSessionID: "s-1", ExternalSessionID: "one"})
	b.AddSession(Session{ProjectID: "p", TraceSessionID: "s-2", ExternalSessionID: "two"})
	b.AddSession(Session{ProjectID: "p", TraceSessionID: "s-1", ExternalSessionID: "one"}) // dup
	b.AddSession(Session{ProjectID: "p", TraceSessionID: "s-3", ExternalSessionID: "three"})

	if got := len(b.EndUsers()); got != 2 {
		t.Errorf("end_users dedup: got %d rows want 2", got)
	}
	if got := len(b.Sessions()); got != 3 {
		t.Errorf("trace_sessions dedup: got %d rows want 3", got)
	}
	// First-occurrence wins → insertion order preserved.
	if b.EndUsers()[0].EndUserID != "eu-A" || b.EndUsers()[1].EndUserID != "eu-B" {
		t.Errorf("end_users order: %+v", b.EndUsers())
	}
}

// A later span of the same user replaces the hash / metadata only when it
// carries them; "" / "{}" (the converter's absent values) never erase them.
func TestBatch_DedupKeepsLastCarriedHashAndMetadata(t *testing.T) {
	base := EndUser{ProjectID: "p", EndUserID: "eu-A", OrganizationID: "o", UserID: "ua"}
	full := base
	full.UserIDHash, full.Metadata = "H1", `{"plan":"pro"}`
	bare := base
	bare.UserIDHash, bare.Metadata = "", "{}"
	h2 := bare
	h2.UserIDHash = "H2"
	free := bare
	free.Metadata = `{"plan":"free"}`

	cases := []struct {
		name     string
		spans    []EndUser
		wantHash string
		wantMeta string
	}{
		{"full then bare", []EndUser{full, bare}, "H1", `{"plan":"pro"}`},
		{"bare then full", []EndUser{bare, full}, "H1", `{"plan":"pro"}`},
		{"full, bare, hash only", []EndUser{full, bare, h2}, "H2", `{"plan":"pro"}`},
		{"full then metadata only", []EndUser{full, free}, "H1", `{"plan":"free"}`},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			b := NewBatch()
			for _, eu := range tc.spans {
				b.AddEndUser(eu)
			}
			if got := len(b.EndUsers()); got != 1 {
				t.Fatalf("rows: got %d want 1", got)
			}
			got := b.EndUsers()[0]
			if got.UserIDHash != tc.wantHash || got.Metadata != tc.wantMeta {
				t.Errorf("got hash=%q meta=%q want hash=%q meta=%q",
					got.UserIDHash, got.Metadata, tc.wantHash, tc.wantMeta)
			}
		})
	}
}

// A row without hash and metadata is versioned at the epoch so it never
// replaces a stored row in curated_end_users; a row carrying either is `now`.
// The cases are shared with the Python writer's test.
func TestEndUserRow_VersionEpochWithoutHashAndMetadata(t *testing.T) {
	raw, err := os.ReadFile("testdata/end_user_carries.json")
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		Cases []struct {
			Name            string `json:"name"`
			UserIDHash      string `json:"user_id_hash"`
			Metadata        string `json:"metadata"`
			CarriesHash     bool   `json:"carries_hash"`
			CarriesMetadata bool   `json:"carries_metadata"`
			Version         string `json:"version"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	if len(doc.Cases) == 0 {
		t.Fatal("testdata/end_user_carries.json has no cases")
	}
	now := time.Date(2026, 6, 1, 12, 30, 45, 123456000, time.UTC)
	nowText := formatDateTime64(now)
	versions := map[string]uint64{"epoch": 0, "now": uint64(now.UnixNano())}
	base := EndUser{ProjectID: "p", EndUserID: "eu-A", OrganizationID: "o", UserID: "ua"}
	for _, tc := range doc.Cases {
		t.Run(tc.Name, func(t *testing.T) {
			eu := base
			eu.UserIDHash, eu.Metadata = tc.UserIDHash, tc.Metadata
			if eu.carriesHash() != tc.CarriesHash || eu.carriesMetadata() != tc.CarriesMetadata {
				t.Errorf("carries: got hash=%v meta=%v want hash=%v meta=%v",
					eu.carriesHash(), eu.carriesMetadata(), tc.CarriesHash, tc.CarriesMetadata)
			}
			want, ok := versions[tc.Version]
			if !ok {
				t.Fatalf("unknown version %q", tc.Version)
			}
			row := endUserRow(eu, now)
			if row["version"] != want {
				t.Errorf("version: got %v want %v", row["version"], want)
			}
			if row["first_seen"] != nowText {
				t.Errorf("first_seen: got %v want %v", row["first_seen"], nowText)
			}
		})
	}
}

func TestBatch_EmptyAndBlankIDsIgnored(t *testing.T) {
	b := NewBatch()
	if !b.Empty() {
		t.Error("fresh batch must be Empty")
	}
	b.AddEndUser(EndUser{EndUserID: ""}) // blank id → ignored
	b.AddSession(Session{TraceSessionID: ""})
	if !b.Empty() {
		t.Error("blank-id adds must not populate the batch")
	}
}

// --------------------------------------------------------------------------
// Write: rows land in the right tables with the right columns.
// --------------------------------------------------------------------------

func TestWrite_EndUsersAndSessions_ColumnMapping(t *testing.T) {
	var sink []captured
	srv := fakeTrajectDB(t, false, &sink)
	defer srv.Close()

	cw := New(newTestWriter(t, srv.URL))

	b := NewBatch()
	b.AddEndUser(EndUser{
		ProjectID:      "11111111-1111-4111-8111-111111111111",
		EndUserID:      "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
		OrganizationID: "22222222-2222-4222-8222-222222222222",
		UserID:         "sarthak@futureagi.com",
		UserIDType:     "email",
		UserIDHash:     "deadbeef",
		Metadata:       `{"plan":"pro"}`,
	})
	b.AddSession(Session{
		ProjectID:         "11111111-1111-4111-8111-111111111111",
		TraceSessionID:    "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
		ExternalSessionID: "sess-123",
	})

	now := time.Date(2026, 6, 1, 12, 30, 45, 123456000, time.UTC)
	if err := cw.Write(context.Background(), b, now); err != nil {
		t.Fatalf("Write: %v", err)
	}

	// curated_end_users row — every column present + correct.
	euCap, ok := find(sink, tableEndUsers)
	if !ok {
		t.Fatalf("no insert into %s; captured: %+v", tableEndUsers, sink)
	}
	if len(euCap.rows) != 1 {
		t.Fatalf("end_users rows: got %d want 1", len(euCap.rows))
	}
	eu := euCap.rows[0]
	wantEU := map[string]any{
		"project_id":   "11111111-1111-4111-8111-111111111111",
		"end_user_id":  "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
		"org_id":       "22222222-2222-4222-8222-222222222222",
		"user_id":      "sarthak@futureagi.com",
		"user_id_type": "email",
		"user_id_hash": "deadbeef",
		"metadata":     `{"plan":"pro"}`,
	}
	for k, want := range wantEU {
		if eu[k] != want {
			t.Errorf("end_users[%s]: got %#v want %#v", k, eu[k], want)
		}
	}
	// Exactly these columns: TrajectDB does not refuse one the table lacks.
	wantCols := []string{
		"project_id", "end_user_id", "org_id", "user_id", "user_id_type",
		"user_id_hash", "metadata", "first_seen", "version", "is_deleted",
	}
	assertExactKeys(t, "end_users", eu, wantCols)

	// is_deleted = 0 (JSONEachRow decodes the UInt8 as a number).
	if f, _ := eu["is_deleted"].(float64); f != 0 {
		t.Errorf("end_users.is_deleted: got %#v want 0", eu["is_deleted"])
	}
	if eu["version"] != float64(now.UnixNano()) {
		t.Errorf("end_users.version = %#v, want %d", eu["version"], now.UnixNano())
	}
	assertDateTime64(t, "end_users.first_seen", eu["first_seen"])

	// curated_trace_sessions row.
	sCap, ok := find(sink, tableTraceSessions)
	if !ok {
		t.Fatalf("no insert into %s", tableTraceSessions)
	}
	if len(sCap.rows) != 1 {
		t.Fatalf("trace_sessions rows: got %d want 1", len(sCap.rows))
	}
	s := sCap.rows[0]
	if s["project_id"] != "11111111-1111-4111-8111-111111111111" ||
		s["trace_session_id"] != "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb" ||
		s["external_session_id"] != "sess-123" {
		t.Errorf("trace_sessions row mismatch: %#v", s)
	}
	assertExactKeys(t, "trace_sessions", s, []string{
		"project_id", "trace_session_id", "external_session_id",
		"first_seen", "version", "is_deleted",
	})
	if s["version"] != float64(now.UnixNano()) {
		t.Errorf("trace_sessions.version = %#v, want %d", s["version"], now.UnixNano())
	}
}

// A user without a type gets "", never null: user_id_type is a String, and
// TrajectDB would keep the null, which no `= ”` filter finds.
func TestWrite_EmptyTypeIsNotNull(t *testing.T) {
	var sink []captured
	srv := fakeTrajectDB(t, false, &sink)
	defer srv.Close()
	cw := New(newTestWriter(t, srv.URL))

	b := NewBatch()
	b.AddEndUser(EndUser{
		ProjectID: "p", EndUserID: "eu-1", OrganizationID: "o",
		UserID: "u1", UserIDType: "", UserIDHash: "", Metadata: "{}",
	})
	if err := cw.Write(context.Background(), b, time.Now().UTC()); err != nil {
		t.Fatalf("Write: %v", err)
	}
	euCap, _ := find(sink, tableEndUsers)
	if v := euCap.rows[0]["user_id_type"]; v != "" {
		t.Errorf(`user_id_type = %#v, want ""`, v)
	}
}

func TestWrite_PartialEndUserUpdatesPreserveStoredFields(t *testing.T) {
	state, srv := newStatefulDimensionDB(t)
	defer srv.Close()
	cw := New(newTestWriter(t, srv.URL))
	base := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	eu := EndUser{ProjectID: "p", EndUserID: "eu-1", OrganizationID: "o", UserID: "u", UserIDType: "email", UserIDHash: "h1", Metadata: `{"a":1}`, FirstSeen: base}
	b := NewBatch()
	b.AddEndUser(eu)
	if err := cw.Write(context.Background(), b, base); err != nil {
		t.Fatalf("initial Write: %v", err)
	}

	partialHash := NewBatch()
	partialHash.AddEndUser(EndUser{ProjectID: "p", EndUserID: "eu-1", OrganizationID: "o", UserID: "u", UserIDType: "email", UserIDHash: "h2", Metadata: "{}", FirstSeen: base.Add(time.Minute)})
	if err := cw.Write(context.Background(), partialHash, base.Add(time.Minute)); err != nil {
		t.Fatalf("hash-only Write: %v", err)
	}
	partialMetadata := NewBatch()
	partialMetadata.AddEndUser(EndUser{ProjectID: "p", EndUserID: "eu-1", OrganizationID: "o", UserID: "u", UserIDType: "email", Metadata: `{"b":2}`, FirstSeen: base.Add(2 * time.Minute)})
	if err := cw.Write(context.Background(), partialMetadata, base.Add(2*time.Minute)); err != nil {
		t.Fatalf("metadata-only Write: %v", err)
	}

	state.Lock()
	row := state.rows[tableEndUsers]["eu-1"]
	state.Unlock()
	if row["user_id_hash"] != "h2" || row["metadata"] != `{"b":2}` {
		t.Fatalf("partial updates lost fields: hash=%#v metadata=%#v", row["user_id_hash"], row["metadata"])
	}
}

func TestWrite_ConcurrentDrainsKeepEarliestFirstSeenAndFields(t *testing.T) {
	state, srv := newStatefulDimensionDB(t)
	defer srv.Close()
	cw := New(newTestWriter(t, srv.URL))
	base := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	seed := NewBatch()
	seed.AddEndUser(EndUser{ProjectID: "p", EndUserID: "eu-race", OrganizationID: "o", UserID: "u", UserIDType: "email", UserIDHash: "h1", Metadata: `{"a":1}`, FirstSeen: base.Add(time.Hour)})
	seed.AddSession(Session{ProjectID: "p", TraceSessionID: "s-race", ExternalSessionID: "s", FirstSeen: base.Add(time.Hour)})
	if err := cw.Write(context.Background(), seed, base.Add(time.Hour)); err != nil {
		t.Fatalf("seed Write: %v", err)
	}

	start := make(chan struct{})
	errs := make(chan error, 2)
	for _, eu := range []EndUser{
		{ProjectID: "p", EndUserID: "eu-race", OrganizationID: "o", UserID: "u", UserIDType: "email", UserIDHash: "h2", FirstSeen: base},
		{ProjectID: "p", EndUserID: "eu-race", OrganizationID: "o", UserID: "u", UserIDType: "email", Metadata: `{"b":2}`, FirstSeen: base},
	} {
		go func(eu EndUser) {
			<-start
			batch := NewBatch()
			batch.AddEndUser(eu)
			batch.AddSession(Session{ProjectID: "p", TraceSessionID: "s-race", ExternalSessionID: "s", FirstSeen: base})
			errs <- cw.Write(context.Background(), batch, base.Add(2*time.Hour))
		}(eu)
	}
	close(start)
	for range 2 {
		if err := <-errs; err != nil {
			t.Fatalf("concurrent Write: %v", err)
		}
	}

	state.Lock()
	user := state.rows[tableEndUsers]["eu-race"]
	session := state.rows[tableTraceSessions]["s-race"]
	state.Unlock()
	if user["user_id_hash"] != "h2" || user["metadata"] != `{"b":2}` {
		t.Fatalf("concurrent drains lost fields: hash=%#v metadata=%#v", user["user_id_hash"], user["metadata"])
	}
	if user["first_seen"] != formatDateTime64(base) || session["first_seen"] != formatDateTime64(base) {
		t.Fatalf("concurrent drains lost earliest first_seen: user=%v session=%v", user["first_seen"], session["first_seen"])
	}
}

// --------------------------------------------------------------------------
// A stored-dimension lookup failure does not fall through to an insert. The
// caller receives the error and can retry the whole drain without advancing
// first_seen from a partial read.
// --------------------------------------------------------------------------

func TestWrite_StoredLookupErrorDoesNotInsertDimensions(t *testing.T) {
	var sink []captured
	srv := fakeTrajectDB(t, true /*fail*/, &sink)
	defer srv.Close()
	cw := New(newTestWriter(t, srv.URL))

	b := NewBatch()
	b.AddEndUser(EndUser{ProjectID: "p", EndUserID: "eu-1", OrganizationID: "o", UserID: "u1", Metadata: "{}"})
	b.AddSession(Session{ProjectID: "p", TraceSessionID: "s-1", ExternalSessionID: "x"})

	// Must not panic. The failed lookup is returned and neither dimension table
	// is written from an incomplete view of the stored rows.
	err := cw.Write(context.Background(), b, time.Now().UTC())
	if err == nil {
		t.Fatal("expected a non-nil stored lookup error")
	}
	if !strings.Contains(err.Error(), "read first_seen") {
		t.Errorf("err %q does not report the stored lookup failure", err)
	}
	if _, ok := find(sink, tableEndUsers); ok {
		t.Error("end_users insert must not run after a stored lookup failure")
	}
	if _, ok := find(sink, tableTraceSessions); ok {
		t.Error("trace_sessions insert must not run after a stored lookup failure")
	}
}

func TestWrite_NilAndEmptyBatch_Noop(t *testing.T) {
	var sink []captured
	srv := fakeTrajectDB(t, false, &sink)
	defer srv.Close()
	cw := New(newTestWriter(t, srv.URL))

	if err := cw.Write(context.Background(), nil, time.Now().UTC()); err != nil {
		t.Errorf("nil batch must be a no-op, got %v", err)
	}
	if err := cw.Write(context.Background(), NewBatch(), time.Now().UTC()); err != nil {
		t.Errorf("empty batch must be a no-op, got %v", err)
	}
	if len(sink) != 0 {
		t.Errorf("no-op writes must not reach TrajectDB; captured %d", len(sink))
	}
}

// --------------------------------------------------------------------------
// Helpers
// --------------------------------------------------------------------------

func assertExactKeys(t *testing.T, label string, row map[string]any, want []string) {
	t.Helper()
	wantSet := make(map[string]bool, len(want))
	for _, k := range want {
		wantSet[k] = true
		if _, ok := row[k]; !ok {
			t.Errorf("%s: missing column %q", label, k)
		}
	}
	for k := range row {
		if !wantSet[k] {
			t.Errorf("%s: unexpected column %q (not in schema)", label, k)
		}
	}
}

// assertDateTime64 checks the value is the DateTime64(6) text form
// "YYYY-MM-DD HH:MM:SS.ffffff" — i.e. parses with that layout.
func assertDateTime64(t *testing.T, label string, v any) {
	t.Helper()
	s, ok := v.(string)
	if !ok {
		t.Errorf("%s: not a string (%T)", label, v)
		return
	}
	if _, err := time.Parse("2006-01-02 15:04:05.000000", s); err != nil {
		t.Errorf("%s: %q is not DateTime64(6) text: %v", label, s, err)
	}
}

// traces: the root-span-derived `traces` row, for direct-to-collector SDK & sim
// traffic.

func TestBatch_TraceDedupWithinBatch(t *testing.T) {
	b := NewBatch()
	// Only the root span calls AddTrace; even if a producer emits two roots, the
	// batch must collapse to one row.
	b.AddTrace(Trace{ID: "t-1", ProjectID: "p", Name: "first"})
	b.AddTrace(Trace{ID: "t-2", ProjectID: "p"})
	b.AddTrace(Trace{ID: "t-1", ProjectID: "p", Name: "dup-loses"}) // dup id → dropped
	b.AddTrace(Trace{ID: ""})                                       // blank id → ignored

	if got := len(b.Traces()); got != 2 {
		t.Fatalf("traces dedup: got %d want 2", got)
	}
	// First-occurrence wins → insertion order + first value preserved.
	if b.Traces()[0].ID != "t-1" || b.Traces()[0].Name != "first" {
		t.Errorf("first-occurrence-wins violated: %+v", b.Traces()[0])
	}
}

// The traces table is keyed (project_id, id), so the same trace id exported to two
// projects must keep one row per project, first occurrence per project winning.
func TestBatch_TraceDedupPerProject(t *testing.T) {
	b := NewBatch()
	b.AddTrace(Trace{ID: "t-1", ProjectID: "p-A", Name: "a-first"})
	b.AddTrace(Trace{ID: "t-1", ProjectID: "p-B", Name: "b-first"})
	b.AddTrace(Trace{ID: "t-1", ProjectID: "p-A", Name: "a-dup-loses"})
	b.AddTrace(Trace{ID: "t-1", ProjectID: "p-B", Name: "b-dup-loses"})

	ts := b.Traces()
	if len(ts) != 2 {
		t.Fatalf("traces per project: got %d want 2 (%+v)", len(ts), ts)
	}
	if ts[0].ProjectID != "p-A" || ts[0].Name != "a-first" {
		t.Errorf("row 0: got %+v want project p-A name a-first", ts[0])
	}
	if ts[1].ProjectID != "p-B" || ts[1].Name != "b-first" {
		t.Errorf("row 1: got %+v want project p-B name b-first", ts[1])
	}
}

// A true duplicate (same project, same id) still collapses to one row.
func TestBatch_TraceSameProjectSameIDDedups(t *testing.T) {
	b := NewBatch()
	b.AddTrace(Trace{ID: "t-1", ProjectID: "p-A", Name: "first"})
	b.AddTrace(Trace{ID: "t-1", ProjectID: "p-A", Name: "dup-loses"})

	ts := b.Traces()
	if len(ts) != 1 {
		t.Fatalf("same (project, id): got %d rows want 1 (%+v)", len(ts), ts)
	}
	if ts[0].ProjectID != "p-A" || ts[0].Name != "first" {
		t.Errorf("first-occurrence-wins violated: %+v", ts[0])
	}
}

// The drain path folds per-payload batches through Merge; a trace id seen under
// two projects across two payloads must still land as one row per project.
func TestBatch_Merge_TraceDedupPerProject(t *testing.T) {
	a := NewBatch()
	a.AddTrace(Trace{ID: "t-1", ProjectID: "p-A", Name: "a-first"})
	other := NewBatch()
	other.AddTrace(Trace{ID: "t-1", ProjectID: "p-B", Name: "b-first"})
	// Same (project, id) as a's row: must lose to it.
	other.AddTrace(Trace{ID: "t-1", ProjectID: "p-A", Name: "a-dup-loses"})
	other.AddTrace(Trace{ID: "t-2", ProjectID: "p-B", Name: "t2"})
	a.Merge(other)

	ts := a.Traces()
	if len(ts) != 3 {
		t.Fatalf("Merge per-project traces: got %d want 3 (%+v)", len(ts), ts)
	}
	want := []struct{ id, project, name string }{
		{"t-1", "p-A", "a-first"},
		{"t-1", "p-B", "b-first"},
		{"t-2", "p-B", "t2"},
	}
	for i, w := range want {
		if ts[i].ID != w.id || ts[i].ProjectID != w.project || ts[i].Name != w.name {
			t.Errorf("row %d: got %+v want id=%s project=%s name=%s", i, ts[i], w.id, w.project, w.name)
		}
	}
}

func TestBatch_TraceContributesToNonEmpty(t *testing.T) {
	b := NewBatch()
	if !b.Empty() {
		t.Fatal("fresh batch must be Empty")
	}
	// A trace-only batch (no end_user / session) must still flush.
	b.AddTrace(Trace{ID: "t-1", ProjectID: "p"})
	if b.Empty() {
		t.Error("a batch with only a trace must NOT be Empty (else the trace never flushes)")
	}
}

func TestBatch_Merge_FoldsTraces(t *testing.T) {
	a := NewBatch()
	a.AddTrace(Trace{ID: "t-1", ProjectID: "p"})
	other := NewBatch()
	other.AddTrace(Trace{ID: "t-1", ProjectID: "p"}) // dup across batches
	other.AddTrace(Trace{ID: "t-2", ProjectID: "p"})
	a.Merge(other)
	if got := len(a.Traces()); got != 2 {
		t.Errorf("Merge must dedup traces across batches: got %d want 2", got)
	}
}

func TestWrite_Traces_ColumnMapping(t *testing.T) {
	var sink []captured
	srv := fakeTrajectDB(t, false, &sink)
	defer srv.Close()
	cw := New(newTestWriter(t, srv.URL))

	b := NewBatch()
	b.AddTrace(Trace{
		ID:        "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
		ProjectID: "11111111-1111-4111-8111-111111111111",
		Name:      "agent.run",
		Input:     "hi",
		Output:    "hello",
		SessionID: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
		CreatedAt: "2026-06-01 12:30:45.123456",
		Version:   1700000000000000000,
	})
	now := time.Date(2026, 6, 1, 12, 30, 46, 0, time.UTC)
	if err := cw.Write(context.Background(), b, now); err != nil {
		t.Fatalf("Write: %v", err)
	}

	tCap, ok := find(sink, tableTraces)
	if !ok {
		t.Fatalf("no insert into %s; captured: %+v", tableTraces, sink)
	}
	if len(tCap.rows) != 1 {
		t.Fatalf("traces rows: got %d want 1", len(tCap.rows))
	}
	row := tCap.rows[0]
	wantStr := map[string]any{
		"trace_id":              "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
		"project_id":            "11111111-1111-4111-8111-111111111111",
		"name":                  "agent.run",
		"input":                 "hi",
		"output":                "hello",
		"trace_session_id":      "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
		"error_analysis_status": "PENDING",
		"created_at":            "2026-06-01 12:30:45.123456",
	}
	for k, want := range wantStr {
		if row[k] != want {
			t.Errorf("traces[%s]: got %#v want %#v", k, row[k], want)
		}
	}
	assertExactKeys(t, "traces", row, []string{
		"trace_id", "project_id", "name", "trace_session_id", "input", "output",
		"error_analysis_status", "created_at", "updated_at", "is_deleted", "version",
	})
	assertDateTime64(t, "traces.updated_at", row["updated_at"])
	if f, _ := row["is_deleted"].(float64); f != 0 {
		t.Errorf("traces.is_deleted: got %#v want 0", row["is_deleted"])
	}
	// version (UInt64 → JSONEachRow → float64) must be the root span's start
	// nanos, so the app mirror's later time.time_ns wins.
	if f, _ := row["version"].(float64); f != 1700000000000000000 {
		t.Errorf("traces.version: got %#v want 1700000000000000000", row["version"])
	}
}

// TestWrite_Traces_NameSessionOmittedWhenEmpty: empty Name/SessionID must be
// OMITTED, so the columns take their defaults.
func TestWrite_Traces_NameSessionOmittedWhenEmpty(t *testing.T) {
	var sink []captured
	srv := fakeTrajectDB(t, false, &sink)
	defer srv.Close()
	cw := New(newTestWriter(t, srv.URL))

	b := NewBatch()
	b.AddTrace(Trace{
		ID:        "dddddddd-dddd-4ddd-8ddd-dddddddddddd",
		ProjectID: "11111111-1111-4111-8111-111111111111",
		CreatedAt: "2026-06-01 12:30:45.123456",
		Version:   1700000000000000000,
	})
	if err := cw.Write(context.Background(), b, time.Now().UTC()); err != nil {
		t.Fatalf("Write: %v", err)
	}
	tCap, _ := find(sink, tableTraces)
	row := tCap.rows[0]
	if _, present := row["name"]; present {
		t.Errorf("empty Name must be omitted, got %#v", row["name"])
	}
	if _, present := row["trace_session_id"]; present {
		t.Errorf("empty SessionID must be omitted, got %#v", row["trace_session_id"])
	}
	// input/output keep their non-null String DEFAULT '' (present, empty).
	if row["input"] != "" || row["output"] != "" {
		t.Errorf("input/output must be present empty strings: in=%#v out=%#v", row["input"], row["output"])
	}
}

func TestTraceRow_IncludesTagsWhenPresent(t *testing.T) {
	now := time.Date(2026, 12, 14, 1, 2, 3, 0, time.UTC)

	withTags := traceRow(Trace{
		ID:        "t-1",
		ProjectID: "p-1",
		Tags:      `["prod","canary"]`,
		CreatedAt: "2026-12-14 01:02:03.000000",
		Version:   42,
	}, now)
	if got := withTags["tags"]; got != `["prod","canary"]` {
		t.Fatalf("traceRow tags = %#v, want %q", got, `["prod","canary"]`)
	}

	withoutTags := traceRow(Trace{
		ID:        "t-2",
		ProjectID: "p-1",
		Tags:      "[]",
		CreatedAt: "2026-12-14 01:02:03.000000",
		Version:   43,
	}, now)
	if _, present := withoutTags["tags"]; present {
		t.Fatalf("expected empty tags to be omitted so the column default applies, got %#v", withoutTags["tags"])
	}

	b := NewBatch()
	b.AddTrace(Trace{ID: "t-1", ProjectID: "p-1", Tags: `["a"]`})
	b.AddTraceTags("p-1", "t-1", `["b","a"]`)
	if got := b.Traces()[0].Tags; got != `["a","b"]` {
		t.Fatalf("merged trace tags = %#v, want %q", got, `["a","b"]`)
	}
}
