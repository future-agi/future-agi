package adapter

import (
	"encoding/json"
	"io"
	"math"
	"strconv"
	"strings"
)

// Typed metadata derivation.
//
// traceAI's using_metadata / setMetadata send one JSON string under the
// `metadata` attribute, so a numeric or boolean metadata value is stored only
// as text and cannot be compared numerically. deriveMetadataScalars copies
// each top-level finite number and boolean of that JSON object into the typed
// maps as `metadata.<key>`, so the existing span-attribute number and boolean
// filters work on it. Nothing else changes: the JSON string stays as stored,
// and the derived value is exactly what that already-stored string holds.
//
// Must match derive_metadata_scalars in
// futureagi/tracer/services/clickhouse/v2/adapter.py.
const (
	metadataAttribute      = "metadata"
	metadataDerivedPrefix  = "metadata."
	maxMetadataJSONBytes   = 64 * 1024
	maxMetadataJSONDepth   = 64
	maxDerivedMetadataKeys = 32
	maxMetadataKeyLength   = 128
)

type derivedMetadata struct {
	key    string
	number float64
	isBool bool
	flag   bool
}

// deriveMetadataScalars runs after every explicit attribute has been routed:
// an explicit attribute with the derived name, in any map, always wins.
// Anything unexpected derives nothing rather than part of the object.
func deriveMetadataScalars(
	attrsString map[string]string,
	attrsNumber map[string]float64,
	attrsBool map[string]uint8,
	overflow map[string]any,
) {
	raw, ok := attrsString[metadataAttribute]
	if !ok || len(raw) > maxMetadataJSONBytes {
		return
	}
	// Cheap reject before any decoding: the top level must be an object.
	if trimmed := strings.TrimLeft(raw, " \t\r\n"); trimmed == "" || trimmed[0] != '{' {
		return
	}
	if !withinMetadataDepth(raw) {
		return
	}
	dec := json.NewDecoder(strings.NewReader(raw))
	if tok, err := dec.Token(); err != nil || tok != json.Delim('{') {
		return
	}
	var picked []derivedMetadata
	// seen holds every eligible key, including those past the derivation cap.
	// It is deliberately not capped at maxDerivedMetadataKeys: a repeat after
	// the cap must still derive nothing (shared case "a repeat after the cap
	// still derives nothing"), so keys beyond the cap must still be recorded.
	// It stays bounded because the input is capped at maxMetadataJSONBytes
	// (64 KiB), which bounds the number of keys the object can hold.
	var seen map[string]struct{}
	// RawMessage validates the value without building nested containers.
	// It is reused across keys: Decode into an existing RawMessage truncates
	// and appends, reusing its capacity. Nothing kept outside the loop body
	// aliases it (string(value) copies).
	var value json.RawMessage
	for dec.More() {
		tok, err := dec.Token()
		if err != nil {
			return
		}
		key, ok := tok.(string)
		if !ok {
			return
		}
		if err := dec.Decode(&value); err != nil {
			return
		}
		if !eligibleMetadataKey(key) {
			continue
		}
		if _, dup := seen[key]; dup {
			// A repeated key has no single value; derive nothing.
			return
		}
		if seen == nil {
			seen = make(map[string]struct{}, 8)
		}
		seen[key] = struct{}{}
		if len(picked) >= maxDerivedMetadataKeys {
			continue
		}
		switch c := value[0]; {
		case c == 't' || c == 'f':
			picked = append(picked, derivedMetadata{key: key, isBool: true, flag: c == 't'})
		case c == '-' || c >= '0' && c <= '9':
			if n, ok := metadataNumber(string(value)); ok {
				picked = append(picked, derivedMetadata{key: key, number: n})
			}
		}
	}
	if tok, err := dec.Token(); err != nil || tok != json.Delim('}') {
		return
	}
	if _, err := dec.Token(); err != io.EOF {
		return
	}
	for _, d := range picked {
		name := metadataDerivedPrefix + d.key
		if metadataNameTaken(name, attrsString, attrsNumber, attrsBool, overflow) {
			continue
		}
		if d.isBool {
			if d.flag {
				attrsBool[name] = 1
			} else {
				attrsBool[name] = 0
			}
		} else {
			attrsNumber[name] = d.number
		}
	}
}

// metadataNumber accepts an integer literal within ±2^53 or a finite float.
func metadataNumber(literal string) (float64, bool) {
	if !strings.ContainsAny(literal, ".eE") {
		n, err := strconv.ParseInt(literal, 10, 64)
		if err != nil || n < minSafeInt || n > maxSafeInt {
			return 0, false
		}
		return float64(n), true
	}
	f, err := strconv.ParseFloat(literal, 64)
	// Out of range parses to ±Inf with an error. A non-finite value must
	// never reach attrsNumber: the row could not be encoded for insert.
	if err != nil || math.IsNaN(f) || math.IsInf(f, 0) {
		return 0, false
	}
	return f, true
}

func eligibleMetadataKey(key string) bool {
	if key == "" || len(key) > maxMetadataKeyLength {
		return false
	}
	for i := 0; i < len(key); i++ {
		c := key[i]
		if !(c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z' || c >= '0' && c <= '9' ||
			c == '_' || c == '.' || c == '-') {
			return false
		}
	}
	return true
}

func metadataNameTaken(
	name string,
	attrsString map[string]string,
	attrsNumber map[string]float64,
	attrsBool map[string]uint8,
	overflow map[string]any,
) bool {
	if _, ok := attrsString[name]; ok {
		return true
	}
	if _, ok := attrsNumber[name]; ok {
		return true
	}
	if _, ok := attrsBool[name]; ok {
		return true
	}
	_, ok := overflow[name]
	return ok
}

// withinMetadataDepth bounds container nesting with the same byte scan as the
// Python side, whose decoder would otherwise hit its recursion limit on
// input this decoder accepts.
func withinMetadataDepth(raw string) bool {
	depth, inString, escaped := 0, false, false
	for i := 0; i < len(raw); i++ {
		c := raw[i]
		if inString {
			switch {
			case escaped:
				escaped = false
			case c == '\\':
				escaped = true
			case c == '"':
				inString = false
			}
			continue
		}
		switch c {
		case '"':
			inString = true
		case '{', '[':
			depth++
			if depth > maxMetadataJSONDepth {
				return false
			}
		case '}', ']':
			depth--
		}
	}
	return true
}
