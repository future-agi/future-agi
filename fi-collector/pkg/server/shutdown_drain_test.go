package server

import (
	"bytes"
	"encoding/json"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/chwriter"
	"github.com/future-agi/future-agi/fi-collector/pkg/curatedwriter"
)

// shutdownCH is a ClickHouse stub that answers every insert at once or, when
// hung, never answers: each insert waits until its client gives up.
// requests counts the inserts it has read.
func shutdownCH(t *testing.T, hang bool, requests *atomic.Int32) string {
	t.Helper()
	release := make(chan struct{})
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.ReadAll(r.Body)
		requests.Add(1)
		if hang {
			select {
			case <-r.Context().Done():
			case <-release:
			}
			return
		}
		w.WriteHeader(http.StatusOK)
	}))
	t.Cleanup(srv.Close)
	t.Cleanup(func() { close(release) }) // runs before srv.Close
	return srv.URL
}

// shutdownCurated is a curated batch of one end user and one session.
func shutdownCurated() *curatedwriter.Batch {
	b := curatedwriter.NewBatch()
	b.AddEndUser(curatedwriter.EndUser{ProjectID: "project", EndUserID: "end-user", OrganizationID: "org", UserID: "user", Metadata: "{}"})
	b.AddSession(curatedwriter.Session{ProjectID: "project", TraceSessionID: "session", ExternalSessionID: "external"})
	return b
}

// deadLetterLines counts the lines of a dead-letter file; 0 when it is absent.
func deadLetterLines(t *testing.T, path string) uint64 {
	t.Helper()
	b, err := os.ReadFile(path)
	if os.IsNotExist(err) {
		return 0
	}
	if err != nil {
		t.Fatal(err)
	}
	return uint64(bytes.Count(b, []byte("\n")))
}

// deadLetterIDs is the sorted ids of the rows in a dead-letter file.
func deadLetterIDs(t *testing.T, path string) []string {
	t.Helper()
	b, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var ids []string
	for _, line := range strings.Split(strings.TrimSpace(string(b)), "\n") {
		var row map[string]any
		if err := json.Unmarshal([]byte(line), &row); err != nil {
			t.Fatalf("dead-letter line %q: %v", line, err)
		}
		id, _ := row["id"].(string)
		ids = append(ids, id)
	}
	slices.Sort(ids)
	return ids
}

