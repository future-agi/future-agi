package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"strings"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/chwriter"
)

const maxSelectBytes = 16 << 20

// clickHouse inserts with the collector's writer (its retries and backoff;
// InsertTableWith never dead-letters) and runs the existence SELECT.
type clickHouse struct {
	w        *chwriter.Writer
	base     *url.URL
	database string
	username string
	password string
	client   *http.Client
}

func newClickHouse(o options, remainderPath string, log *slog.Logger) (*clickHouse, error) {
	base, err := url.Parse(o.chURL)
	if err != nil || (base.Scheme != "http" && base.Scheme != "https") || base.Host == "" || base.RawQuery != "" {
		// Never echo the URL: it may hold a password.
		return nil, errors.New("FI_CH_URL must be an http(s) URL without a query")
	}
	// The writer needs a dead-letter path; it is never written, because the
	// tool inserts only with InsertTableWith. Point it at the remainder, never
	// at the collector's file.
	w, err := chwriter.New(chwriter.Config{
		URL: o.chURL, Username: o.username, Password: o.pass, Database: o.database,
		Table: "spans", DeadLetterFile: remainderPath, AsyncInsert: false, Logger: log,
	})
	if err != nil {
		return nil, err
	}
	return &clickHouse{w: w, base: base, database: o.database, username: o.username, password: o.pass,
		client: &http.Client{
			Timeout:       35 * time.Second,
			CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
		}}, nil
}

// insertSettings are the README's replay settings. A path repeated in a JSON
// column keeps its first value, as in the collector's inserts, instead of
// failing the batch.
func insertSettings() url.Values {
	return url.Values{"input_format_skip_unknown_fields": {"1"}, "input_format_null_as_default": {"1"},
		"type_json_skip_duplicated_paths": {"1"}}
}

func (c *clickHouse) insert(ctx context.Context, table string, rows []map[string]any) error {
	opts := chwriter.TableInsertOptions{Settings: insertSettings()}
	if table == "spans" {
		// One attempt: a retry after a stored but unconfirmed insert would
		// double-count the rollups. A failed batch goes to the remainder,
		// whose replay checks existence again.
		opts.MaxAttempts = 1
	}
	return c.w.InsertTableWith(ctx, table, rows, opts)
}

// spanKey is a span's identity within a project.
type spanKey struct{ trace, id string }

// existing returns the spans of project with one of ids and a start_time in
// [lo, hi] that ClickHouse has, in any version: no FINAL and no is_deleted
// filter, so a tombstoned span counts as present. ids and the times were
// validated by the caller (safe characters, the collector's time layout).
func (c *clickHouse) existing(ctx context.Context, project, lo, hi string, ids []string) (map[spanKey]bool, error) {
	const sql = "SELECT DISTINCT trace_id, id FROM spans WHERE project_id = {project:UUID}" +
		" AND start_time >= {lo:DateTime64(6, 'UTC')} AND start_time <= {hi:DateTime64(6, 'UTC')}" +
		" AND has({ids:Array(String)}, id) FORMAT JSONEachRow"
	return c.selectKeys(ctx, sql, url.Values{"param_project": {project}, "param_lo": {lo}, "param_hi": {hi}, "param_ids": {arrayParam(ids)}})
}

// deletedTraces returns the traces of project, among traces, that ClickHouse
// knows only as tombstoned spans (no live span identity remains): the user
// deleted them, and their spans that ClickHouse never stored have no tombstone
// of their own. A moved span leaves a tombstone at its old identity while the
// trace lives on, and a deleted trace sent again has a live span, so the newest
// version of every span identity decides (matching chwriter's goneTracesSQL,
// without its ten-minute in-flight window). Keys carry the trace only.
func (c *clickHouse) deletedTraces(ctx context.Context, project string, traces []string) (map[spanKey]bool, error) {
	const sql = "SELECT trace_id FROM (" +
		"SELECT trace_id, argMax(is_deleted, _version) AS gone FROM spans" +
		" WHERE project_id = {project:UUID} AND trace_id IN {traces:Array(String)}" +
		" GROUP BY project_id, observation_type, service_name, start_time, trace_id, id" +
		") GROUP BY trace_id HAVING min(gone) = 1 FORMAT JSONEachRow"
	return c.selectKeys(ctx, sql, url.Values{"param_project": {project}, "param_traces": {arrayParam(traces)}})
}

// arrayParam renders ids (validated by the caller: safe characters only) as
// an Array(String) query parameter.
func arrayParam(ids []string) string { return "['" + strings.Join(ids, "','") + "']" }

// selectKeys runs a read-only SELECT of trace_id (and id) rows.
func (c *clickHouse) selectKeys(ctx context.Context, sql string, params url.Values) (map[spanKey]bool, error) {
	q := url.Values{
		"database": {c.database}, "readonly": {"1"}, "max_execution_time": {"30"},
		"max_result_bytes": {fmt.Sprint(maxSelectBytes)}, "result_overflow_mode": {"throw"},
		"wait_end_of_query": {"1"},
	}
	for k, v := range params {
		q[k] = v
	}
	u := *c.base
	u.RawQuery = q.Encode()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, u.String(), strings.NewReader(sql))
	if err != nil {
		return nil, err
	}
	if c.username != "" {
		req.SetBasicAuth(c.username, c.password)
	}
	resp, err := c.client.Do(req)
	if err != nil {
		return nil, errors.New("existence SELECT transport failed")
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, maxSelectBytes+1))
	if err != nil || len(body) > maxSelectBytes {
		return nil, errors.New("existence SELECT response is incomplete or too large")
	}
	if resp.StatusCode != http.StatusOK || resp.Header.Get("X-ClickHouse-Exception-Code") != "" {
		// The body can hold row values: report the status only.
		return nil, fmt.Errorf("existence SELECT failed (HTTP %d, code %q)", resp.StatusCode, resp.Header.Get("X-ClickHouse-Exception-Code"))
	}
	found := make(map[spanKey]bool)
	dec := json.NewDecoder(bytes.NewReader(body))
	for {
		var row struct {
			Trace string `json:"trace_id"`
			ID    string `json:"id"`
		}
		if err := dec.Decode(&row); errors.Is(err, io.EOF) {
			return found, nil
		} else if err != nil {
			return nil, errors.New("existence SELECT returned malformed JSON")
		}
		found[spanKey{row.Trace, row.ID}] = true
	}
}

// describeInsertError names a failed insert without ClickHouse's message,
// which can quote row values.
func describeInsertError(err error) string {
	var se *chwriter.StatusError
	if errors.As(err, &se) {
		status, code := se.ClickHouseStatus()
		return fmt.Sprintf("HTTP %d, ClickHouse code %d", status, code)
	}
	if errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) {
		return "cancelled or timed out"
	}
	return "transport error or unconfirmed response"
}
