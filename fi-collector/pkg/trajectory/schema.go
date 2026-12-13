package trajectory

import (
	"sort"
	"strconv"
	"strings"
)

// ItemsTable is the ClickHouse table holding deduplicated items.
const ItemsTable = "trajectory_items"

// ColumnContract is one column the collector writes, with the exact type
// ClickHouse reports for it in system.columns.
type ColumnContract struct {
	Name string
	Type string
	// CheckDefault makes DefinitionProblems also compare system.columns
	// default_kind and default_expression with DefaultKind and
	// DefaultExpression. It is set for the spans columns the gate requires:
	// the pointer columns are the ones the backend's read-state probe compares
	// the same way (trajectory_hydration._exact_040_columns), so the gate and
	// the readers agree on what an exact 040 schema is; the base columns
	// (SpansBaseColumns) are pinned to 028 the same way.
	CheckDefault      bool
	DefaultKind       string
	DefaultExpression string
}

// ColumnDefinition is one column as system.columns reports it.
type ColumnDefinition struct {
	Type              string
	DefaultKind       string
	DefaultExpression string
}

// SpansPointerColumns are the six pointer columns 040_trajectory_items.sql
// adds to spans. A span row carrying pointers is only written while every one
// of them exists with exactly this type (and, where the prober reports it,
// exactly this default).
var SpansPointerColumns = []ColumnContract{
	{Name: "input_item_hashes", Type: "Array(String)", CheckDefault: true, DefaultKind: "DEFAULT", DefaultExpression: "[]"},
	{Name: "output_item_hashes", Type: "Array(String)", CheckDefault: true, DefaultKind: "DEFAULT", DefaultExpression: "[]"},
	{Name: "tool_def_hashes", Type: "Array(String)", CheckDefault: true, DefaultKind: "DEFAULT", DefaultExpression: "[]"},
	{Name: "item_scope_id", Type: "String", CheckDefault: true, DefaultKind: "DEFAULT", DefaultExpression: "''"},
	{Name: "payload_encoding", Type: "LowCardinality(String)", CheckDefault: true, DefaultKind: "DEFAULT", DefaultExpression: "'inline'"},
	{Name: "payload_envelope", Type: "String", CheckDefault: true, DefaultKind: "DEFAULT", DefaultExpression: "''"},
}

// SpansBaseColumns are the spans columns newer than 002_spans_v2.sql that the
// converter writes on every span row, as 028_environment_release.sql adds
// them. A pointer row is inserted with input_format_skip_unknown_fields=0, so
// ClickHouse refuses the whole batch when any of them is missing: the gate
// requires them next to SpansPointerColumns.
var SpansBaseColumns = []ColumnContract{
	{Name: "environment", Type: "LowCardinality(String)", CheckDefault: true, DefaultKind: "DEFAULT", DefaultExpression: "'default'"},
	{Name: "release", Type: "LowCardinality(String)", CheckDefault: true, DefaultKind: "DEFAULT", DefaultExpression: "''"},
}

// SpansGateColumns is the spans contract the gate checks, locally and on
// every replica: SpansBaseColumns then SpansPointerColumns.
func SpansGateColumns() []ColumnContract {
	out := make([]ColumnContract, 0, len(SpansBaseColumns)+len(SpansPointerColumns))
	out = append(out, SpansBaseColumns...)
	return append(out, SpansPointerColumns...)
}

// ItemsColumns are the columns of trajectory_items, as 040 defines them.
// Their defaults are not compared (the backend does not compare them either).
var ItemsColumns = []ColumnContract{
	{Name: "project_id", Type: "UUID"},
	{Name: "scope_id", Type: "String"},
	{Name: "item_hash", Type: "FixedString(32)"},
	{Name: "item_type", Type: "LowCardinality(String)"},
	{Name: "role", Type: "LowCardinality(String)"},
	{Name: "content", Type: "String"},
	{Name: "persisted_at", Type: "DateTime64(6, 'UTC')"},
}

// SchemaProblems compares the columns ClickHouse reports (name -> type) with
// a contract and returns one entry per missing column ("name") or wrong type
// ("name: got T, want U"), sorted. Empty means the types hold. It is for a
// prober that reports types only; DefinitionProblems also compares the
// defaults.
func SchemaProblems(contract []ColumnContract, actual map[string]string) []string {
	defs := make(map[string]ColumnDefinition, len(actual))
	for name, typ := range actual {
		defs[name] = ColumnDefinition{Type: typ}
	}
	return columnProblems(contract, defs, false)
}

