package main

import (
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/observedcatalog"
	"github.com/future-agi/future-agi/fi-collector/pkg/tdbwriter"
)

func exampleScope() observedcatalog.Scope {
	return observedcatalog.Scope{OrganizationID: "00000000-0000-4000-8000-000000000010", WorkspaceID: "00000000-0000-4000-8000-000000000020", ProjectID: "00000000-0000-4000-8000-000000000030"}
}

func exampleSpan(scope observedcatalog.Scope) observedcatalog.ScopedSpan {
	return observedcatalog.ScopedSpan{OrganizationID: scope.OrganizationID, WorkspaceID: scope.WorkspaceID, Row: map[string]any{
		"project_id": scope.ProjectID, "org_id": scope.OrganizationID, "trace_id": "t", "id": "a", "start_time": "2026-01-01 12:01:00.000000",
		"attrs_string": map[string]string{"company_id": "001", "unicode": "Straße"},
		"attrs_number": map[string]float64{"latency": 1.25}, "attrs_bool": map[string]uint8{"enabled": 1},
		"attributes_extra": map[string]any{"array": []any{"one", true, 2}, "empty": []any{}, "map": map[string]any{"a": 1}}, "model": "m",
	}}
}

// stored is row, one of the collector's, as TrajectDB returns it.
func stored(t testing.TB, row map[string]any) map[string]any {
	t.Helper()
	at, err := time.Parse(observedcatalog.TimeLayout, row["start_time"].(string))
	if err != nil {
		t.Fatal(err)
	}
	attributes := map[string]any{
		"project_id": row["project_id"], "org_id": row["org_id"], "_version": 1, "is_deleted": false,
		"service_name": "s", "environment": "default", "resource_attrs": "{}",
	}
	for name, value := range row["attrs_string"].(map[string]string) {
		attributes[name] = value
	}
	for name, value := range row["attrs_number"].(map[string]float64) {
		attributes[name] = value
	}
	for name, value := range row["attrs_bool"].(map[string]uint8) {
		attributes[name] = value == 1
	}
	extra, err := json.Marshal(row["attributes_extra"])
	if err != nil {
		t.Fatal(err)
	}
	attributes["attributes_extra"] = string(extra)
	return map[string]any{
		"project_id": row["project_id"], "org_id": row["org_id"], "trace_id": row["trace_id"], "span_id": row["id"],
		"start_ns": strconv.FormatInt(at.UnixNano(), 10), "model": row["model"],
		"attributes": attributes, "attributes_extra": string(extra), "resource_attrs": "{}",
	}
}

// sourceServer answers every page request with rows, moved to the requested
// hour, unless they are before the request's cursor.
func sourceServer(t testing.TB, rows ...map[string]any) *httptest.Server {
	t.Helper()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		query := r.URL.Query()
		if query.Get("readonly") != "1" {
			t.Error("source read is not read-only")
		}
		start, err := strconv.ParseInt(query.Get("param_start"), 10, 64)
		if err != nil {
			t.Error("invalid hour", err)
		}
		after := spanKey{query.Get("param_trace"), query.Get("param_span")}
		for _, row := range rows {
			if !(spanKey{row["trace_id"].(string), row["span_id"].(string)}).after(after) {
				continue
			}
			row = maps.Clone(row)
			row["start_ns"] = strconv.FormatInt(start+int64(time.Minute), 10)
			if err := json.NewEncoder(w).Encode(row); err != nil {
				t.Error(err)
			}
		}
	}))
	t.Cleanup(server.Close)
	return server
}

func testReader(t testing.TB, url string) *sourceReader {
	t.Helper()
	reader, err := newSourceReader(tdbwriter.Config{URL: url, APIKey: "test-key"})
	if err != nil {
		t.Fatal(err)
	}
	return reader
}

var exampleHour = time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)

func readPage(t testing.TB, body string, size int) ([]map[string]any, error) {
	t.Helper()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { fmt.Fprint(w, body) }))
	defer server.Close()
	return testReader(t, server.URL).page(context.Background(), exampleScope().ProjectID, exampleHour, spanKey{}, size)
}

