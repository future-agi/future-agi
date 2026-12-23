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
	"strings"
	"sync"
	"time"
)

const (
	deletedTraceCacheTTL       = 30 * time.Second
	deletedTraceCacheMaxSize   = 4096
	deletedTraceMaxRespBytes   = 1 << 20
	deletedTraceQueryChunkSize = 100
)

type deletedTraceKey struct {
	projectID string
	traceID   string
}

// deletedTraceCache caches confirmed deleted (projectID, traceID) pairs for a
// short TTL so repeated retries of an already-deleted trace do not re-query
// ClickHouse. Negative results are not cached so newly deleted traces are
// caught on the next ingest.
type deletedTraceCache struct {
	mu      sync.Mutex
	entries map[deletedTraceKey]time.Time
}

func (c *deletedTraceCache) get(projectID, traceID string, now time.Time) bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.entries == nil {
		return false
	}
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

// DeletedTraces returns the subset of traceIDs in projectID that already have
// at least one tombstoned span (is_deleted = 1) in ClickHouse.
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
	if len(missing) == 0 {
		return out, nil
	}

	table := w.cfg.Table
	if table == "" {
		table = "spans"
	}
	sql := fmt.Sprintf(
		"SELECT DISTINCT trace_id FROM %s WHERE project_id = {project:UUID}"+
			" AND trace_id IN {traces:Array(String)} AND is_deleted = 1 FORMAT JSONEachRow",
		table,
	)
	for start := 0; start < len(missing); start += deletedTraceQueryChunkSize {
		end := min(start+deletedTraceQueryChunkSize, len(missing))
		if err := w.queryDeletedTraceChunk(ctx, sql, projectID, missing[start:end], now, out); err != nil {
			return nil, err
		}
	}
	return out, nil
}

func (w *Writer) queryDeletedTraceChunk(
	ctx context.Context,
	sql string,
	projectID string,
	chunk []string,
	now time.Time,
	out map[string]bool,
) error {
	u, err := url.Parse(w.cfg.URL)
	if err != nil {
		return err
	}
	q := u.Query()
	q.Set("database", w.cfg.Database)
	q.Set("readonly", "1")
	q.Set("max_execution_time", "5")
	q.Set("max_result_bytes", fmt.Sprint(deletedTraceMaxRespBytes))
	q.Set("result_overflow_mode", "throw")
	q.Set("wait_end_of_query", "1")
	q.Set("param_project", projectID)
	q.Set("param_traces", "['"+strings.Join(chunk, "','")+"']")
	u.RawQuery = q.Encode()

	req, err := http.NewRequestWithContext(ctx, http.MethodPost, u.String(), strings.NewReader(sql))
	if err != nil {
		return err
	}
	if err := w.applyAuth(req); err != nil {
		return err
	}
	resp, err := w.client.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, deletedTraceMaxRespBytes+1))
	if err != nil {
		return err
	}
	if len(body) > deletedTraceMaxRespBytes {
		return errors.New("chwriter: deleted-traces response exceeded limit")
	}
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("chwriter: deleted-traces query status %d", resp.StatusCode)
	}

	sc := bufio.NewScanner(bytes.NewReader(body))
	for sc.Scan() {
		line := bytes.TrimSpace(sc.Bytes())
		if len(line) == 0 {
			continue
		}
		var row struct {
			TraceID string `json:"trace_id"`
		}
		if err := json.Unmarshal(line, &row); err != nil {
			return err
		}
		if row.TraceID != "" {
			out[row.TraceID] = true
			w.deletedCache.put(projectID, row.TraceID, now)
		}
	}
	return sc.Err()
}