// DefinitionProblems is SchemaProblems over full system.columns definitions:
// for a contract column with CheckDefault it also reports a default_kind or
// default_expression other than the contract's ("name: default got K E, want
// K2 E2"). Empty means the contract holds.
func DefinitionProblems(contract []ColumnContract, actual map[string]ColumnDefinition) []string {
	return columnProblems(contract, actual, true)
}

func columnProblems(contract []ColumnContract, actual map[string]ColumnDefinition, defaults bool) []string {
	var problems []string
	for _, col := range contract {
		got, ok := actual[col.Name]
		switch {
		case !ok:
			problems = append(problems, col.Name)
		case normalizeType(got.Type) != normalizeType(col.Type):
			problems = append(problems, col.Name+": got "+got.Type+", want "+col.Type)
		case defaults && col.CheckDefault && (got.DefaultKind != col.DefaultKind ||
			normalizeExpression(got.DefaultExpression) != normalizeExpression(col.DefaultExpression)):
			problems = append(problems, col.Name+": default got "+strings.TrimSpace(got.DefaultKind+" "+got.DefaultExpression)+
				", want "+col.DefaultKind+" "+col.DefaultExpression)
		}
	}
	sort.Strings(problems)
	return problems
}

// normalizeType ignores whitespace and the quoting style of a time zone, so
// DateTime64(6,'UTC') and DateTime64(6, 'UTC') compare equal.
func normalizeType(t string) string {
	t = strings.ReplaceAll(t, `"`, "'")
	return strings.Join(strings.Fields(t), "")
}

// normalizeExpression drops whitespace outside single-quoted literals and
// keeps every literal byte for byte, so `[ ]` equals `[]` but `' '` does not
// equal `''`. For the 040 defaults ([], '' and 'inline', which have no two
// adjacent word tokens) it agrees with the backend's token comparison
// (oss_cdc_bootstrap._tokens).
func normalizeExpression(e string) string {
	var b strings.Builder
	quoted, escaped := false, false
	for _, r := range e {
		switch {
		case quoted && escaped:
			escaped = false
		case quoted && r == '\\':
			escaped = true
		case r == '\'':
			// A doubled quote inside a literal closes and reopens it, which
			// keeps both quotes in the output.
			quoted = !quoted
		case !quoted && (r == ' ' || r == '\t' || r == '\n' || r == '\r'):
			continue
		}
		b.WriteRune(r)
	}
	return b.String()
}

// TableTopology is what the gate needs to know about one table's engine.
type TableTopology struct {
	// Exists is false when system.tables has no such table.
	Exists bool
	// Engine is system.tables.engine, e.g. ReplacingMergeTree,
	// ReplicatedReplacingMergeTree or Distributed.
	Engine string
	// TotalReplicas and ActiveReplicas come from system.replicas; they are
	// only read for Replicated* engines.
	TotalReplicas  int
	ActiveReplicas int
}

// Replicated reports whether the engine is Keeper-replicated.
func (t TableTopology) Replicated() bool { return strings.HasPrefix(t.Engine, "Replicated") }

// Distributed reports whether the engine is a Distributed facade.
func (t TableTopology) Distributed() bool { return t.Engine == "Distributed" }

// MergeTreeFamily reports whether the engine stores rows locally.
func (t TableTopology) MergeTreeFamily() bool { return strings.HasSuffix(t.Engine, "MergeTree") }

// InsertQuorum is the insert_quorum for the trajectory_items insert:
//   - plain MergeTree family: "auto" (ClickHouse ignores it on a
//     non-replicated table);
//   - Replicated with one replica: "1" (25.3's automatic quorum can time out
//     on a one-replica table);
//   - Replicated with more replicas: every replica (TotalReplicas). An item
//     is acknowledged only once each replica has it, so a reader on any
//     replica never sees a span before the items it points at. The gate
//     stays closed while any replica is inactive (such an insert would only
//     fail), so a single copy is never acknowledged.
//
// ok is false for a topology the gate does not support.
func (t TableTopology) InsertQuorum() (quorum string, ok bool) {
	switch {
	case !t.Exists || t.Distributed() || !t.MergeTreeFamily():
		return "", false
	case !t.Replicated():
		return "auto", true
	case t.TotalReplicas <= 0:
		return "", false
	default:
		return strconv.Itoa(t.TotalReplicas), true
	}
}
