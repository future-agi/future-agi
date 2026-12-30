package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"sync"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/observedcatalog"
)

func testEnvironment() map[string]string {
	return map[string]string{
		"FI_PG_DSN":                         "postgres://test:test@127.0.0.1:15543/test",
		"FI_TRAJECTDB_URL":                  "http://127.0.0.1:14318",
		"FI_OBSERVED_CATALOG_KAFKA_BROKERS": "127.0.0.1:19094",
	}
}

func TestBackfillDefaultsToPreviewAndValidatesSelection(t *testing.T) {
	env := testEnvironment()
	getenv := func(key string) string { return env[key] }
	selection := func(since, until string, more ...string) []string {
		return append([]string{"--project", exampleScope().ProjectID, "--since", since, "--until", until}, more...)
	}
	const since, until = "2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"
	cfg, err := parseOptions(selection(since, until), getenv)
	if err != nil || cfg.apply {
		t.Fatal("preview not default", err)
	}
	for name, args := range map[string][]string{
		"apply without checkpoint": selection(since, until, "--apply"),
		"unbounded page":           selection(since, until, "--page-size", "257"),
		"removed legacy import":    selection(since, until, "--source", "legacy"),
		"empty range":              selection(since, since),
		"before 1970":              selection("1969-12-31T00:00:00Z", until),
		"after 2262":               selection(since, "2300-01-01T00:00:00Z"),
	} {
		if _, err := parseOptions(args, getenv); err == nil {
			t.Errorf("%s accepted", name)
		}
	}
	env["FI_OBSERVED_CATALOG_MAX_KEYS_PER_SPAN"] = "500"
	cfg, err = parseOptions(selection(since, until), getenv)
	if err != nil || cfg.limits.MaxKeysPerSpan != 500 {
		t.Fatal("backfill differs from live extraction limits", err)
	}
	delete(env, "FI_TRAJECTDB_URL")
	if _, err := parseOptions(selection(since, until), getenv); err == nil {
		t.Fatal("a source without a URL accepted")
	}
}

type testScopeReader struct {
	scope    observedcatalog.Scope
	calls    int
	changeAt int
}

func (r *testScopeReader) Scope(context.Context, string) (observedcatalog.Scope, error) {
	r.calls++
	if r.changeAt > 0 && r.calls >= r.changeAt {
		return observedcatalog.Scope{}, errors.New("deleted project")
	}
	return r.scope, nil
}

type testPublisher struct {
	calls int
	fail  bool
}

func (p *testPublisher) Publish(context.Context, observedcatalog.Batch) error {
	p.calls++
	if p.fail {
		return errors.New("broker unavailable")
	}
	return nil
}

func TestFailedPublishOrOwnershipChangeNeverAdvancesCheckpoint(t *testing.T) {
	for _, scenario := range []string{"publish", "ownership"} {
		t.Run(scenario, func(t *testing.T) {
			scope := exampleScope()
			source := sourceServer(t, stored(t, exampleSpan(scope).Row))
			cfg := options{project: scope.ProjectID, source: testReader(t, source.URL), since: exampleHour, until: exampleHour.Add(time.Hour), apply: true, checkpointPath: filepath.Join(t.TempDir(), "progress.json"), maxPages: 1, pageSize: 2, limits: observedcatalog.DefaultLimits()}
			ownership := &testScopeReader{scope: scope}
			publisher := &testPublisher{fail: true}
			if scenario == "ownership" {
				ownership.changeAt = 2
			}
			if err := runSpans(context.Background(), cfg, ownership, publisher, &bytes.Buffer{}); err == nil {
				t.Fatal("failure reported success")
			}
			if _, err := os.Stat(cfg.checkpointPath); !errors.Is(err, os.ErrNotExist) {
				t.Fatal("checkpoint advanced before acknowledgement")
			}
			if want := map[string]int{"publish": 1, "ownership": 0}[scenario]; publisher.calls != want {
				t.Fatalf("published %d times, want %d", publisher.calls, want)
			}
		})
	}
}

func TestCheckpointBindsSourceAndDestinationNotCredentials(t *testing.T) {
	env := testEnvironment()
	binding := func(name, value string) string {
		t.Helper()
		getenv := func(key string) string {
			if key == name {
				return value
			}
			return env[key]
		}
		cfg, err := parseOptions([]string{"--project", exampleScope().ProjectID, "--since", "2026-01-01T00:00:00Z", "--until", "2026-01-02T00:00:00Z", "--apply", "--checkpoint", "/tmp/progress.json"}, getenv)
		if err != nil {
			t.Fatal(err)
		}
		return scanBinding(cfg, exampleScope())
	}
	first := binding("", "")
	if binding("FI_TRAJECTDB_API_KEY", "rotated") != first {
		t.Fatal("credential rotation changed scan binding")
	}
	for name, value := range map[string]string{
		"FI_TRAJECTDB_URL": "http://other:4318", "FI_TRAJECTDB_DATABASE": "other", "FI_OBSERVED_CATALOG_KAFKA_TOPIC": "new-topic",
	} {
		if binding(name, value) == first {
			t.Errorf("a checkpoint could resume with another %s", name)
		}
	}
}

