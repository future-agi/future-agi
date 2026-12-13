package adapter

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"math"
	"regexp"
	"strconv"
	"strings"

	"go.opentelemetry.io/collector/pdata/pcommon"
)

// The checks below take the file-read namespace out of a value that can hold
// it nested inside, as the Python OTLP writers do (CONTAINER_KEYS and
// file_attributes_as_sent in tracer/utils/skill_files_read.py): the two
// container keys, and a legacy eval_attributes map, whether the value is an
// object or JSON text. A value that holds none is stored as it was sent.
//
// A nested key is matched by its own name as well as by its key path, at any
// depth of a map or a list: a key named in the namespace is evidence, and a
// container key holds it, even under an outer dotted key whose path does not
// lead into the namespace (fi.skill holding fi.skill.files_read.path).

// isFileReadHolder reports whether key holds the namespace as a nested value.
// NUL characters are removed first: the Postgres copy drops them from jsonb
// keys.
func isFileReadHolder(key string) bool {
	switch strings.ReplaceAll(key, "\x00", "") {
	case "fi", "fi.skill", "eval_attributes":
		return true
	}
	return false
}

// holderPrefix is the key path of the values held under a holder key: an
// eval_attributes map is a whole attribute map of its own.
func holderPrefix(key string) string {
	key = strings.ReplaceAll(key, "\x00", "")
	if key == "eval_attributes" {
		return ""
	}
	return key + "."
}

// fileReadMark is in both the dotted and the nested form of a file-read key,
// so text without it cannot carry the namespace.
const fileReadMark = "files_read"

const (
	// JSON escapes are resolved at most this many layers deep.
	maxUnescapes = 16
	// Text with escapes is resolved only up to this length, so the check
	// stays bounded; longer text counts as naming the namespace.
	maxEscapedLength = 1 << 20
)

// One JSON string escape: \uXXXX, or a backslash before any one character.
var jsonEscape = regexp.MustCompile(`(?s)\\(?:u[0-9a-fA-F]{4}|.)`)

func unescapeJSON(match string) string {
	if len(match) == 6 && match[1] == 'u' {
		if code, err := strconv.ParseUint(match[2:], 16, 32); err == nil {
			return string(rune(code))
		}
	}
	return match[1:]
}

