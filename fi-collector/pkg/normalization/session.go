package normalization

import (
	"sync/atomic"

	"go.opentelemetry.io/collector/pdata/pcommon"
)

// nonScalarSessionIDs counts session.id values that were a list or a map and
// were therefore read as no session.
var nonScalarSessionIDs atomic.Uint64

// NonScalarSessionIDs is how many list or map session.id values were read as
// no session since the process started.
func NonScalarSessionIDs() uint64 { return nonScalarSessionIDs.Load() }

// NoSession reports whether a present session.id value means "no session".
// Every writer that turns session.id into a session (session row, grouping
// key, deterministic session id, trace session column) shares this rule:
//
//   - a valueless (Empty) attribute;
//   - the empty string "";
//   - the number 0, stored as an int or a double (including -0);
//   - the boolean false;
//   - empty bytes;
//   - a list or a map, which cannot name a session (counted in
//     NonScalarSessionIDs).
//
// Every other value is a session, including the strings "0" and "false" and
// non-empty bytes. An absent attribute is checked by the caller.
// The rule applies to newly ingested spans only; stored rows are not changed.
func NoSession(v pcommon.Value) bool {
	switch v.Type() {
	case pcommon.ValueTypeEmpty:
		return true
	case pcommon.ValueTypeStr:
		return v.Str() == ""
	case pcommon.ValueTypeInt:
		return v.Int() == 0
	case pcommon.ValueTypeDouble:
		return v.Double() == 0
	case pcommon.ValueTypeBool:
		return !v.Bool()
	case pcommon.ValueTypeBytes:
		return v.Bytes().Len() == 0
	case pcommon.ValueTypeSlice, pcommon.ValueTypeMap:
		nonScalarSessionIDs.Add(1)
		return true
	default:
		return false
	}
}
