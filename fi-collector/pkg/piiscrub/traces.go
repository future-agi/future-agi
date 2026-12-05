package piiscrub

import (
	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

// ResourceStats is what ScrubResourceSpansWithStats did to one ResourceSpans.
type ResourceStats struct {
	// Spans is the number of spans walked.
	Spans int
	// Unscannable is the number of values (and map keys) that the walk
	// replaced with UnscannableValue. A value that already held that text
	// before the walk is not counted.
	Unscannable int
}

// ScrubResourceSpans scrubs one ResourceSpans in place, for a project whose
// PII redaction is on, and returns the number of spans it walked:
//
//   - resource attributes, under the content-key rule (ScrubContentAttributes);
//   - every span's attributes, under the content-key rule;
//   - every span's status message, as a content attribute string;
//   - every span event's attributes, every value (ScrubAllAttributes).
//
// Span names, event names, links and scope attributes are not changed.
//
// c is the cache of the request's project that rs belongs to; it must not be
// shared with another project. An error means the walk could not finish; the
// caller must not store any part of rs.
func ScrubResourceSpans(rs ptrace.ResourceSpans, c *Cache) (int, error) {
	st, err := ScrubResourceSpansWithStats(rs, c)
	return st.Spans, err
}

// ScrubResourceSpansWithStats is ScrubResourceSpans, also counting the
// values that became UnscannableValue.
func ScrubResourceSpansWithStats(rs ptrace.ResourceSpans, c *Cache) (ResourceStats, error) {
	var st ResourceStats
	if c == nil {
		return st, errValueNilCache
	}
	st.Unscannable += valueScrubAttributes(rs.Resource().Attributes(), c, IsContentKey)
	scopes := rs.ScopeSpans()
	for i := 0; i < scopes.Len(); i++ {
		spans := scopes.At(i).Spans()
		for j := 0; j < spans.Len(); j++ {
			sp := spans.At(j)
			st.Unscannable += valueScrubAttributes(sp.Attributes(), c, IsContentKey)
			if msg := sp.Status().Message(); msg != "" {
				v := pcommon.NewValueStr(msg)
				st.Unscannable += valueScrubOne(v, c)
				if v.Str() != msg {
					sp.Status().SetMessage(v.Str())
				}
			}
			events := sp.Events()
			for k := 0; k < events.Len(); k++ {
				st.Unscannable += valueScrubAttributes(events.At(k).Attributes(), c, nil)
			}
			st.Spans++
		}
	}
	return st, nil
}
