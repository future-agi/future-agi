package chwriter

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"
)

// DeletedTraceWindow is how long a span can be on its way. OTLP exporters give
// a batch up within minutes, so a span of a deleted trace that arrives later
// than this after the deletion, or that ended earlier than this before it, was
// sent on purpose and is stored.
const DeletedTraceWindow = 10 * time.Minute

const (
	deletedTraceMaxRespBytes   = 1 << 20
	deletedTraceQueryChunkSize = 100
)

// tombstonedTracesSQL finds the traces with a recent tombstone. It is asked
// for every drain: is_deleted and _version have minmax indexes, so it reads
// only parts that hold recent tombstones.
const tombstonedTracesSQL = "SELECT trace_id, toString(max(_version)) AS version FROM %s" +
	" WHERE project_id = {project:UUID} AND trace_id IN {traces:Array(String)}" +
	" AND is_deleted = 1 AND _version >= {since:UInt64}" +
	" GROUP BY trace_id FORMAT JSONEachRow"

// goneTracesSQL keeps the traces without a live span. A span that moved (its
// type, service or start time changed) leaves a tombstone at its old position
// while the trace lives on, and a deleted trace that was sent again is live,
// so the newest version of every span identity decides, as in
// deleted_trace_ids (tracer/services/clickhouse/v2/collector_tombstones.py).
const goneTracesSQL = "SELECT trace_id, toString(max(newest)) AS version FROM (" +
	"SELECT trace_id, max(_version) AS newest, argMax(is_deleted, _version) AS gone FROM %s" +
	" WHERE project_id = {project:UUID} AND trace_id IN {traces:Array(String)}" +
	" GROUP BY project_id, observation_type, service_name, start_time, trace_id, id" +
	") GROUP BY trace_id HAVING min(gone) = 1 FORMAT JSONEachRow"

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

// DeletedTraces returns, for each of traceIDs that was deleted in projectID
// within DeletedTraceWindow and has no live span, the time of the deletion.
// The answer is not cached: a deleted trace that is sent again is live as
// soon as its first new span is stored, by this collector or another.
func (w *Writer) DeletedTraces(ctx context.Context, projectID string, traceIDs []string) (map[string]time.Time, error) {
	if !isSafeQueryToken(projectID) || len(traceIDs) == 0 {
		return nil, nil
	}
	ids := make([]string, 0, len(traceIDs))
	seen := make(map[string]struct{}, len(traceIDs))
	for _, tid := range traceIDs {
		if !isSafeQueryToken(tid) {
			continue
		}
		if _, dup := seen[tid]; dup {
			continue
		}
		seen[tid] = struct{}{}
		ids = append(ids, tid)
	}

	table := w.cfg.Table
	if table == "" {
		table = "spans"
	}
	since := w.clock().Add(-DeletedTraceWindow).UnixNano()
	out := make(map[string]time.Time)
	for start := 0; start < len(ids); start += deletedTraceQueryChunkSize {
		end := min(start+deletedTraceQueryChunkSize, len(ids))
		tombstoned, err := w.queryTraceVersions(ctx, fmt.Sprintf(tombstonedTracesSQL, table), projectID, ids[start:end], since)
		if err != nil {
			return nil, err
		}
		if len(tombstoned) == 0 {
			continue
		}
		candidates := make([]string, 0, len(tombstoned))
		for tid := range tombstoned {
			if isSafeQueryToken(tid) {
				candidates = append(candidates, tid)
			}
		}
		gone, err := w.queryTraceVersions(ctx, fmt.Sprintf(goneTracesSQL, table), projectID, candidates, 0)
		if err != nil {
			return nil, err
		}
		for tid, version := range gone {
			out[tid] = time.Unix(0, version).UTC()
		}
	}
	return out, nil
}

// queryTraceVersions runs a read-only query of (trace_id, version) rows. A
// tombstone's version is the time it was written, in Unix nanoseconds.
func (w *Writer) queryTraceVersions(
	ctx context.Context,
	sql string,
	projectID string,
	traceIDs []string,
	since int64,
) (map[string]int64, error) {
	u, err := url.Parse(w.cfg.URL)
	if err != nil {
		return nil, err
	}
	q := u.Query()
	q.Set("database", w.cfg.Database)
	q.Set("readonly", "1")
	q.Set("max_execution_time", "5")
	q.Set("max_result_bytes", fmt.Sprint(deletedTraceMaxRespBytes))
	q.Set("result_overflow_mode", "throw")
	q.Set("wait_end_of_query", "1")
	q.Set("param_project", projectID)
	q.Set("param_traces", "['"+strings.Join(traceIDs, "','")+"']")
	if since > 0 {
		q.Set("param_since", strconv.FormatInt(since, 10))
	}
	u.RawQuery = q.Encode()

	req, err := http.NewRequestWithContext(ctx, http.MethodPost, u.String(), strings.NewReader(sql))
	if err != nil {
		return nil, err
	}
	if err := w.applyAuth(req); err != nil {
		return nil, err
	}
	resp, err := w.client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, deletedTraceMaxRespBytes+1))
	if err != nil {
		return nil, err
	}
	if len(body) > deletedTraceMaxRespBytes {
		return nil, errors.New("chwriter: deleted-traces response exceeded limit")
	}
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("chwriter: deleted-traces query status %d", resp.StatusCode)
	}

	out := make(map[string]int64)
	sc := bufio.NewScanner(bytes.NewReader(body))
	for sc.Scan() {
		line := bytes.TrimSpace(sc.Bytes())
		if len(line) == 0 {
			continue
		}
		var row struct {
			TraceID string `json:"trace_id"`
			Version string `json:"version"`
		}
		if err := json.Unmarshal(line, &row); err != nil {
			return nil, err
		}
		version, err := strconv.ParseInt(row.Version, 10, 64)
		if err != nil {
			return nil, errors.New("chwriter: deleted-traces version is not a number")
		}
		if row.TraceID != "" {
			out[row.TraceID] = version
		}
	}
	return out, sc.Err()
}