// The drains at shutdown stop waiting on a hung ClickHouse at
// ShutdownDrainTimeout: the span rows they hold, pending or in flight, go to
// the span dead-letter file (or count as lost when it cannot be written), the
// curated rows to the curated one, and one WARN gives the counts. Against a
// healthy ClickHouse the final drain inserts as usual.
func TestShutdownDrainDeadline(t *testing.T) {
	for _, tc := range []struct {
		name                 string
		hang, inFlight       bool
		deadLetterDir        bool // the span dead-letter path is a directory: its writes fail
		inserted, dead, lost uint64
		curatedDead          uint64
		deadIDs              []string // sorted ids of the span dead-letter rows
	}{
		{name: "healthy ClickHouse", inserted: 2},
		{name: "hung ClickHouse", hang: true, dead: 2, curatedDead: 2,
			deadIDs: []string{"secret-span-1", "secret-span-2"}},
		{name: "hung ClickHouse, drain in flight", hang: true, inFlight: true, dead: 4, curatedDead: 2,
			deadIDs: []string{"secret-span-1", "secret-span-1", "secret-span-2", "secret-span-2"}},
		{name: "hung ClickHouse, dead-letter write fails", hang: true, deadLetterDir: true, lost: 2, curatedDead: 2},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var requests atomic.Int32
			url := shutdownCH(t, tc.hang, &requests)
			dlPath := filepath.Join(t.TempDir(), "dl.jsonl")
			if tc.deadLetterDir {
				dlPath = t.TempDir()
			}
			curatedPath := filepath.Join(filepath.Dir(dlPath), "curated_"+filepath.Base(dlPath))
			// A request timeout far over the deadline: only the deadline can end
			// a hung insert in time.
			writer, err := chwriter.New(chwriter.Config{URL: url, MaxRetries: 1, InitialBackoff: time.Millisecond,
				MaxBackoff: time.Millisecond, RequestTimeout: 30 * time.Second, DeadLetterFile: dlPath})
			if err != nil {
				t.Fatal(err)
			}
			defer writer.Close()
			timeout := 10 * time.Second
			if tc.hang {
				timeout = 200 * time.Millisecond
			}
			var logs bytes.Buffer
			s := New(Config{BatchMaxAge: time.Hour, ShutdownDrainTimeout: timeout}, writer, nil, nil, nil,
				WithLogger(slog.New(slog.NewJSONHandler(&logs, nil))))
			if tc.inFlight {
				startFlushers(t, s)
				s.enqueue(drainWriteRows(), shutdownCurated())
				s.kickFlush()
				waitFor(t, "an insert in flight", func() bool { return requests.Load() > 0 })
				s.enqueue(drainWriteRows(), nil)
			} else {
				s.enqueue(drainWriteRows(), shutdownCurated())
			}

			start := time.Now()
			s.shutdown()
			if elapsed := time.Since(start); tc.hang && elapsed > timeout+2*time.Second {
				t.Fatalf("shutdown took %v against a hung ClickHouse, deadline %v", elapsed, timeout)
			}

			st := writer.Snapshot()
			if st.RowsInserted != tc.inserted || st.RowsDeadLettered != tc.dead || st.RowsLost != tc.lost || st.CuratedRowsDeadLettered != tc.curatedDead || st.CuratedRowsLost != 0 {
				t.Errorf("stats %+v, want %d inserted, %d dead-lettered, %d lost, %d curated dead-lettered", st, tc.inserted, tc.dead, tc.lost, tc.curatedDead)
			}
			if !tc.deadLetterDir {
				if n := deadLetterLines(t, dlPath); n != tc.dead {
					t.Errorf("%d span dead-letter lines, want %d", n, tc.dead)
				}
				if tc.dead > 0 {
					if ids := deadLetterIDs(t, dlPath); !slices.Equal(ids, tc.deadIDs) {
						t.Errorf("span dead-letter ids %v, want %v", ids, tc.deadIDs)
					}
				}
			}
			if n := deadLetterLines(t, curatedPath); n != tc.curatedDead {
				t.Errorf("%d curated dead-letter lines, want %d", n, tc.curatedDead)
			}
			if s.work.inUse.Load() != 0 || s.draining.Load() != 0 {
				t.Error("shutdown left a lease or drain")
			}

			if !tc.hang {
				if strings.Contains(logs.String(), "shutdown_drain_deadline") {
					t.Errorf("deadline logged against a healthy ClickHouse:\n%s", logs.String())
				}
				return
			}
			lines := logEvents(t, logs.String(), "shutdown_drain_deadline")
			if len(lines) != 1 {
				t.Fatalf("%d shutdown_drain_deadline lines, want 1:\n%s", len(lines), logs.String())
			}
			got := lines[0]
			if got["level"] != "WARN" || got["rows_dead_lettered"] != float64(tc.dead) || got["rows_lost"] != float64(tc.lost) ||
				got["curated_rows_dead_lettered"] != float64(tc.curatedDead) || got["curated_rows_lost"] != 0.0 {
				t.Errorf("line %v, want WARN with %d dead-lettered, %d lost, %d curated dead-lettered", got, tc.dead, tc.lost, tc.curatedDead)
			}
			if strings.Contains(logs.String(), "secret-") {
				t.Fatalf("a row value was logged:\n%s", logs.String())
			}
		})
	}
}

// Without a configured value, the drains at shutdown get 25 seconds.
func TestShutdownDrainTimeoutDefault(t *testing.T) {
	if got := New(Config{}, nil, nil, nil, nil).cfg.ShutdownDrainTimeout; got != 25*time.Second {
		t.Fatalf("ShutdownDrainTimeout = %v, want 25s", got)
	}
}
