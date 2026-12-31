package trajectdbexporter

import (
	"encoding/json"
	"maps"
	"slices"
	"strings"
)

// TrajectDB keeps a span's attributes, its overflow attributes and its resource
// attributes in one map, `attributes`, and reads several columns from that map
// before the row's own field. TrajectDB kept them apart. So an attribute a
// sender names `project_id` would move the span into another project, and could
// replace a span there with the same ids; one named `id` would hide the span
// from every read by id.
//
// An attribute with such a name is therefore stored as `attr.<name>`: its value
// is kept and can be filtered on, and it is never read as a column. Every other
// writer of the spans table needs the same rule.
const ReservedPrefix = "attr."

// reservedNames are the columns no sender may fill: those of the tenant, the
// row's identity and version, and the ones the collector or the backend writes.
var reservedNames = map[string]struct{}{
	// Tenant, with TrajectDB's other names for it.
	"project_id": {}, "tracer_project_id": {}, "tenant_id": {}, "org_id": {}, "organization_id": {},
	"workspace_id": {}, "customer_id": {},
	// Identity, version and deletion.
	"id": {}, "_version": {}, "_peerdb_version": {}, "is_deleted": {}, "_peerdb_is_deleted": {}, "ingested_at_ns": {},
	// Written by the collector.
	"trace_session_id": {}, "trace_name": {}, "prompt_version": {}, "end_user_id": {}, "project_version_id": {}, "observation_type": {}, "semconv_source": {},
	"input": {}, "output": {}, "attributes_extra": {}, "resource_attrs": {},
	// Written by the backend.
	"custom_eval_config_id": {}, "eval_status": {}, "cost_unknown": {}, "input_length": {}, "output_length": {},
	"payload_encoding": {}, "payload_envelope": {}, "item_scope_id": {},
	"tool_def_hashes": {}, "input_item_hashes": {}, "output_item_hashes": {},
	// Written by both, for the readers (setMarks).
	RootMark: {}, TagsMark: {},
}

// RootMark and TagsMark are attributes every span carries: "1" for a root and
// "0" for any other span, and the span's tags as JSON. TrajectDB reads a whole
// span to test `parent_span_id` or `tags`, 25 µs each, but only the values of
// an attribute. The names and the values must match ROOT_MARK and TAGS_MARK in
// futureagi/tracer/services/trajectdb/writers/adapter.py.
const (
	RootMark = "fi.is_root"
	TagsMark = "fi.tags"
)

func isMark(name string) bool {
	return strings.EqualFold(name, RootMark) || strings.EqualFold(name, TagsMark)
}

// setMarks adds both marks to the span's text attributes, which TrajectDB
// prefers to the same name anywhere else. Call renameMarks on every map first.
// The server stores a parent id of zeros as none.
func setMarks(attrs map[string]string, parentID string, tags json.RawMessage) {
	attrs[RootMark] = "0"
	if strings.Trim(parentID, "0") == "" {
		attrs[RootMark] = "1"
	}
	attrs[TagsMark] = string(tags)
}

// ReservedName reports whether name is a column that a span or resource
// attribute may not fill. TrajectDB compares some of them without case.
func ReservedName(name string) bool {
	if _, ok := reservedNames[name]; ok {
		return true
	}
	_, ok := reservedNames[strings.ToLower(name)]
	return ok
}

// ReservedNames returns the names ReservedName matches, so the request size
// scan can price the longer name.
func ReservedNames() []string { return slices.Collect(maps.Keys(reservedNames)) }

// RenameReserved stores attrs' values with a reserved name under `attr.<name>`.
// An attribute the sender already named that way keeps its value. The marks
// stay: a row that is sent again from the dead-letter file has them.
func RenameReserved[V any](attrs map[string]V) {
	rename(attrs, func(name string) bool { return ReservedName(name) && !isMark(name) })
}

// renameMarks does it with a sender's attributes named like the marks.
func renameMarks[V any](attrs map[string]V) { rename(attrs, isMark) }

func rename[V any](attrs map[string]V, reserved func(string) bool) {
	var clash []string
	for name := range attrs {
		if reserved(name) {
			clash = append(clash, name)
		}
	}
	for _, name := range clash {
		if _, taken := attrs[ReservedPrefix+name]; !taken {
			attrs[ReservedPrefix+name] = attrs[name]
		}
		delete(attrs, name)
	}
}
