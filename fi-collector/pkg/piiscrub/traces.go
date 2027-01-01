package piiscrub

import (
	"strings"

	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

// ResourceStats is what ScrubResourceSpansWithStats did to one ResourceSpans.
type ResourceStats struct {
	// Spans is the number of spans walked.
	Spans int
	// Unscannable counts values (and map keys) replaced by an unscannable
	// marker, including plain or signed ID tokens. An unchanged value that
	// already held the ordinary marker is not counted.
	Unscannable int
	// DroppedMetadata counts flattened attributes omitted instead of rebuilding
	// an oversized attribute map to rename them.
	DroppedMetadata int
	// DroppedIdentities counts attribute sets whose end-user ID attributes
	// were removed: a structured ID could not be rebuilt within the native
	// map limit, a structured ID was refused as a whole or had a key or leaf
	// refused under a project signer, or repeated user.id.type values
	// disagree.
	DroppedIdentities int
}

// ScrubResourceSpans scrubs one ResourceSpans in place, for a project whose
// PII redaction is on, and returns the number of spans it walked:
//
//   - resource and span attributes, under the ID rule for end-user IDs
//     and the content-key and whole-value-key rules for other attributes;
//   - every span's name, status message, and event names, as content strings;
//   - every span event's attributes, every value;
//   - flattened metadata key suffixes on resources, spans and events.
//
// For a cache set to the hide_io mode (Cache.HideIO), content values, status
// messages and event text are replaced with HiddenIO instead of being scanned.
//
// Links and scope attributes are not changed.
//
// c is the cache of the request's project that rs belongs to; it must not be
// shared with another project. An error means the walk could not finish; the
// caller must not store any part of rs.
func ScrubResourceSpans(rs ptrace.ResourceSpans, c *Cache) (int, error) {
	st, err := ScrubResourceSpansWithStats(rs, c)
	return st.Spans, err
}

// ScrubResourceSpansWithStats is ScrubResourceSpans, also counting the
// values replaced by an unscannable marker.
func ScrubResourceSpansWithStats(rs ptrace.ResourceSpans, c *Cache) (ResourceStats, error) {
	var st ResourceStats
	if c == nil {
		return st, errValueNilCache
	}
	if err := st.scrubAttributes(rs.Resource().Attributes(), c, false); err != nil {
		return st, err
	}
	scopes := rs.ScopeSpans()
	for i := 0; i < scopes.Len(); i++ {
		spans := scopes.At(i).Spans()
		for j := 0; j < spans.Len(); j++ {
			sp := spans.At(j)
			if err := st.scrubAttributes(sp.Attributes(), c, false); err != nil {
				return st, err
			}
			if scrubbed, changed := st.scrubString(sp.Name(), c); changed {
				sp.SetName(scrubbed)
			}
			if c.hideIO && sp.Status().Message() != "" {
				sp.Status().SetMessage(HiddenIO)
			} else if scrubbed, changed := st.scrubString(sp.Status().Message(), c); changed {
				sp.Status().SetMessage(scrubbed)
			}
			events := sp.Events()
			for k := 0; k < events.Len(); k++ {
				ev := events.At(k)
				if scrubbed, changed := st.scrubString(ev.Name(), c); changed {
					ev.SetName(scrubbed)
				}
				if err := st.scrubAttributes(ev.Attributes(), c, true); err != nil {
					return st, err
				}
			}
			st.Spans++
		}
	}
	return st, nil
}

// scrubString scans s as a content string, returning the scrubbed value and
// whether it changed.
func (st *ResourceStats) scrubString(s string, c *Cache) (string, bool) {
	if s == "" {
		return s, false
	}
	v := pcommon.NewValueStr(s)
	st.Unscannable += valueScrubOne(v, c)
	out := v.Str()
	return out, out != s
}

const flatMetadataPrefix = "user.metadata."

func metadataSuffix(k string) (string, bool) {
	if len(k) < len(flatMetadataPrefix) || !strings.EqualFold(k[:len(flatMetadataPrefix)], flatMetadataPrefix) {
		return "", false
	}
	return k[len(flatMetadataPrefix):], true
}

// metadataNameScanner scans the suffix of a flattened metadata name, or a
// top-level key of the nested user.metadata. An email address there can end
// at a '.' segment boundary.
type metadataNameScanner struct{ *Cache }

func (s metadataNameScanner) ScanText(text string, strict bool) (string, error) {
	return s.scanText(text, strict, scanMetadataName)
}

// Only user.id uses its sibling's declared type, not hashes or aliases. A
// decoded map can repeat a key: agree is false when the user.id.type
// occurrences differ, as the scan and the stored row could then use
// different types.
func userIDMode(m pcommon.Map) (mode scanMode, agree bool) {
	mode, agree = scanID, true
	var first pcommon.Value
	seen := false
	m.Range(func(k string, v pcommon.Value) bool {
		switch {
		case k != "user.id.type":
		case !seen:
			first, seen = v, true
			if v.Type() == pcommon.ValueTypeStr && v.Str() == "phone" {
				mode = scanIDContentPhones
			}
		case v.Type() != first.Type() || v.AsString() != first.AsString():
			agree = false
			return false
		}
		return true
	})
	return mode, agree
}

func (st *ResourceStats) scrubAttributes(m pcommon.Map, c *Cache, event bool) error {
	idMode, idTypeAgrees := userIDMode(m)
	if !event && !idTypeAgrees {
		// Store no end-user identity rather than one derived under a type
		// that differs from the stored one. Count it without any value.
		n := m.Len()
		m.RemoveIf(func(k string, _ pcommon.Value) bool { return isEndUserID(k) })
		if m.Len() != n {
			st.DroppedIdentities++
		}
	}
	oversized := m.Len() > valueMaxRenamedMapKeys
	var changed map[string]string
	var scanErr error
	// For a bounded map, collect renames in wire order alongside the value
	// scans. For a larger map, remove only changed names in one linear pass.
	scrubName := func(k string) (drop bool) {
		suffix, flat := metadataSuffix(k)
		if !flat || scanErr != nil {
			return false
		}
		budget, cap := c.byBudget, c.byCap
		w := valueWalk{scanner: metadataNameScanner{c}}
		out, err := w.scan(suffix)
		if err != nil {
			scanErr = err
			return false
		}
		if out == suffix {
			return false
		}
		if oversized {
			// Count the drop, not a stored mask. Scan work remains charged.
			c.byBudget, c.byCap = budget, cap
			st.DroppedMetadata++
			return true
		}
		st.Unscannable += w.masked
		if changed == nil {
			changed = make(map[string]string)
		}
		changed[k] = k[:len(flatMetadataPrefix)] + out
		return false
	}
	if oversized {
		m.RemoveIf(func(k string, _ pcommon.Value) bool { return scrubName(k) })
		if scanErr != nil {
			return scanErr
		}
	}
	var dropIdentity bool
	var idMasked, idBudget, idCap int
	m.Range(func(k string, v pcommon.Value) bool {
		switch {
		case c.hideIO && (event || !isEndUserID(k)) && hideValue(k, v, event, 0):
			// Replaced as a whole: nothing of it is left to scan.
		case !event && isEndUserID(k):
			mode := scanID
			if k == "user.id" {
				mode = idMode
			}
			budget, cap := c.byBudget, c.byCap
			masked, drop := scrubEndUserID(v, c, mode)
			idMasked += masked
			idBudget += c.byBudget - budget
			idCap += c.byCap - cap
			dropIdentity = dropIdentity || drop
		case event || isScrubbedAttributeKey(k):
			st.Unscannable += valueScrubSelectedAttr(v, c, k, !event)
		}
		if !oversized {
			scrubName(k)
		}
		return scanErr == nil
	})
	if dropIdentity {
		// Neither the converter nor another ID attribute should derive a user
		// from a shared refusal marker. Keep the rest of the span.
		m.RemoveIf(func(k string, _ pcommon.Value) bool { return isEndUserID(k) })
		st.DroppedIdentities++
		c.byBudget -= idBudget
		c.byCap -= idCap
	} else {
		st.Unscannable += idMasked
	}
	if scanErr == nil && len(changed) != 0 {
		renameMetadataKeys(m, changed)
	}
	return scanErr
}

// Reserve original names, including later literal tokens. Assign suffixes in
// key order so reordering the flattened attributes preserves their names.
func renameMetadataKeys(m pcommon.Map, changed map[string]string) {
	type entry struct {
		key string
		val pcommon.Value
	}
	var entries []entry
	m.Range(func(k string, v pcommon.Value) bool {
		if _, flat := metadataSuffix(k); flat {
			entries = append(entries, entry{k, v})
		}
		return true
	})
	keys, scanned := make([]string, len(entries)), make([]string, len(entries))
	for i, e := range entries {
		keys[i], scanned[i] = e.key, e.key
		if out, ok := changed[e.key]; ok {
			scanned[i] = out
		}
	}
	for i, name := range valueRenameKeys(keys, scanned, true) {
		if name != keys[i] {
			entries[i].val.CopyTo(m.PutEmpty(name))
		}
	}
	m.RemoveIf(func(k string, _ pcommon.Value) bool {
		_, remove := changed[k]
		return remove
	})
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
	texts    [scanModeCount]map[string]struct{} // separate entries for each scan mode
	docs     [scanModeCount]map[string]struct{} // possible JSON documents
	entries  int
	keyBytes int
}

// Add returns the estimated scan work that rs adds to the groups already
// added. It selects what the walk selects: resource and span attribute
// values under the ID, content-key and whole-value-key rules, every span event
// attribute value, and every status message. Only flattened metadata suffixes
// count from top-level names; nested map keys count too. Call-number strings
// do not count. An
// integer counts its decimal digits only when the walk scans it as a number,
// and a media data URI counts only its header. Text the walk masks without a
// candidate search counts nothing.
//
// Each distinct text counts its bytes once per project and scan mode, because
// the cache answers a repeat without scanning it. The estimate remains approximate:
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
	n := d.attributes(rs.Resource().Attributes(), false)
	scopes := rs.ScopeSpans()
	for i := 0; i < scopes.Len(); i++ {
		spans := scopes.At(i).Spans()
		for j := 0; j < spans.Len(); j++ {
			sp := spans.At(j)
			n += d.attributes(sp.Attributes(), false)
			n += d.leaf(sp.Status().Message(), scanContent)
			events := sp.Events()
			for k := 0; k < events.Len(); k++ {
				n += d.attributes(events.At(k).Attributes(), true)
			}
		}
	}
	return n
}
