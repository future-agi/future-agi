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
	"regexp"
	"strconv"
	"strings"

	"github.com/future-agi/future-agi/fi-collector/pkg/trajectory"
)

// StatusError is a non-200 ClickHouse response. Error() keeps the historical
// "CH HTTP <status>: <exception>" text.
type StatusError struct {
	Status int
	// Code is the ClickHouse exception code (0 when the response named none).
	Code int
	// Message is the start of the response body (the DB::Exception line).
	Message string
}

func (e *StatusError) Error() string {
	return fmt.Sprintf("CH HTTP %d: %s", e.Status, e.Message)
}

// ClickHouseStatus returns numeric diagnostics without the response text.
func (e *StatusError) ClickHouseStatus() (status, code int) { return e.Status, e.Code }

var exceptionCode = regexp.MustCompile(`Code: (\d+)\.`)

func newStatusError(resp *http.Response, body []byte) *StatusError {
	e := &StatusError{Status: resp.StatusCode, Message: truncate(string(body), 800)}
	if v := resp.Header.Get("X-ClickHouse-Exception-Code"); v != "" {
		e.Code, _ = strconv.Atoi(strings.TrimSpace(v))
	}
	if e.Code == 0 {
		if m := exceptionCode.FindSubmatch(body); m != nil {
			e.Code, _ = strconv.Atoi(string(m[1]))
		}
	}
	return e
}

// ClickHouse exception codes that mean a row named a column the table does
// not have, or a column of another type.
const (
	codeNoSuchColumnInTable = 16
	codeUnknownIdentifier   = 47
	codeTypeMismatch        = 53
	codeIncorrectData       = 117
)

// IsSchemaMismatch reports whether err carries a ClickHouse response that
// refused an insert because of the table's columns: an unknown column or
// identifier, a type mismatch, or (with input_format_skip_unknown_fields=0)
// an unknown JSONEachRow field.
func IsSchemaMismatch(err error) bool {
	var se *StatusError
	if !errors.As(err, &se) {
		return false
	}
	switch se.Code {
	case codeNoSuchColumnInTable, codeUnknownIdentifier, codeTypeMismatch:
		return true
	case codeIncorrectData:
		return strings.Contains(se.Message, "Unknown field")
	}
	return strings.Contains(se.Message, "Unknown field found") || strings.Contains(se.Message, "NO_SUCH_COLUMN_IN_TABLE")
}

// metadataResponseLimit bounds a metadata response (spans has ~100 columns).
const metadataResponseLimit = 1 << 20

// TableColumns returns name -> type for every column of table in the writer's
// database, read from system.columns with readonly=1. A table that does not
// exist, or that the writer's user cannot see, returns an empty map.
func (w *Writer) TableColumns(ctx context.Context, table string) (map[string]string, error) {
	rows, err := w.metadata(ctx, table,
		`SELECT name, type FROM system.columns WHERE database = {db:String} AND table = {table:String} ORDER BY position FORMAT JSONEachRow`)
	if err != nil {
		return nil, err
	}
	out := make(map[string]string, len(rows))
	for _, row := range rows {
		name, _ := row["name"].(string)
		typ, _ := row["type"].(string)
		if name != "" {
			out[name] = typ
		}
	}
	return out, nil
}

// The gate reads column definitions through the Writer, which therefore never
// leaves it with the weaker types-only comparison.
var (
	_ trajectory.DefinitionProber = (*Writer)(nil)
	_ trajectory.ClusterProber    = (*Writer)(nil)
)

// TableColumnDefinitions returns name -> (type, default_kind,
// default_expression) for every column of table in the writer's database,
// read from system.columns with readonly=1, as the backend's read-state probe
// reads them. A table that does not exist, or that the writer's user cannot
// see, returns an empty map.
func (w *Writer) TableColumnDefinitions(ctx context.Context, table string) (map[string]trajectory.ColumnDefinition, error) {
	rows, err := w.metadata(ctx, table,
		`SELECT name, type, default_kind, default_expression FROM system.columns WHERE database = {db:String} AND table = {table:String} ORDER BY position FORMAT JSONEachRow`)
	if err != nil {
		return nil, err
	}
	out := make(map[string]trajectory.ColumnDefinition, len(rows))
	for _, row := range rows {
		if name, def := columnDefinition(row); name != "" {
			out[name] = def
		}
	}
	return out, nil
}

