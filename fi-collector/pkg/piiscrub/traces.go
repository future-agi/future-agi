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
//   - every span's status message, scanned as text;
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
	if err := tracesScrubMap(rs.Resource().Attributes(), c, &st, ScrubContentAttributes); err != nil {
		return st, err
	}
	scopes := rs.ScopeSpans()
	for i := 0; i < scopes.Len(); i++ {
		spans := scopes.At(i).Spans()
		for j := 0; j < spans.Len(); j++ {
			sp := spans.At(j)
			if err := tracesScrubMap(sp.Attributes(), c, &st, ScrubContentAttributes); err != nil {
				return st, err
			}
			tracesScrubStatus(sp.Status(), c, &st)
			events := sp.Events()
			for k := 0; k < events.Len(); k++ {
				if err := tracesScrubMap(events.At(k).Attributes(), c, &st, ScrubAllAttributes); err != nil {
					return st, err
				}
			}
			st.Spans++
		}
	}
	return st, nil
}

// tracesScrubMap runs scrub over m and adds to st the values it made
// unscannable.
func tracesScrubMap(m pcommon.Map, c *Cache, st *ResourceStats, scrub func(pcommon.Map, *Cache) error) error {
	if m.Len() == 0 {
		return nil
	}
	before := tracesCountUnscannableMap(m)
	if err := scrub(m, c); err != nil {
		return err
	}
	if after := tracesCountUnscannableMap(m); after > before {
		st.Unscannable += after - before
	}
	return nil
}

// tracesScrubStatus scans a span's status message as text. A scan that
// fails or panics replaces the message with UnscannableValue: the message is
// one value, and one value never fails the walk.
func tracesScrubStatus(status ptrace.Status, c *Cache, st *ResourceStats) {
	msg := status.Message()
	if msg == "" {
		return
	}
	out := tracesScanStatusText(msg, c)
	if out == msg {
		return
	}
	status.SetMessage(out)
	if out == UnscannableValue {
		st.Unscannable++
	}
}

// tracesScanStatusText is c.ScanText(msg, true), with a failure or a panic
// turned into UnscannableValue. Neither the panic value nor the error is
// kept: either could quote msg.
func tracesScanStatusText(msg string, c *Cache) (out string) {
	defer func() {
		if recover() != nil {
			out = UnscannableValue
		}
	}()
	scanned, err := c.ScanText(msg, true)
	if err != nil {
		return UnscannableValue
	}
	return scanned
}

// tracesCountUnscannableMap counts the keys and string values in m, at any
// depth, that are exactly UnscannableValue.
func tracesCountUnscannableMap(m pcommon.Map) int {
	n := 0
	m.Range(func(k string, v pcommon.Value) bool {
		if k == UnscannableValue {
			n++
		}
		n += tracesCountUnscannableValue(v)
		return true
	})
	return n
}

func tracesCountUnscannableValue(v pcommon.Value) int {
	switch v.Type() {
	case pcommon.ValueTypeStr:
		if v.Str() == UnscannableValue {
			return 1
		}
	case pcommon.ValueTypeMap:
		return tracesCountUnscannableMap(v.Map())
	case pcommon.ValueTypeSlice:
		s := v.Slice()
		n := 0
		for i := 0; i < s.Len(); i++ {
			n += tracesCountUnscannableValue(s.At(i))
		}
		return n
	}
	return 0
}
