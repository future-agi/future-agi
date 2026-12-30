package tdbwriter

import (
	"encoding/json"
	"strings"
)

// spanReservedNames are authoritative columns that TrajectDB also derives from
// the span's attribute maps. A customer attribute with one of these names must
// never be allowed to become the same key in a map that TrajectDB flattens.
var spanReservedNames = map[string]struct{}{
	"project_id": {}, "tracer_project_id": {}, "tenant_id": {}, "org_id": {},
	"organization_id": {}, "workspace_id": {}, "customer_id": {}, "id": {},
	"_version": {}, "_peerdb_version": {}, "is_deleted": {},
	"_peerdb_is_deleted": {}, "ingested_at_ns": {},
	"trace_session_id": {}, "end_user_id": {}, "project_version_id": {},
	"observation_type": {}, "semconv_source": {}, "input": {}, "output": {},
	"attributes_extra": {}, "resource_attrs": {},
	"custom_eval_config_id": {}, "eval_status": {}, "cost_unknown": {},
	"input_length": {}, "output_length": {}, "payload_encoding": {},
	"payload_envelope": {}, "item_scope_id": {}, "tool_def_hashes": {},
	"input_item_hashes": {}, "output_item_hashes": {},
}

func spanReservedName(name string) bool {
	_, ok := spanReservedNames[strings.ToLower(name)]
	return ok
}

// sanitizeSpanRow is a final defense at the wire boundary. The exporter
// already prefixes these keys, but keeping the invariant in the writer stops a
// future caller from accidentally sending an attribute that TrajectDB promotes
// over an authoritative top-level span column.
func sanitizeSpanRow(row map[string]any) map[string]any {
	if row == nil {
		return nil
	}
	copyRow := make(map[string]any, len(row))
	for key, value := range row {
		copyRow[key] = value
	}
	for _, key := range []string{"attributes", "attrs_string", "attrs_number", "attrs_bool", "resource_attrs"} {
		if value, ok := copyRow[key].(map[string]any); ok {
			copyRow[key] = sanitizeSpanMap(value)
		} else if value, ok := copyRow[key].(map[string]string); ok {
			copyRow[key] = sanitizeStringMap(value)
		} else if value, ok := copyRow[key].(map[string]float64); ok {
			copyRow[key] = sanitizeFloatMap(value)
		} else if value, ok := copyRow[key].(map[string]uint8); ok {
			copyRow[key] = sanitizeUint8Map(value)
		}
	}
	if raw, ok := copyRow["attributes_extra"].(string); ok {
		var object map[string]any
		if json.Unmarshal([]byte(raw), &object) == nil {
			if encoded, err := json.Marshal(sanitizeSpanMap(object)); err == nil {
				copyRow["attributes_extra"] = string(encoded)
			}
		}
	}
	return copyRow
}

func prefixedAttributeKey(key string) string {
	if spanReservedName(key) {
		return "attr." + key
	}
	return key
}

func sanitizeSpanMap(in map[string]any) map[string]any {
	out := make(map[string]any, len(in))
	for key, value := range in {
		out[prefixedAttributeKey(key)] = sanitizeNestedValue(value)
	}
	return out
}

func sanitizeNestedValue(value any) any {
	switch value := value.(type) {
	case map[string]any:
		return sanitizeSpanMap(value)
	case []any:
		out := make([]any, len(value))
		for i, item := range value {
			out[i] = sanitizeNestedValue(item)
		}
		return out
	default:
		return value
	}
}

func sanitizeStringMap(in map[string]string) map[string]string {
	out := make(map[string]string, len(in))
	for key, value := range in {
		out[prefixedAttributeKey(key)] = value
	}
	return out
}

func sanitizeFloatMap(in map[string]float64) map[string]float64 {
	out := make(map[string]float64, len(in))
	for key, value := range in {
		out[prefixedAttributeKey(key)] = value
	}
	return out
}

func sanitizeUint8Map(in map[string]uint8) map[string]uint8 {
	out := make(map[string]uint8, len(in))
	for key, value := range in {
		out[prefixedAttributeKey(key)] = value
	}
	return out
}