// textNamesFileRead reports whether text holds fileReadMark, as written or
// with its JSON escapes resolved one layer per pass, with NUL characters
// removed at every depth. Text with escapes that is too long to resolve, or
// that still holds escapes after many passes, counts as naming it.
func textNamesFileRead(text string) bool {
	text = strings.ReplaceAll(text, "\x00", "")
	if strings.Contains(text, fileReadMark) {
		return true
	}
	if !strings.Contains(text, `\`) {
		return false
	}
	if len(text) > maxEscapedLength {
		return true
	}
	for i := 0; i < maxUnescapes; i++ {
		resolved := strings.ReplaceAll(jsonEscape.ReplaceAllStringFunc(text, unescapeJSON), "\x00", "")
		if strings.Contains(resolved, fileReadMark) {
			return true
		}
		if !strings.Contains(resolved, `\`) || resolved == text {
			return false
		}
		text = resolved
	}
	return true
}

// decodeJSON decodes one JSON value, keeping numbers as json.Number, and
// refuses text with anything after that value.
func decodeJSON(text string) (any, bool) {
	dec := json.NewDecoder(strings.NewReader(text))
	dec.UseNumber()
	var value any
	if err := dec.Decode(&value); err != nil {
		return nil, false
	}
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return nil, false
	}
	return value, true
}

// readJSONObject reads text as the Python checks read a container: JSON text
// decoded, and decoded once more when it held quoted JSON text.
func readJSONObject(text string) (map[string]any, bool) {
	var value any = text
	for i := 0; i < 2; i++ {
		s, ok := value.(string)
		if !ok {
			break
		}
		s = strings.TrimSpace(s)
		if s == "" {
			return nil, false
		}
		decoded, ok := decodeJSON(s)
		if !ok {
			return nil, false
		}
		value = decoded
	}
	object, ok := value.(map[string]any)
	return object, ok
}

// encodeJSON writes value as JSON text, without escaping HTML characters.
func encodeJSON(value any) (string, bool) {
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(value); err != nil {
		return "", false
	}
	return strings.TrimSuffix(buf.String(), "\n"), true
}

// jsonInt reads an integer decoded from JSON (json.Number) or from a pcommon
// map (int64); a number written with a fraction or an exponent is not one.
func jsonInt(v any) (int64, bool) {
	switch n := v.(type) {
	case json.Number:
		if strings.ContainsAny(string(n), ".eE") {
			return 0, false
		}
		i, err := n.Int64()
		return i, err == nil
	case int64:
		return n, true
	default:
		return 0, false
	}
}

// validJSONFileReadValue is validFileReadValue for a decoded value.
func validJSONFileReadValue(key string, v any) bool {
	switch key {
	case "fi.skill.files_read.ordinal":
		items, ok := v.([]any)
		if !ok || len(items) > 32 {
			return false
		}
		for _, item := range items {
			n, ok := jsonInt(item)
			if !ok || n < 0 || n > 999999 {
				return false
			}
		}
		return true
	case "fi.skill.files_read.unmanaged_count", "fi.skill.files_read.dropped_count":
		n, ok := jsonInt(v)
		return ok && n >= 0 && n <= math.MaxInt32
	default:
		return false
	}
}

// nestedHolder reports whether key, at key path path in a map whose keys have
// the prefix prefix, holds the namespace as a nested value, and the key path
// prefix of the values held under it. A container key is one by its own name
// at any depth, as the Python checks match it (CONTAINER_KEYS), and is read
// as it is at the top; a legacy eval_attributes map is one only at the top of
// an attribute map.
func nestedHolder(prefix, key, path string) (string, bool) {
	if IsFileReadContainer(key) {
		return holderPrefix(key), true
	}
	if path == "fi" || path == "fi.skill" || (prefix == "" && path == "eval_attributes") {
		return holderPrefix(path), true
	}
	return "", false
}

// withoutFileEvidence returns attrs without the file-read namespace, whether
// its keys are dotted or nested under a container, and whether anything was
// taken out. A key is evidence when its key path or its own name is in the
// namespace, and the values of every other key are checked the same way at
// every depth. At the top of an attribute map (prefix "") the bounded
// ordinals and counts stay, as they do on the span itself.
func withoutFileEvidence(attrs map[string]any, prefix string) (map[string]any, bool) {
	out := make(map[string]any, len(attrs))
	changed := false
	for k, v := range attrs {
		path := strings.ReplaceAll(prefix+k, "\x00", "")
		if inner, ok := nestedHolder(prefix, k, path); ok {
			value, keep, didChange := holderValue(v, inner)
			changed = changed || didChange
			if keep {
				out[k] = value
			}
			continue
		}
		if IsFileReadKey(path) || IsFileReadKey(k) {
			if prefix == "" && k == path && validJSONFileReadValue(path, v) {
				out[k] = v
			} else {
				changed = true
			}
			continue
		}
		value, keep, didChange := ordinaryValue(v, path+".")
		changed = changed || didChange
		if keep {
			out[k] = value
		}
	}
	return out, changed
}

// ordinaryValue checks a value held under an ordinary key whose values have
// the key path prefix inner, as the Python checks walk one (_nested_value): a
// map is cleaned, each item of a list is checked in turn, and anything else,
// text included, is kept as it is. It returns the value to store, whether to
// keep the key, and whether the value changed. A map left empty is not kept;
// one left empty inside a list stays an empty item.
func ordinaryValue(v any, inner string) (any, bool, bool) {
	switch value := v.(type) {
	case map[string]any:
		cleaned, changed := withoutFileEvidence(value, inner)
		if !changed {
			return v, true, false
		}
		return cleaned, len(cleaned) > 0, true
	case []any:
		var cleaned []any
		for i, item := range value {
			itemValue, _, itemChanged := ordinaryValue(item, inner)
			if !itemChanged {
				continue
			}
			if cleaned == nil {
				cleaned = append([]any(nil), value...)
			}
			cleaned[i] = itemValue
		}
		if cleaned == nil {
			return v, true, false
		}
		return cleaned, true, true
	default:
		return v, true, false
	}
}

// holderValue checks a value held under a holder key whose values have the
// key path prefix inner. It returns the value to store, whether to keep the
// key, and whether the value changed. An object is cleaned; text is checked
// by holderText; anything else is kept unless, written as JSON, it names the
// namespace.
func holderValue(v any, inner string) (any, bool, bool) {
	switch value := v.(type) {
	case map[string]any:
		cleaned, changed := withoutFileEvidence(value, inner)
		if !changed {
			return v, true, false
		}
		if len(cleaned) == 0 {
			return nil, false, true
		}
		return cleaned, true, true
	case string:
		return holderText(value, inner)
	default:
		text, err := json.Marshal(value)
		if err != nil || textNamesFileRead(string(text)) {
			return nil, false, true
		}
		return v, true, false
	}
}

// holderText keeps text that does not name the namespace as it was sent.
// Text that does is read as an object, cleaned and written again as JSON
// text, so no earlier copy of a repeated key stays; text that does not read
// as an object, or that holds nothing else, is dropped.
func holderText(text string, inner string) (any, bool, bool) {
	if !textNamesFileRead(text) {
		return text, true, false
	}
	object, ok := readJSONObject(text)
	if !ok {
		return nil, false, true
	}
	cleaned, _ := withoutFileEvidence(object, inner)
	if len(cleaned) == 0 {
		return nil, false, true
	}
	encoded, ok := encodeJSON(cleaned)
	if !ok {
		return nil, false, true
	}
	return encoded, true, true
}

// encodable keeps a changed value only when it can be written as JSON, so a
// cleaned value never stops the row it belongs to from being stored.
func encodable(value any, keep, changed bool) (any, bool, bool) {
	if changed && keep {
		if _, ok := encodeJSON(value); !ok {
			return nil, false, true
		}
	}
	return value, keep, changed
}

// checkFileReadHolder applies the checks above to the value of a holder key:
// it returns the value to store, whether to keep the key, and whether the
// value changed. Split stores an unchanged value as it stores any other. A
// map or a list is read as otelValueToJSON reads it for the overflow, so a
// value that is not finite stays text there.
func checkFileReadHolder(key string, v pcommon.Value) (any, bool, bool) {
	inner := holderPrefix(key)
	switch v.Type() {
	case pcommon.ValueTypeStr:
		return holderText(v.Str(), inner)
	case pcommon.ValueTypeMap, pcommon.ValueTypeSlice:
		return encodable(holderValue(otelValueToJSON(v), inner))
	default:
		return nil, true, false
	}
}

// IsFileReadContainer reports whether key is one of the two container keys
// that hold the namespace as a nested value, fi and fi.skill, with NUL
// characters removed. Resource and event attributes are checked for these
// keys, as the Python writers check them (nonspan_attributes).
func IsFileReadContainer(key string) bool {
	switch strings.ReplaceAll(key, "\x00", "") {
	case "fi", "fi.skill":
		return true
	}
	return false
}

// FileReadContainerText checks the value of a container key and returns it
// as text (a map or a list written as JSON, as AsString writes it), whether
// to keep the key, and whether the value changed.
func FileReadContainerText(key string, v pcommon.Value) (string, bool, bool) {
	return checkedText(checkFileReadHolder(key, v))
}

// checkedText returns a checked value as text: a changed map or list written
// as JSON. It passes on whether to keep the key and whether the value
// changed, and drops a value that cannot be written.
func checkedText(value any, keep, changed bool) (string, bool, bool) {
	if !changed {
		return "", true, false
	}
	if !keep {
		return "", false, true
	}
	if text, ok := value.(string); ok {
		return text, true, true
	}
	text, ok := encodeJSON(value)
	if !ok {
		return "", false, true
	}
	return text, true, true
}

// CheckFileReadContainerValue checks the value of a container key in a map
// read with AsRaw: it returns the value to store, whether to keep the key,
// and whether the value changed.
func CheckFileReadContainerValue(key string, value any) (any, bool, bool) {
	return encodable(holderValue(value, holderPrefix(key)))
}

// namesNestedFileRead reports whether v, a map or a list, holds at any depth
// a map key that names the namespace or a container key, by its own name with
// NUL characters removed. It reads v in place, so the value of an ordinary
// key that holds no such key is neither copied nor changed.
func namesNestedFileRead(v pcommon.Value) bool {
	switch v.Type() {
	case pcommon.ValueTypeMap:
		found := false
		v.Map().Range(func(k string, item pcommon.Value) bool {
			found = IsFileReadKey(k) || IsFileReadContainer(k) || namesNestedFileRead(item)
			return !found
		})
		return found
	case pcommon.ValueTypeSlice:
		items := v.Slice()
		for i := 0; i < items.Len(); i++ {
			if namesNestedFileRead(items.At(i)) {
				return true
			}
		}
	}
	return false
}

// checkNestedFileRead checks the value of an ordinary key, one that is not a
// holder key, for keys nested in it that name the namespace or a container
// by their own name: those are taken out as at the top of the map
// (ordinaryValue). It returns the value to store, whether to keep the key,
// and whether the value changed. A map or a list is read as otelValueToJSON
// reads it for the overflow; text is not decoded.
func checkNestedFileRead(key string, v pcommon.Value) (any, bool, bool) {
	if !namesNestedFileRead(v) {
		return nil, true, false
	}
	inner := strings.ReplaceAll(key, "\x00", "") + "."
	return encodable(ordinaryValue(otelValueToJSON(v), inner))
}

// NestedFileReadText checks the value of an ordinary key as Split does
// (checkNestedFileRead) and returns it as text (a map or a list written as
// JSON, as AsString writes it), whether to keep the key, and whether the
// value changed.
func NestedFileReadText(key string, v pcommon.Value) (string, bool, bool) {
	return checkedText(checkNestedFileRead(key, v))
}

// CheckNestedFileReadValue checks the value of an ordinary key in a map read
// with AsRaw as Split checks it (checkNestedFileRead): it returns the value
// to store, whether to keep the key, and whether the value changed.
func CheckNestedFileReadValue(key string, value any) (any, bool, bool) {
	inner := strings.ReplaceAll(key, "\x00", "") + "."
	return encodable(ordinaryValue(value, inner))
}