// The read path derives coverage from min(first_seen) in the index. Replaying
// the oldest hour first drives that floor to its final value on page one, so a
// scan that is still hours from done reports the index as covering all retained
// history. Descending keeps source spans below the floor until the scan really
// has finished, which is the condition the read path already checks. Nothing
// else pins the direction: every other case here spans a single hour, where
// ascending and descending are indistinguishable.
func TestSpanScanReplaysNewestHourFirst(t *testing.T) {
	scope := exampleScope()
	row := stored(t, exampleSpan(scope).Row)

	var mu sync.Mutex
	var requested []time.Time
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start, err := strconv.ParseInt(r.URL.Query().Get("param_start"), 10, 64)
		if err != nil {
			t.Error(err)
		}
		mu.Lock()
		requested = append(requested, time.Unix(0, start).UTC())
		mu.Unlock()
		_ = json.NewEncoder(w).Encode(row)
	}))
	defer server.Close()

	since := time.Date(2026, 1, 1, 9, 0, 0, 0, time.UTC)
	until := since.Add(5 * time.Hour)
	cfg := options{
		project: scope.ProjectID, source: testReader(t, server.URL), since: since, until: until,
		checkpointPath: filepath.Join(t.TempDir(), "progress.json"),
		maxPages:       50, pageSize: 2, limits: observedcatalog.DefaultLimits(),
	}
	if err := runSpans(context.Background(), cfg, &testScopeReader{scope: scope}, &testPublisher{}, &bytes.Buffer{}); err != nil {
		t.Fatalf("scan failed: %v", err)
	}

	want := []time.Time{
		since.Add(4 * time.Hour), since.Add(3 * time.Hour), since.Add(2 * time.Hour),
		since.Add(time.Hour), since,
	}
	if len(requested) != len(want) {
		t.Fatalf("scanned %d hours, want %d: %v", len(requested), len(want), requested)
	}
	for i, hour := range want {
		if !requested[i].Equal(hour) {
			t.Fatalf("hour %d was %s, want %s (full order: %v)", i, requested[i], hour, requested)
		}
	}
}

// --until is exclusive, so a value exactly on the hour must not start the scan
// in a bucket that can hold no rows.
func TestExclusiveUntilSelectsTheLastHourThatCanHoldRows(t *testing.T) {
	base := time.Date(2026, 1, 1, 9, 0, 0, 0, time.UTC)
	for _, c := range []struct{ until, want time.Time }{
		{base, base.Add(-time.Hour)},
		{base.Add(time.Second), base},
		{base.Add(59 * time.Minute), base},
	} {
		if got := lastHour(c.until); !got.Equal(c.want) {
			t.Fatalf("lastHour(%s) = %s, want %s", c.until, got, c.want)
		}
	}
}

// A resumable scan has to accept its own freshly-seeded checkpoint. --until on
// an exact hour selects no rows in its own bucket, so seeding there put the
// scan outside its own bounds and it refused to start:
//
//	checkpoint hour is outside requested scan
//
// Only the integration suite exercised --apply, so unit coverage missed it.
func TestApplyAcceptsItsOwnFreshCheckpoint(t *testing.T) {
	scope := exampleScope()
	source := sourceServer(t, stored(t, exampleSpan(scope).Row))
	for _, until := range []time.Time{
		exampleHour.Add(time.Hour),        // exactly on the hour
		exampleHour.Add(90 * time.Minute), // mid-hour
	} {
		t.Run(until.Format("15:04"), func(t *testing.T) {
			cfg := options{
				project: scope.ProjectID, source: testReader(t, source.URL), since: exampleHour, until: until,
				apply: true, checkpointPath: filepath.Join(t.TempDir(), "progress.json"),
				maxPages: 20, pageSize: 2, limits: observedcatalog.DefaultLimits(),
			}
			if err := runSpans(context.Background(), cfg, &testScopeReader{scope: scope}, &testPublisher{}, &bytes.Buffer{}); err != nil {
				t.Fatalf("fresh --apply scan refused to run: %v", err)
			}
			// And the checkpoint it wrote must be resumable by the same command.
			if err := runSpans(context.Background(), cfg, &testScopeReader{scope: scope}, &testPublisher{}, &bytes.Buffer{}); err != nil {
				t.Fatalf("resume from own checkpoint failed: %v", err)
			}
		})
	}
}

// The cursor after a full page is its last span, so the scan reads each span
// once and then moves to the next hour.
func TestScanContinuesAfterTheLastSpanOfAFullPage(t *testing.T) {
	scope := exampleScope()
	var rows []map[string]any
	for _, id := range []string{"a", "b", "c", "d", "e"} {
		row := exampleSpan(scope).Row
		row["id"] = id
		rows = append(rows, stored(t, row))
	}
	source := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		left := 2
		for _, row := range rows {
			if left > 0 && row["span_id"].(string) > r.URL.Query().Get("param_span") {
				_ = json.NewEncoder(w).Encode(row)
				left--
			}
		}
	}))
	defer source.Close()
	cfg := options{project: scope.ProjectID, source: testReader(t, source.URL), since: exampleHour, until: exampleHour.Add(time.Hour),
		maxPages: 10, pageSize: 2, limits: observedcatalog.DefaultLimits()}
	var output bytes.Buffer
	if err := runSpans(context.Background(), cfg, &testScopeReader{scope: scope}, nil, &output); err != nil {
		t.Fatal(err)
	}
	read, pages := 0.0, 0
	for decoder := json.NewDecoder(&output); decoder.More(); pages++ {
		var receipt map[string]any
		if err := decoder.Decode(&receipt); err != nil {
			t.Fatal(err)
		}
		read += receipt["source_rows"].(float64)
	}
	if read != 5 || pages != 3 {
		t.Fatalf("read %v spans in %d pages, want 5 in 3", read, pages)
	}
}