// ClusterTableColumnDefinitions returns, keyed by each replica's hostName(),
// name -> definition for the columns of table in the writer's database on
// every replica of cluster, as the backend's read-state probe reads them with
// FI_TRAJECTORY_READ_PROBE_CLUSTER. The replicas are the union of the hosts
// clusterAllReplicas(cluster, system.one) reports and the hosts that report
// columns; a replica with no column of table (the table is missing there)
// has an empty map. A cluster that reports no host is an error, even when
// column rows came back.
//
// clusterAllReplicas is a table function, which ClickHouse refuses under
// readonly=1, so these two queries run with readonly=2 (still no writes and
// no DDL). The writer's user needs the REMOTE and CREATE TEMPORARY TABLE
// grants. An unreachable replica fails the query (skip_unavailable_shards is
// left off), which the gate treats as a failed check.
func (w *Writer) ClusterTableColumnDefinitions(ctx context.Context, cluster, table string) (map[string]map[string]trajectory.ColumnDefinition, error) {
	params := url.Values{"param_cluster": {cluster}, "readonly": {"2"}}
	hostRows, err := w.metadataWith(ctx, table, params,
		`SELECT DISTINCT hostName() AS host FROM clusterAllReplicas({cluster:String}, system.one) FORMAT JSONEachRow`)
	if err != nil {
		return nil, err
	}
	out := make(map[string]map[string]trajectory.ColumnDefinition, len(hostRows))
	for _, row := range hostRows {
		host, ok := row["host"].(string)
		if !ok {
			return nil, fmt.Errorf("chwriter: cluster host list for %s has a row without a host", table)
		}
		out[host] = map[string]trajectory.ColumnDefinition{}
	}
	hosts := len(out)
	colRows, err := w.metadataWith(ctx, table, params,
		`SELECT hostName() AS host, name, type, default_kind, default_expression FROM clusterAllReplicas({cluster:String}, system.columns) WHERE database = {db:String} AND table = {table:String} ORDER BY host, position FORMAT JSONEachRow`)
	if err != nil {
		return nil, err
	}
	for _, row := range colRows {
		host, ok := row["host"].(string)
		if !ok {
			return nil, fmt.Errorf("chwriter: cluster columns of %s have a row without a host", table)
		}
		defs := out[host]
		if defs == nil {
			defs = map[string]trajectory.ColumnDefinition{}
			out[host] = defs
		}
		if name, def := columnDefinition(row); name != "" {
			defs[name] = def
		}
	}
	if hosts == 0 {
		return nil, fmt.Errorf("chwriter: cluster %s reported no replicas", strconv.Quote(cluster))
	}
	return out, nil
}

// columnDefinition reads one system.columns row (name, type, default_kind,
// default_expression); a missing or null field reads as "".
func columnDefinition(row map[string]any) (string, trajectory.ColumnDefinition) {
	name, _ := row["name"].(string)
	var def trajectory.ColumnDefinition
	def.Type, _ = row["type"].(string)
	def.DefaultKind, _ = row["default_kind"].(string)
	def.DefaultExpression, _ = row["default_expression"].(string)
	return name, def
}

