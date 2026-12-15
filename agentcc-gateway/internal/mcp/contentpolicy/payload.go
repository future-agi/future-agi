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
	var object map[string]json.RawMessage
	if err := json.Unmarshal(raw, &object); err != nil {
		return nil, ErrShape
	}
	if err := rejectAmbiguousKeys(object, resultArrayKeys); err != nil {
		return nil, err
	}
	limits := Limits(inherited)
	acc, err := contentbounds.NewAccumulator(limits)
	if err != nil {
		return nil, err
	}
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
		var items []json.RawMessage
		if err := json.Unmarshal(value, &items); err != nil {
			return nil, ErrShape
		}
		for _, item := range items {
			if err := AddItem(acc, item, limits); err != nil {
				return nil, err
			}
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
	var object map[string]json.RawMessage
	if err := json.Unmarshal(raw, &object); err != nil {
		return ErrShape
	}
	if err := rejectAmbiguousKeys(object, []string{"result"}); err != nil {
		return err
	}
	if result, ok := object["result"]; ok {
		return Result(result, inherited)
	}
	return nil
}
