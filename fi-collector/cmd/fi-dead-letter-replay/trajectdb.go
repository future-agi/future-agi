package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"

	"github.com/future-agi/future-agi/fi-collector/pkg/tdbwriter"
)

const (
	maxSelectBytes = 16 << 20
	// existingPage is how many spans one existence SELECT names: they travel
	// in the URL.
	existingPage = 100
)

// trajectDB inserts with the collector's client (its retries, backoff and
// Idempotency-Key) and runs the SELECTs that decide what to insert.
type trajectDB struct{ client *tdbwriter.Client }

// spanKey is a span's identity within a project.
type spanKey struct{ trace, id string }

// existing returns which of spans TrajectDB has in project. A span the user
// deleted reads as absent: deletedTraces answers for those.
func (db *trajectDB) existing(ctx context.Context, project string, spans []spanKey) (map[spanKey]bool, error) {
	const sql = "SELECT DISTINCT trace_id, span_id FROM spans WHERE project_id = {project:String}" +
		" AND trace_id IN {traces:Array(String)} AND span_id IN {ids:Array(String)} FORMAT JSONEachRow"
	found := make(map[spanKey]bool)
	for start := 0; start < len(spans); start += existingPage {
		page := spans[start:min(start+existingPage, len(spans))]
		traces, ids := make([]string, len(page)), make([]string, len(page))
		for i, s := range page {
			traces[i], ids[i] = s.trace, s.id
		}
		body, err := db.client.Query(ctx, sql, map[string]string{
			"project": project, "traces": tdbwriter.StringArray(dedupe(traces)), "ids": tdbwriter.StringArray(dedupe(ids)),
		}, maxSelectBytes)
		if err != nil {
			return nil, fmt.Errorf("existence SELECT failed (%s)", describeError(err))
		}
		dec := json.NewDecoder(bytes.NewReader(body))
		for {
			var row struct {
				Trace string `json:"trace_id"`
				ID    string `json:"span_id"`
			}
			if err := dec.Decode(&row); errors.Is(err, io.EOF) {
				break
			} else if err != nil || row.Trace == "" || row.ID == "" {
				return nil, errors.New("existence SELECT returned malformed rows")
			}
			found[spanKey{row.Trace, row.ID}] = true
		}
	}
	return found, nil
}

// deletedTraces returns the traces of project, among traces, that the user
// deleted (tdbwriter.DeletedTracesTable).
func (db *trajectDB) deletedTraces(ctx context.Context, project string, traces []string) (map[string]bool, error) {
	gone, err := db.client.DeletedTraces(ctx, project, traces)
	if tdbwriter.TableMissing(err) {
		return nil, fmt.Errorf("TrajectDB has no %s table, so the traces users deleted are unknown; apply its schema first", tdbwriter.DeletedTracesTable)
	}
	if err != nil {
		return nil, fmt.Errorf("deleted-trace SELECT failed (%s)", describeError(err))
	}
	return gone, nil
}

// describeError names a failed request without TrajectDB's message, which can
// quote row values.
func describeError(err error) string {
	var se *tdbwriter.StatusError
	if errors.As(err, &se) {
		return fmt.Sprintf("HTTP %d, class %q, code %d", se.Status, se.Class, se.Code)
	}
	if errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) {
		return "cancelled or timed out"
	}
	return "transport error or unconfirmed response"
}
