package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func testRow(version string, value string) map[string]any {
	return map[string]any{"observation_type": "span", "service_name": "service", "trace_id": "trace", "id": "span", "_version": version, "attrs_string": map[string]any{"key": value}, "is_deleted": json.Number("0")}
}

func sourceReaderRequestHandler(username, password string, next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotUsername, gotPassword, ok := r.BasicAuth()
		if r.Method != http.MethodPost || !ok || gotUsername != username || gotPassword != password {
			http.NotFound(w, r)
			return
		}
		next.ServeHTTP(w, r)
	})
}

func TestLatestSourceVersionsAndTombstones(t *testing.T) {
	key, _ := rowKey(testRow("1", "old"))
	newer := testRow("2", "new")
	for _, rows := range [][]map[string]any{{testRow("1", "old"), newer}, {newer, testRow("1", "old"), newer}} {
		got, err := latestRows(rows, []physicalKey{key})
		if err != nil || len(got) != 1 || got[0]["_version"] != "2" {
			t.Fatalf("latest: %v %v", got, err)
		}
	}
	deleted := testRow("3", "new")
	deleted["is_deleted"] = json.Number("1")
	got, err := latestRows([]map[string]any{newer, deleted}, []physicalKey{key})
	if err != nil || got[0]["is_deleted"] != json.Number("1") {
		t.Fatal("tombstone must reach caller before filtering", err)
	}
}

func TestSourcePageRejectsAmbiguousOrMissingData(t *testing.T) {
	key, _ := rowKey(testRow("1", "old"))
	for name, rows := range map[string][]map[string]any{
		"conflicting_version": {testRow("2", "one"), testRow("2", "two")},
		"missing_identity":    {},
		"invalid_version":     {testRow("bad", "one")},
	} {
		t.Run(name, func(t *testing.T) {
			if _, err := latestRows(rows, []physicalKey{key}); err == nil {
				t.Fatal("accepted invalid page")
			}
		})
	}
	other := testRow("1", "one")
	other["service_name"] = "another service"
	if _, err := latestRows([]map[string]any{other}, []physicalKey{key}); err == nil {
		t.Fatal("accepted wrong physical identity")
	}
}

func TestLatestSourceIgnoresObsoleteConflictsInAnyOrder(t *testing.T) {
	key, _ := rowKey(testRow("1", "old"))
	for _, tombstone := range []json.Number{"0", "1"} {
		latest := testRow("2", "new")
		latest["is_deleted"] = tombstone
		for _, rows := range [][]map[string]any{
			{testRow("1", "one"), testRow("1", "two"), latest},
			{latest, testRow("1", "one"), testRow("1", "two")},
			{testRow("1", "one"), latest, testRow("1", "two")},
		} {
			selected, err := latestRows(rows, []physicalKey{key})
			if err != nil || len(selected) != 1 || selected[0]["_version"] != "2" || selected[0]["is_deleted"] != tombstone {
				t.Fatalf("obsolete conflict affected latest state: %v %v", selected, err)
			}
		}
	}
}

func TestSourceClientIsSelectOnlyAndDoesNotLeakServerData(t *testing.T) {
	var calls atomic.Int32
	server := httptest.NewServer(sourceReaderRequestHandler("readonly", "test", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.URL.Query().Get("readonly") != "1" || r.URL.Query().Get("result_overflow_mode") != "throw" {
			t.Error("unbounded/non-readonly query")
		}
		w.WriteHeader(http.StatusForbidden)
		fmt.Fprint(w, "private source value")
	})))
	defer server.Close()
	stray, err := http.Get(server.URL)
	if err != nil {
		t.Fatal(err)
	}
	stray.Body.Close()
	if stray.StatusCode != http.StatusNotFound {
		t.Fatalf("stray request status: got %d, want %d", stray.StatusCode, http.StatusNotFound)
	}
	reader, err := newSourceReader(server.URL, "source", "readonly", "test")
	if err != nil {
		t.Fatal(err)
	}
	for _, sql := range []string{"INSERT INTO spans VALUES (1)", "SELECT 1; DROP TABLE spans"} {
		if _, err := reader.selectRows(context.Background(), sql, nil); err == nil {
			t.Fatal("accepted a write")
		}
	}
	if calls.Load() != 0 {
		t.Fatal("write attempted")
	}
	_, err = reader.selectRows(context.Background(), "SELECT 1", nil)
	if err == nil || strings.Contains(err.Error(), "private") {
		t.Fatal("raw server error exposed", err)
	}
	if calls.Load() != 1 {
		t.Fatalf("reader request was not checked: got %d calls", calls.Load())
	}
	if _, err := reader.selectRows(context.Background(), "SELECT 1", url.Values{"readonly": {"0"}}); err == nil {
		t.Fatal("settings override accepted")
	}
}

