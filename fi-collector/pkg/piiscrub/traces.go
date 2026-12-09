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
//   - resource attributes, under the content-key and whole-value-key rules
//     (ScrubContentAttributes);
//   - every span's attributes, under the same rules;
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
	st.Unscannable += valueScrubAttributes(rs.Resource().Attributes(), c, isScrubbedAttributeKey)
	scopes := rs.ScopeSpans()
	for i := 0; i < scopes.Len(); i++ {
		spans := scopes.At(i).Spans()
		for j := 0; j < spans.Len(); j++ {
			sp := spans.At(j)
			st.Unscannable += valueScrubAttributes(sp.Attributes(), c, isScrubbedAttributeKey)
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

// ScanDemand estimates the scan work of ScrubResourceSpans on rs alone, with
// a fresh cache. It is new(ProjectDemand).Add(rs).
func ScanDemand(rs ptrace.ResourceSpans) int {
	return new(ProjectDemand).Add(rs)
}

// ProjectDemand estimates the scan work of ScrubResourceSpans across the
// resource groups of one project, which share one Cache, for ordering the
// projects of a request. Use one ProjectDemand per project; the zero value
// is ready to use. It records the distinct texts it has counted as references
// to the request's own strings, not copies, at most as many as the request
// cache holds per project. Projects never share a resource group, so all
// estimates together record at most one entry per leaf of the request.
// Discard them before the walk.
type ProjectDemand struct {
	texts    map[string]struct{} // text passed to a scan as it is
	docs     map[string]struct{} // possible JSON documents
	entries  int
	keyBytes int
}

// Add returns the estimated scan work that rs adds to the groups already
// added. It selects what the walk selects: resource and span attribute
// values under the content-key and whole-value-key rules, every span event
// attribute value, and every status message. Top-level attribute names and
// call-number strings
// are not scanned and are not counted; the keys of nested maps are. An
// integer counts its decimal digits only when the walk scans it as a number,
// and a media data URI counts only its header. Text the walk masks without a
// candidate search counts nothing.
//
// Each distinct text counts its bytes once per project, because the cache
// answers a repeat without scanning it. The estimate remains approximate:
//
//   - A possible JSON array or object counts its full text once, although the
//     walk scans only its keys and leaves, or masks a refused document
//     without a scan.
//   - Recording stops at the request cache limits (maxCacheEntries texts,
//     maxCacheKeyBytes bytes), after which repeats count in full. Those
//     limits are shared with the request's other projects, so the cache can
//     fill sooner and rescan repeats that the estimate counted once.
//   - Bytes only approximate the candidate findings a scan charges.
func (d *ProjectDemand) Add(rs ptrace.ResourceSpans) int {
	n := d.attributes(rs.Resource().Attributes(), isScrubbedAttributeKey)
	scopes := rs.ScopeSpans()
	for i := 0; i < scopes.Len(); i++ {
		spans := scopes.At(i).Spans()
		for j := 0; j < spans.Len(); j++ {
			sp := spans.At(j)
			n += d.attributes(sp.Attributes(), isScrubbedAttributeKey)
			n += d.leaf(sp.Status().Message())
			events := sp.Events()
			for k := 0; k < events.Len(); k++ {
				n += d.attributes(events.At(k).Attributes(), nil)
			}
		}
	}
	return n
}