// The attributes column mixes the span's attributes with the resource's, the
// overflow's scalars and the table's own columns. Only the first belong in the
// typed maps.
func TestPageSeparatesTheSpansOwnAttributes(t *testing.T) {
	rows, err := readPage(t, `{"project_id":"p","org_id":"o","trace_id":"t","span_id":"a","start_ns":"1767268860000001999","model":"gpt",
"attributes":{"company":"001","n":3,"big":9007199254740993,"yes":true,"no":false,"native":{"a":1},"both":"span","attr.project_id":"sent","host":"h1","count":2.0,"text":"overflow",
"project_id":"p","org_id":"o","_version":1,"is_deleted":false,"ingested_at_ns":5,"input":"in","service_name":"svc","environment":"prod","release":"r","observation_type":"span","semconv_source":"otel",
"attributes_extra":"{}","resource_attrs":"{}"},
"attributes_extra":"{\"text\":\"overflow\",\"list\":[1,\"x\"]}","resource_attrs":"{\"host\":\"h1\",\"count\":2,\"both\":\"resource\"}"}
{"project_id":"p","org_id":null,"trace_id":"t","span_id":"b","start_ns":1767268860000000000,"model":null,"attributes":{},"attributes_extra":"","resource_attrs":null}
`, 10)
	if err != nil {
		t.Fatal(err)
	}
	want := []map[string]any{
		{
			"project_id": "p", "org_id": "o", "trace_id": "t", "id": "a", "start_time": "2026-01-01 12:01:00.000001", "model": "gpt",
			"attrs_string":     map[string]string{"company": "001", "both": "span", "attr.project_id": "sent"},
			"attrs_number":     map[string]float64{"n": 3, "big": 9007199254740992},
			"attrs_bool":       map[string]uint8{"yes": 1, "no": 0},
			"attributes_extra": map[string]any{"text": "overflow", "list": []any{json.Number("1"), "x"}, "native": map[string]any{"a": json.Number("1")}},
		},
		{
			"project_id": "p", "org_id": "", "trace_id": "t", "id": "b", "start_time": "2026-01-01 12:01:00.000000",
			"attrs_string": map[string]string{}, "attrs_number": map[string]float64{}, "attrs_bool": map[string]uint8{}, "attributes_extra": map[string]any{},
		},
	}
	if !reflect.DeepEqual(rows, want) {
		t.Fatalf("rows =\n%v\nwant\n%v", rows, want)
	}
}

func TestPageRejectsWhatItCannotReadExactly(t *testing.T) {
	good := `{"project_id":"p","org_id":"o","trace_id":"t","span_id":"a","start_ns":"1767268860000000000","attributes":{},"attributes_extra":"{}","resource_attrs":"{}"}` + "\n"
	if rows, err := readPage(t, good, 1); err != nil || len(rows) != 1 {
		t.Fatal("the unchanged span must be read", err)
	}
	for name, body := range map[string]string{
		"partial JSON":       good + `{"trace_id":`,
		"not JSON":           "Code: 1. DB::Exception",
		"more than asked":    good + strings.Replace(good, `"a"`, `"b"`, 1),
		"no trace":           strings.Replace(good, `"trace_id":"t"`, `"trace_id":""`, 1),
		"no span":            strings.Replace(good, `"span_id":"a"`, `"span_id":""`, 1),
		"no time":            strings.Replace(good, `"1767268860000000000"`, `"0"`, 1),
		"time not a number":  strings.Replace(good, `"1767268860000000000"`, `"2026-01-01"`, 1),
		"no attributes":      strings.Replace(good, `"attributes":{}`, `"attributes":null`, 1),
		"infinite number":    strings.Replace(good, `"attributes":{}`, `"attributes":{"n":1e999}`, 1),
		"overflow not JSON":  strings.Replace(good, `"attributes_extra":"{}"`, `"attributes_extra":"{} trailing"`, 1),
		"overflow no object": strings.Replace(good, `"attributes_extra":"{}"`, `"attributes_extra":"[]"`, 1),
		"resource not JSON":  strings.Replace(good, `"resource_attrs":"{}"`, `"resource_attrs":"{"`, 1),
	} {
		t.Run(name, func(t *testing.T) {
			if rows, err := readPage(t, body, 1); err == nil {
				t.Fatalf("accepted %v", rows)
			}
		})
	}
	if _, err := readPage(t, good+good, 5); err == nil {
		t.Fatal("a repeated span must fail the page: the cursor would not advance")
	}
}

func TestSourceReadsWithoutSendingOrShowingServerData(t *testing.T) {
	var requests []*http.Request
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requests = append(requests, r.Clone(context.Background()))
		w.Header().Set("X-TrajectDB-Error-Class", "forbidden")
		http.Error(w, "private source value", http.StatusForbidden)
	}))
	defer server.Close()
	reader := testReader(t, server.URL)
	after := spanKey{Trace: `a\nb`, Span: "it's"}
	_, err := reader.page(context.Background(), "p", exampleHour, after, 7)
	if err == nil || strings.Contains(err.Error(), "private") || !strings.Contains(err.Error(), "403") {
		t.Fatalf("err = %v, want the status without the server's text", err)
	}
	if len(requests) != 1 {
		t.Fatalf("%d requests, want one", len(requests))
	}
	r := requests[0]
	if r.URL.Query().Get("readonly") != "1" || r.Header.Get("Authorization") != "Bearer test-key" {
		t.Fatal("the read must be read-only and authenticated")
	}
	for name, want := range map[string]string{
		"param_project": "p", "param_start": "1767268800000000000", "param_end": "1767272400000000000",
		"param_trace": `a\\nb`, "param_span": "it's", "param_limit": "7",
	} {
		if got := r.URL.Query().Get(name); got != want {
			t.Errorf("%s = %q, want %q", name, got, want)
		}
	}

	server.Close()
	if _, err := reader.page(context.Background(), "p", exampleHour, after, 7); err == nil || strings.Contains(err.Error(), "127.0.0.1") {
		t.Fatalf("err = %v, want a failure that does not name the endpoint", err)
	}
}

