package normalization

import "go.opentelemetry.io/collector/pdata/pcommon"

// NoSession reports whether a present session.id value means "no session".
// Every writer that turns session.id into a session (session row, grouping
// key, deterministic session id, trace session column) shares this rule:
//
//   - a valueless (Empty) attribute;
//   - the empty string "";
//   - the number 0, stored as an int or a double (including -0);
//   - the boolean false;
//   - empty bytes.
//
// Every other value is a session, including the strings "0" and "false",
// non-empty bytes and slice and map values. An absent attribute is checked by
// the caller.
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
	default:
		return false
	}
}