func TestSourceClientDoesNotAcceptPartialJSON(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { fmt.Fprint(w, "{\"id\":\"one\"}\n{\"id\":") }))
	defer server.Close()
	reader, _ := newSourceReader(server.URL, "source", "readonly", "test")
	if _, err := reader.selectRows(context.Background(), "SELECT 1", nil); err == nil {
		t.Fatal("partial result accepted")
	}
}

func TestSourceClientAcceptsResultAbove32MiBWithBoundedSettings(t *testing.T) {
	if maxResponseBytes != 512<<20 {
		t.Fatal("source response limit must be 512 MiB")
	}
	value := strings.Repeat("x", 33<<20)
	var calls atomic.Int32
	server := httptest.NewServer(sourceReaderRequestHandler("readonly", "test", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		for key, want := range map[string]string{
			"max_result_bytes": "536870912", "max_memory_usage": "536870912",
			"max_bytes_to_read": "1073741824", "max_threads": "1",
			"max_execution_time": "30", "readonly": "1",
			"result_overflow_mode": "throw", "wait_end_of_query": "1",
		} {
			if got := r.URL.Query().Get(key); got != want {
				t.Errorf("%s: got %q, want %q", key, got, want)
			}
		}
		fmt.Fprintf(w, "{\"value\":\"%s\"}\n", value)
	})))
	defer server.Close()
	stray, err := http.Get(server.URL)
	if err != nil {
		t.Fatal(err)
	}
	stray.Body.Close()
	if stray.StatusCode != http.StatusNotFound {
		t.Fatalf("stray request status: got %d, want %d", stray.StatusCode, http.StatusNotFound)
	}
	reader, err := newSourceReader(server.URL, "source", "readonly", "test")
	if err != nil {
		t.Fatal(err)
	}
	rows, err := reader.selectRows(context.Background(), "SELECT value", nil)
	if err != nil || len(rows) != 1 || rows[0]["value"] != value {
		t.Fatalf("complete result above the previous limit was not accepted: %v", err)
	}
	if calls.Load() != 1 {
		t.Fatalf("reader request was not checked: got %d calls", calls.Load())
	}
}

func TestSourceClientRejectsLateExceptionHeaderOnHTTP200(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("X-ClickHouse-Exception-Code", "159")
		w.WriteHeader(http.StatusOK)
	}))
	defer server.Close()
	reader, _ := newSourceReader(server.URL, "source", "readonly", "test")
	if _, err := reader.selectRows(context.Background(), "SELECT 1", nil); err == nil {
		t.Fatal("late exception was mistaken for an empty page")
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
	value.Pages = 4
	if err := saveCheckpoint(path, value); err != nil {
		t.Fatal(err)
	}
	resumed, err := loadCheckpoint(path, value.Binding, start)
	if err != nil || resumed.Pages != 4 {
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

func TestPhysicalKeyDoesNotJoinWithAmbiguousDelimiter(t *testing.T) {
	one := physicalKey{"a\x00b", "c", "trace", "span"}
	two := physicalKey{"a", "b\x00c", "trace", "span"}
	if one == two || one.after(two) == two.after(one) {
		t.Fatal("physical identities collided")
	}
}
