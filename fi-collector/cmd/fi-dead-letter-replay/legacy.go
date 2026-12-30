package main

import (
	"encoding/json"
	"strings"
	"time"

	"github.com/future-agi/future-agi/fi-collector/exporter/trajectdbexporter"
)

// Lines dead-lettered before the cutover hold TrajectDB rows. TrajectDB drops
// what it cannot read without an error, so they are rewritten to the rows the
// collector sends today. A row it wrote itself passes through unchanged.

// legacyTables are the curated tables' names in those lines.
var legacyTables = map[string]string{"end_users": "curated_end_users", "trace_sessions": "curated_trace_sessions", "traces": "curated_traces"}

// legacyColumns are the curated tables' columns that have another name today.
var legacyColumns = map[string]string{"organization_id": "org_id", "id": "trace_id", "session_id": "trace_session_id", "_version": "version"}

// pointerRow reports a span whose payload the old collector had moved to
// trajectory_items: the row holds only a preview of it.
func pointerRow(row map[string]any) bool {
	_, envelope := row["payload_envelope"]
	return envelope || row["payload_encoding"] == "pointer"
}

func upgradeSpan(row map[string]any) {
	if tags, ok := row["tags"].(string); ok {
		row["tags"] = jsonArray(tags)
	}
	if text, ok := row["span_events"].(string); ok {
		events := jsonArray(text)
		for _, e := range events {
			event, ok := e.(map[string]any)
			if !ok {
				continue
			}
			at, _ := event["timestamp"].(string)
			if t, err := time.Parse(rowTime, at); err == nil && t.UnixNano() > 0 {
				event["timestamp_ns"] = t.UnixNano()
			}
			delete(event, "timestamp")
			delete(event, "dropped_attributes_count")
		}
		delete(row, "span_events")
		row["events"] = events
	}
	if _, ok := row["environment"]; !ok {
		attrs := map[string]string{}
		if stored, ok := row["attrs_string"].(map[string]any); ok {
			for k, v := range stored {
				attrs[k], _ = v.(string)
			}
		}
		resource, _ := row["resource_attrs"].(map[string]any)
		row["environment"], row["release"] = trajectdbexporter.EnvironmentAndRelease(attrs, resource)
	}
	// An attribute named after a column would be read as that column.
	for _, column := range []string{"attrs_string", "attrs_number", "attrs_bool", "attributes_extra", "resource_attrs"} {
		if attrs, ok := row[column].(map[string]any); ok {
			trajectdbexporter.RenameReserved(attrs)
		}
	}
	if metadata, ok := row["metadata"].(map[string]any); ok && len(metadata) == 0 {
		// It would take the place of the sender's own metadata attribute.
		delete(row, "metadata")
		row["attributes"] = map[string]any{}
	}
}

// upgradeCurated rewrites a curated row. A row's version orders it against the
// stored one, so it keeps its value: epoch nanoseconds for the old timestamp.
func upgradeCurated(row map[string]any) {
	for old, today := range legacyColumns {
		if value, ok := row[old]; ok {
			row[today] = value
			delete(row, old)
		}
	}
	if kind, ok := row["user_id_type"]; ok && kind == nil {
		row["user_id_type"] = ""
	}
	if text, ok := row["version"].(string); ok {
		row["version"] = int64(0)
		if t, err := time.Parse(rowTime, text); err == nil && t.UnixNano() > 0 {
			row["version"] = t.UnixNano()
		}
	}
}

// jsonArray reads text as a JSON array, empty when it is none.
func jsonArray(text string) []any {
	var values []any
	dec := json.NewDecoder(strings.NewReader(text))
	dec.UseNumber()
	if err := dec.Decode(&values); err != nil || values == nil {
		return []any{}
	}
	return values
}
