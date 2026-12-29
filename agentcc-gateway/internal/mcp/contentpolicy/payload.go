package contentpolicy

import (
	"bytes"
	"encoding/json"
	"strings"
	"unicode"

	"github.com/futureagi/agentcc-gateway/internal/mcp/contentbounds"
)

var resultArrayKeys = []string{
	"tools",
	"resources",
	"resourceTemplates",
	"prompts",
	"content",
	"contents",
	"messages",
}

// canonicalSimpleFold maps each rune to the lowest rune in its
// unicode.SimpleFold equivalence class, matching Go encoding/json's
// case-insensitive struct-field matching (including ASCII case, U+017F long-s,
// and U+212A Kelvin sign).
func canonicalSimpleFold(s string) string {
	var b strings.Builder
	b.Grow(len(s))
	for _, r := range s {
		minR := r
		for next := unicode.SimpleFold(r); next != r; next = unicode.SimpleFold(next) {
			if next < minR {
				minR = next
			}
		}
		b.WriteRune(minR)
	}
	return b.String()
}

// rejectAmbiguousKeys refuses any top-level JSON object that contains either:
//  1. two distinct keys that fold-match under unicode.SimpleFold (so Go's
//     encoding/json could collapse them onto the same struct field), or
//  2. a key that fold-matches one of canonicalKeys without being byte-equal
//     to it (e.g. "Content", "CONTENT", "tool\u017f", "Result").
func rejectAmbiguousKeys(object map[string]json.RawMessage, canonicalKeys []string) error {
	seenFolded := make(map[string]struct{}, len(object))
	for k := range object {
		folded := canonicalSimpleFold(k)
		if _, dup := seenFolded[folded]; dup {
			return ErrShape
		}
		seenFolded[folded] = struct{}{}
		for _, target := range canonicalKeys {
			if k != target && strings.EqualFold(k, target) {
				return ErrShape
			}
		}
	}
	return nil
}

// SelectResult validates an MCP result object and returns only the exact-key
// selected payload members that passed all item, shape, and duplicate-key
// bounds. Callers can unmarshal directly from the returned map so case-variant
// or Unicode-folded keys never reach typed decoding unchecked.
func SelectResult(raw []byte, inherited int64) (map[string]json.RawMessage, error) {
	if err := Object(raw, inherited); err != nil {
		return nil, err
	}
	return selectScanned(raw, inherited)
}

// selectScanned is SelectResult for an object that a scan with the same limits accepted,
// alone or as a part of a larger text. Its arrays and items are parts of that text, so
// their bytes, depth and nodes are within the limits, each and all together. What is left
// to check is that each array is one, that its items are objects, and how many there are.
// A part that is refused is scanned for the reason: MaxItems counts from the root of a
// scan, so an array in the place of an object can have too many items itself.
func selectScanned(raw []byte, inherited int64) (map[string]json.RawMessage, error) {
	var object map[string]json.RawMessage
	if err := json.Unmarshal(raw, &object); err != nil {
		return nil, ErrShape
	}
	if err := rejectAmbiguousKeys(object, resultArrayKeys); err != nil {
		return nil, err
	}
	limits := Limits(inherited)
	var total int64
	selected := make(map[string]json.RawMessage)
	for _, key := range resultArrayKeys {
		value, present := object[key]
		if !present {
			continue
		}
		// Existing typed empty slices may marshal as null; preserve that
		// representation as an empty result, never as an unbounded bypass.
		if bytes.Equal(bytes.TrimSpace(value), []byte("null")) {
			selected[key] = value
			continue
		}
		summary, err := contentbounds.Scan(bytes.NewReader(value), limits)
		if err != nil {
			return nil, err
		}
		if summary.Kind() != contentbounds.KindArray {
			return nil, ErrShape
		}
		// In the order of the items: one that is no object is refused as such, unless an
		// item before it was already one too many.
		count, objects := summary.Counts().RootArrayItems, summary.LeadingObjects()
		if objects < count && total+objects <= limits.MaxItems {
			var items []json.RawMessage
			if err := json.Unmarshal(value, &items); err != nil {
				return nil, ErrShape
			}
			if err := Object(items[objects], inherited); err != nil {
				return nil, err
			}
			return nil, ErrShape
		}
		total += count
		if total > limits.MaxItems {
			return nil, contentbounds.TooManyItems()
		}
		selected[key] = value
	}
	return selected, nil
}

// Result selects actual MCP payload arrays only after the entire object is
// validated. Unknown fields remain byte-preserved and subject to envelope
// byte/node/depth bounds. All selected items share one aggregate budget.
// Any case-variant or Unicode simple-fold equivalent of a selected key (or any
// fold-colliding sibling keys) is refused before typed decoding can accept it.
func Result(raw []byte, inherited int64) error {
	_, err := SelectResult(raw, inherited)
	return err
}

// Envelope scans before any JSON decoder can collapse duplicate keys or
// replace malformed UTF-8. Any case-variant or Unicode simple-fold equivalent
// of "result" (or fold-colliding sibling keys) is refused. A success result
// gets its own selected-item pass.
func Envelope(raw []byte, inherited int64) error {
	if err := Object(raw, inherited); err != nil {
		return err
	}
	return ScannedEnvelope(raw, inherited)
}

// ScannedEnvelope is Envelope for a text that Object or ReadObject just accepted with the
// same limit. Any other text needs Envelope.
func ScannedEnvelope(raw []byte, inherited int64) error {
	var object map[string]json.RawMessage
	if err := json.Unmarshal(raw, &object); err != nil {
		return ErrShape
	}
	if err := rejectAmbiguousKeys(object, []string{"result"}); err != nil {
		return err
	}
	result, ok := object["result"]
	if !ok {
		return nil
	}
	if !bytes.HasPrefix(result, []byte("{")) {
		if err := Object(result, inherited); err != nil {
			return err
		}
	}
	_, err := selectScanned(result, inherited)
	return err
}
