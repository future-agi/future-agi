package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"maps"
	"strings"
	"testing"
	"time"
)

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
				if n := startDays([]byte(c.rawRow)); n > 100 {
					t.Errorf("an insert covers %d start_time days, want at most 100", n)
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
