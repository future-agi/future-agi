package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/internal/tdbtest"
	"github.com/future-agi/future-agi/fi-collector/pkg/tdbwriter"
)

// drainWriteRows are two span rows whose values must never reach a log line.
func drainWriteRows() []map[string]any {
	return []map[string]any{
		{"id": "secret-span-1", "trace_id": "secret-trace", "name": "secret-payload"},
		{"id": "secret-span-2", "trace_id": "secret-trace", "name": "secret-payload"},
	}
}

// logEvents returns the JSON log lines whose event is event.
func logEvents(t *testing.T, logs, event string) []map[string]any {
	t.Helper()
	var out []map[string]any
	for _, line := range strings.Split(strings.TrimSpace(logs), "\n") {
		var m map[string]any
		if err := json.Unmarshal([]byte(line), &m); err != nil {
			t.Fatalf("log line %q: %v", line, err)
		}
		if m["event"] == event {
			out = append(out, m)
		}
	}
	return out
}

// A writer error in a drain is logged at WARN once a minute per table and
// reason, with the table, the rows not stored and the reason, and never a row
// value, on each loss path: rows refused and dead-lettered, and rows whose
// dead-letter write failed.
func TestDrainWriteErrorLogsOneRateLimitedWarn(t *testing.T) {
	for _, tc := range []struct {
		name       string
		deadLetter func(t *testing.T) string
		reason     string
		lost       uint64
		dlFailures int // writer lines about failed dead-letter writes
	}{
		{"refused and dead-lettered", func(t *testing.T) string { return t.TempDir() + "/dl.jsonl" }, "trajectdb_error", 0, 0},
		// A directory cannot be opened as the dead-letter file: each of the
		// 3 drains' two writes fails (a refused insert is split down to the
		// rows at fault), within the writer's own line budget.
		{"dead-letter write failed", func(t *testing.T) string { return t.TempDir() }, "dead_letter_write_failed", 6, 6},
	} {
		t.Run(tc.name, func(t *testing.T) {
			db := tdbtest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				body, _ := io.ReadAll(r.Body)
				w.Header().Set("X-TrajectDB-Error-Class", "deterministic_client")
				// A refusal can quote the input that cannot be read.
				http.Error(w, "Code: 27. Cannot parse input: "+string(body), http.StatusBadRequest)
			}))
			defer db.Close()
			writer := newSpanTestWriter(t, db.URL, tc.deadLetter(t))
			defer writer.Close()
			var logs bytes.Buffer
			log := slog.New(slog.NewJSONHandler(&logs, nil))
			writer.SetLogger(log)
			s := New(Config{BatchMaxAge: time.Hour}, writer, nil, nil, nil, WithLogger(log))
			for range 3 {
				s.enqueue(drainWriteRows(), nil)
				s.drainNow(context.Background())
			}

			lines := logEvents(t, logs.String(), "drain_write_error")
			if len(lines) != 1 {
				t.Fatalf("%d drain_write_error lines for 3 failed drains, want 1:\n%s", len(lines), logs.String())
			}
			got := lines[0]
			if got["level"] != "WARN" || got["table"] != "spans" || got["rows"] != 2.0 || got["reason"] != tc.reason {
				t.Errorf("line %v, want WARN, table spans, 2 rows, reason %s", got, tc.reason)
			}
			if tc.reason == "trajectdb_error" && (got["status"] != 400.0 || got["class"] != "deterministic_client" || got["code"] != 27.0) {
				t.Errorf("line %v, want status 400, class deterministic_client and code 27", got)
			}
			if strings.Contains(logs.String(), "secret-") {
				t.Fatalf("a row value was logged:\n%s", logs.String())
			}
			if n := len(logEvents(t, logs.String(), "tdbwriter_dead_letter_write_failed")); n != tc.dlFailures {
				t.Errorf("%d dead-letter failure lines, want %d", n, tc.dlFailures)
			}
			if st := writer.Snapshot(); st.RowsAccepted != 6 || st.RowsLost != tc.lost {
				t.Errorf("stats %+v, want 6 rows accepted and %d lost", st, tc.lost)
			}
		})
	}
}

// A writer error's reason: lost rows first, then a TrajectDB response, then
// an ended context.
func TestWriteErrorReason(t *testing.T) {
	refused := &tdbwriter.StatusError{Status: 400, Class: "conflict", Code: 27, Message: "Cannot parse input: secret-payload"}
	lost := fmt.Errorf("dead-letter: %w", tdbwriter.ErrDeadLetterWrite)
	for _, tc := range []struct {
		name   string
		err    error
		reason string
		args   string
	}{
		{"lost rows win over a TrajectDB error", errors.Join(refused, lost), "dead_letter_write_failed", "[]"},
		{"TrajectDB error", fmt.Errorf("insert: %w", refused), "trajectdb_error", "[status 400 class conflict code 27]"},
		// A retry budget that ends during a backoff keeps the last status.
		{"TrajectDB error, then the budget ended", errors.Join(refused, context.DeadlineExceeded), "trajectdb_error", "[status 400 class conflict code 27]"},
		{"context ended", context.DeadlineExceeded, "context_ended", "[]"},
		{"other", errors.New("insert not confirmed"), "not_inserted", "[]"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			reason, args := writeErrorReason(tc.err)
			if reason != tc.reason || fmt.Sprint(args) != tc.args {
				t.Errorf("writeErrorReason = %s %v, want %s %s", reason, args, tc.reason, tc.args)
			}
		})
	}
}

// Every row a request parks counts as accepted once; a request refused at
// shutdown does not.
func TestEnqueueCountsAcceptedRows(t *testing.T) {
	writer := newSpanTestWriter(t, "http://127.0.0.1:1", t.TempDir()+"/dl.jsonl")
	defer writer.Close()
	s := New(Config{BatchMaxAge: time.Hour}, writer, nil, nil, nil, WithLogger(slog.New(slog.NewTextHandler(io.Discard, nil))))
	s.enqueue(drainWriteRows(), nil)
	s.enqueue(append(drainWriteRows(), drainWriteRows()...), nil)
	if got := writer.Snapshot().RowsAccepted; got != 6 {
		t.Fatalf("RowsAccepted = %d, want 6", got)
	}
	s.pendMu.Lock()
	s.admissionClosed = true
	s.pendMu.Unlock()
	if s.enqueue(drainWriteRows(), nil) != enqueueClosed {
		t.Fatal("a request was parked after admission closed")
	}
	if got := writer.Snapshot().RowsAccepted; got != 6 {
		t.Fatalf("RowsAccepted = %d after a refused request, want 6", got)
	}
}