// TableTopology returns table's engine from system.tables and, for a
// Replicated engine, its replica counts from system.replicas. Plain tables
// never read replication metadata.
func (w *Writer) TableTopology(ctx context.Context, table string) (trajectory.TableTopology, error) {
	var topo trajectory.TableTopology
	rows, err := w.metadata(ctx, table,
		`SELECT engine FROM system.tables WHERE database = {db:String} AND name = {table:String} LIMIT 2 FORMAT JSONEachRow`)
	if err != nil {
		return topo, err
	}
	if len(rows) != 1 {
		return topo, nil
	}
	topo.Exists = true
	topo.Engine, _ = rows[0]["engine"].(string)
	if !topo.Replicated() {
		return topo, nil
	}
	rows, err = w.metadata(ctx, table,
		`SELECT total_replicas, active_replicas FROM system.replicas WHERE database = {db:String} AND table = {table:String} LIMIT 2 FORMAT JSONEachRow`)
	if err != nil {
		return topo, err
	}
	if len(rows) == 1 {
		topo.TotalReplicas = jsonInt(rows[0]["total_replicas"])
		topo.ActiveReplicas = jsonInt(rows[0]["active_replicas"])
	}
	return topo, nil
}

func jsonInt(v any) int {
	switch n := v.(type) {
	case float64:
		return int(n)
	case string:
		i, _ := strconv.Atoi(n)
		return i
	}
	return 0
}

// metadata runs one read-only metadata query with the database and table
// bound as parameters, on the writer's endpoint and credentials. Errors never
// include the URL or credentials.
func (w *Writer) metadata(ctx context.Context, table, query string) ([]map[string]any, error) {
	return w.metadataWith(ctx, table, nil, query)
}

// metadataWith is metadata with extra URL parameters (bound query parameters
// or settings), which replace the defaults of the same name.
func (w *Writer) metadataWith(ctx context.Context, table string, extra url.Values, query string) ([]map[string]any, error) {
	u, err := url.Parse(w.cfg.URL)
	if err != nil {
		return nil, errors.New("chwriter: URL cannot be parsed")
	}
	q := u.Query()
	q.Set("database", w.cfg.Database)
	q.Set("param_db", w.cfg.Database)
	q.Set("param_table", table)
	q.Set("readonly", "1")
	q.Set("wait_end_of_query", "1")
	q.Set("max_threads", "1")
	q.Set("max_execution_time", "5")
	q.Set("max_memory_usage", "67108864")
	q.Set("max_result_rows", "4096")
	q.Set("max_result_bytes", strconv.Itoa(metadataResponseLimit))
	q.Set("result_overflow_mode", "throw")
	q.Set("output_format_json_quote_64bit_integers", "0")
	for k, vs := range extra {
		q[k] = append([]string(nil), vs...)
	}
	u.RawQuery = q.Encode()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, u.String(), strings.NewReader(query))
	if err != nil {
		return nil, errors.New("chwriter: build metadata request")
	}
	if w.cfg.Username != "" {
		req.SetBasicAuth(w.cfg.Username, w.cfg.Password)
	}
	resp, err := w.client.Do(req)
	if err != nil {
		var ue *url.Error
		if errors.As(err, &ue) {
			err = ue.Err
		}
		return nil, fmt.Errorf("chwriter: metadata request for %s failed: %w", table, err)
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, metadataResponseLimit+1))
	if err != nil || len(body) > metadataResponseLimit {
		return nil, fmt.Errorf("chwriter: metadata response for %s incomplete or oversized", table)
	}
	if resp.StatusCode != http.StatusOK || resp.Header.Get("X-ClickHouse-Exception-Code") != "" {
		return nil, fmt.Errorf("chwriter: metadata query for %s not confirmed (check SELECT on system.columns, system.tables, system.replicas, and REMOTE with a gate cluster): %w", table, newStatusError(resp, body))
	}
	var rows []map[string]any
	scanner := bufio.NewScanner(bytes.NewReader(body))
	scanner.Buffer(make([]byte, 0, 64<<10), metadataResponseLimit)
	for scanner.Scan() {
		line := bytes.TrimSpace(scanner.Bytes())
		if len(line) == 0 {
			continue
		}
		var row map[string]any
		if err := json.Unmarshal(line, &row); err != nil {
			return nil, fmt.Errorf("chwriter: metadata response for %s is not JSONEachRow", table)
		}
		rows = append(rows, row)
	}
	if err := scanner.Err(); err != nil {
		return nil, fmt.Errorf("chwriter: metadata response for %s unreadable", table)
	}
	return rows, nil
}
