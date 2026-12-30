package tdbwriter

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"sync"
	"sync/atomic"
	"time"
)

const (
	deletedTraceCacheTTL       = 30 * time.Second
	deletedTraceCacheMaxSize   = 4096
	deletedTraceMaxRespBytes   = 1 << 20
	deletedTraceQueryChunkSize = 100
)

// DeletedTracesTable is the append-only table that lists every trace a user
// deleted: one row per deletion, project_id and trace_id in the form the spans
// rows carry them (lowercase dashed UUIDs). The backend writes it, in the same
// step that deletes the trace.
//
// It exists because the spans themselves cannot answer the question: TrajectDB
// hides a deleted row from every SELECT, so `is_deleted = 1` on spans matches
// nothing, while a late span with a newer version brings its trace back. The
// table must stay a plain MergeTree without an is_deleted column, or its rows
// would be hidden the same way.
const DeletedTracesTable = "deleted_traces"

const deletedTracesQuery = "SELECT DISTINCT trace_id FROM " + DeletedTracesTable +
	" WHERE project_id = {project_id:String} AND trace_id IN {trace_ids:Array(String)} FORMAT JSONEachRow"

type deletedTraceKey struct {
	projectID string
	traceID   string
}

// deletedTraceCache caches confirmed deleted (projectID, traceID) pairs for a
// short TTL so repeated retries of an already-deleted trace do not query again.
// Negative results are not cached, so a newly deleted trace is caught on the
// next ingest.
type deletedTraceCache struct {
	mu      sync.Mutex
	entries map[deletedTraceKey]time.Time
}

func (c *deletedTraceCache) get(projectID, traceID string, now time.Time) bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	k := deletedTraceKey{projectID: projectID, traceID: traceID}
	exp, ok := c.entries[k]
	if !ok {
		return false
	}
	if !now.Before(exp) {
		delete(c.entries, k)
		return false
	}
	return true
}

func (c *deletedTraceCache) put(projectID, traceID string, now time.Time) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.entries == nil {
		c.entries = make(map[deletedTraceKey]time.Time)
	}
	if len(c.entries) >= deletedTraceCacheMaxSize {
		for k, exp := range c.entries {
			if !now.Before(exp) {
				delete(c.entries, k)
			}
		}
		if len(c.entries) >= deletedTraceCacheMaxSize {
			clear(c.entries)
		}
	}
	c.entries[deletedTraceKey{projectID: projectID, traceID: traceID}] = now.Add(deletedTraceCacheTTL)
}

func isSafeQueryToken(s string) bool {
	if s == "" || len(s) > 128 {
		return false
	}
	for i := 0; i < len(s); i++ {
		c := s[i]
		if !((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
			(c >= '0' && c <= '9') || c == '-' || c == '_') {
			return false
		}
	}
	return true
}

// DeletedTraces returns the subset of traceIDs a user deleted from projectID
// (DeletedTracesTable). A failed lookup is an error, never an empty answer: the
// caller decides what to do without one. Every failure counts in
// Stats.DeletedTraceLookupFailures.
func (w *Writer) DeletedTraces(ctx context.Context, projectID string, traceIDs []string) (map[string]bool, error) {
	if !isSafeQueryToken(projectID) || len(traceIDs) == 0 {
		return nil, nil
	}
	now := w.clock()
	out := make(map[string]bool)
	missing := make([]string, 0, len(traceIDs))
	seen := make(map[string]struct{}, len(traceIDs))
	for _, tid := range traceIDs {
		if !isSafeQueryToken(tid) {
			continue
		}
		if _, dup := seen[tid]; dup {
			continue
		}
		seen[tid] = struct{}{}
		if w.deletedCache.get(projectID, tid, now) {
			out[tid] = true
			continue
		}
		missing = append(missing, tid)
	}
	for start := 0; start < len(missing); start += deletedTraceQueryChunkSize {
		page := missing[start:min(start+deletedTraceQueryChunkSize, len(missing))]
		if err := w.queryDeletedTraces(ctx, projectID, page, now, out); err != nil {
			atomic.AddUint64(&w.stats.DeletedTraceLookupFailures, 1)
			return nil, fmt.Errorf("tdbwriter: deleted-traces lookup: %w", err)
		}
	}
	return out, nil
}

func (w *Writer) queryDeletedTraces(ctx context.Context, projectID string, page []string, now time.Time, out map[string]bool) error {
	body, err := w.Query(ctx, deletedTracesQuery,
		map[string]string{"project_id": projectID, "trace_ids": StringArray(page)}, deletedTraceMaxRespBytes)
	if err != nil {
		return err
	}
	dec := json.NewDecoder(bytes.NewReader(body))
	for {
		var row struct {
			TraceID string `json:"trace_id"`
		}
		if err := dec.Decode(&row); errors.Is(err, io.EOF) {
			return nil
		} else if err != nil {
			return errors.New("answer is not JSON rows")
		}
		if row.TraceID == "" {
			// A column the table does not have reads as null.
			return errors.New("answer has a row without a trace_id")
		}
		out[row.TraceID] = true
		w.deletedCache.put(projectID, row.TraceID, now)
	}
}