func TestSourceNamesAMissingTable(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Error(w, "Code: 60. no such table", http.StatusNotFound)
	}))
	defer server.Close()
	if _, err := testReader(t, server.URL).page(context.Background(), "p", exampleHour, spanKey{}, 1); err == nil || !strings.Contains(err.Error(), "apply its schema") {
		t.Fatal(err)
	}
}

func TestSourceAcceptsALargePage(t *testing.T) {
	if maxResponseBytes != 512<<20 {
		t.Fatal("source response limit must be 512 MiB")
	}
	value := strings.Repeat("x", 33<<20)
	row := exampleSpan(exampleScope()).Row
	row["attrs_string"] = map[string]string{"large": value}
	rows, err := testReader(t, sourceServer(t, stored(t, row)).URL).page(context.Background(), "p", exampleHour, spanKey{}, 1)
	if err != nil || len(rows) != 1 || rows[0]["attrs_string"].(map[string]string)["large"] != value {
		t.Fatalf("a 33 MiB page was not read whole: %v", err)
	}
}

func TestSourceConfigFromEnv(t *testing.T) {
	collector := map[string]string{"FI_TRAJECTDB_URL": "http://collector:4318", "FI_TRAJECTDB_API_KEY_FILE": "/run/key", "FI_TRAJECTDB_DATABASE": "main"}
	for name, c := range map[string]struct {
		own  map[string]string
		want tdbwriter.Config
	}{
		"the collector's": {nil, tdbwriter.Config{URL: "http://collector:4318", APIKeyFile: "/run/key", Database: "main"}},
		"own key": {map[string]string{"API_KEY": "read-only"},
			tdbwriter.Config{URL: "http://collector:4318", APIKey: "read-only", Database: "main"}},
		"own server": {map[string]string{"URL": "https://other"}, tdbwriter.Config{URL: "https://other"}},
	} {
		env := maps.Clone(collector)
		for key, value := range c.own {
			env["FI_OBSERVED_BACKFILL_TRAJECTDB_"+key] = value
		}
		got, err := sourceConfigFromEnv(func(key string) string { return env[key] })
		if err != nil || !reflect.DeepEqual(got, c.want) {
			t.Errorf("%s: %+v (%v), want %+v", name, got, err, c.want)
		}
	}
	if _, err := sourceConfigFromEnv(func(string) string { return "" }); err == nil {
		t.Error("a source without a URL was accepted")
	}
	for _, origin := range []string{"https://u:p@example.com", "https://example.com/?readonly=0", "file:///etc/passwd"} {
		if _, err := newSourceReader(tdbwriter.Config{URL: origin}); err == nil {
			t.Errorf("unsafe source URL %s accepted", origin)
		}
	}
}

func TestCheckpointResumeOwnershipAndBinding(t *testing.T) {
	path := filepath.Join(t.TempDir(), "progress.json")
	lock, err := lockCheckpoint(path)
	if err != nil {
		t.Fatal(err)
	}
	defer lock.Close()
	if other, err := lockCheckpoint(path); err == nil {
		other.Close()
		t.Fatal("concurrent ownership accepted")
	}
	start := time.Date(2026, 1, 1, 12, 20, 0, 0, time.UTC)
	value, err := loadCheckpoint(path, "source-and-destination", start)
	if err != nil || value.Hour.Minute() != 0 {
		t.Fatal("invalid initial checkpoint", err)
	}
	value.Pages, value.After = 4, spanKey{"t", "a"}
	if err := saveCheckpoint(path, value); err != nil {
		t.Fatal(err)
	}
	resumed, err := loadCheckpoint(path, value.Binding, start)
	if err != nil || resumed != value {
		t.Fatal("resume failed", err)
	}
	if _, err := loadCheckpoint(path, "different-scope", start); err == nil {
		t.Fatal("wrong binding accepted")
	}
	info, _ := os.Stat(path)
	if info.Mode().Perm() != 0600 {
		t.Fatal("checkpoint permissions too broad")
	}
	alias := filepath.Join(t.TempDir(), "alias")
	if err := os.Symlink(path, alias); err != nil {
		t.Fatal(err)
	}
	if _, err := loadCheckpoint(alias, value.Binding, start); err == nil {
		t.Fatal("checkpoint symlink accepted")
	}
}

func TestSpanKeysOrderByTraceThenSpan(t *testing.T) {
	ordered := []spanKey{{}, {"a", "a"}, {"a", "b"}, {"ab", "a"}, {"b", "a"}}
	for i, left := range ordered {
		for j, right := range ordered {
			if left.after(right) != (i > j) {
				t.Errorf("%v after %v = %t", left, right, left.after(right))
			}
		}
	}
}
