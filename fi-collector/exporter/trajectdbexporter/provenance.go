package trajectdbexporter

import (
	"encoding/json"
	"slices"
	"strconv"
	"strings"

	"github.com/future-agi/future-agi/fi-collector/pkg/curatedwriter"
)

// What a span names of a simulation call: the call, the provider's call, the
// simulation origin mark and the runs beside it. The backend withholds the
// recordings of some of those calls. TrajectDB keeps one state of a span, so a
// span sent again without the name would give the recording away; each state
// that names something is therefore also a row of
// simulation_recording_provenance, which nothing replaces.
//
// The keys, the places they are read in and what counts as a value must match
// provenance_row in futureagi/tracer/services/simulation_recordings.py. A name
// missed here is a recording served; one too many withholds a trace.
var (
	callLinkKeys       = []string{"fi.simulator.call_execution_id", "fi.simulator.callExecutionId", "call_execution_id", "callExecutionId"}
	nestedCallLinkKeys = []string{"call_execution_id", "callExecutionId"}
	// The first of these a raw provider log has is the provider's call id.
	providerCallIDKeys = []string{"id", "call_id", "conversation_id", "sid"}
)

const (
	rawLogKey         = "raw_log"
	evalAttributesKey = "eval_attributes"
	metadataKey       = "metadata"
	// Longest name kept. No id is near it, and a longer text names no call
	// whether it is whole or cut.
	maxNameBytes = 512
)

// namedFields are the top-level keys read from a JSON text; the rest of a raw
// call log, megabytes of transcript, is skipped.
var namedFields = func() map[string]struct{} {
	fields := map[string]struct{}{"fi": {}, rawLogKey: {}, evalAttributesKey: {}, metadataKey: {}}
	for _, name := range []string{"origin", "run_id", "run_test_id"} {
		fields["fi.simulation."+name] = struct{}{}
	}
	for _, key := range slices.Concat(callLinkKeys, providerCallIDKeys) {
		fields[key] = struct{}{}
	}
	return fields
}()

// namingWords: a JSON text without one of them names nothing. A key can be
// spelled with \u escapes.
var namingWords = []string{"call_execution_id", "callExecutionId", "simulat", rawLogKey, `\u`}

// lookup reads one key of a source, nil without it.
type lookup func(key string) any

func objectLookup(object map[string]any) lookup {
	return func(key string) any { return object[key] }
}

// Provenance is what a span with these attributes (split as adapter.Split does)
// and resource attributes names, nil for nothing. The caller fills its ids.
func Provenance(attrsStr map[string]string, attrsNum map[string]float64, attrsBool map[string]uint8, overflow, resourceAttrs map[string]any) *curatedwriter.Provenance {
	var p curatedwriter.Provenance
	attributes := func(key string) any {
		if v, ok := attrsStr[key]; ok {
			return v
		}
		if v, ok := attrsNum[key]; ok {
			return v
		}
		if v, ok := attrsBool[key]; ok {
			return v != 0
		}
		return overflow[key]
	}
	// TrajectDB lists the top-level keys of the metadata and of the resource
	// attributes among the span's attributes, so each is read like them.
	readNames(&p, attributes)
	if metadata := decodedObject(attributes(metadataKey), true); metadata != nil {
		readNames(&p, objectLookup(metadata))
	}
	readNames(&p, objectLookup(resourceAttrs))
	if len(p.CallLinks) == 0 && p.ProviderCallID == "" && !p.SimulationOrigin && len(p.RunIDs) == 0 && len(p.RunTestIDs) == 0 {
		return nil
	}
	return &p
}

// readNames adds what one source names to p.
func readNames(p *curatedwriter.Provenance, source lookup) {
	readLinks(p, source)
	for _, container := range []string{evalAttributesKey, rawLogKey, metadataKey} {
		object := decodedObject(source(container), container != rawLogKey)
		if object == nil {
			continue
		}
		readLinks(p, objectLookup(object))
		if container == rawLogKey && p.ProviderCallID == "" {
			for _, key := range providerCallIDKeys {
				if v := object[key]; v != nil && v != "" {
					p.ProviderCallID = nameText(v)
					break
				}
			}
		}
	}

	marks := func(get lookup, prefix string) {
		p.SimulationOrigin = p.SimulationOrigin || truthy(get(prefix+"origin"))
		if v := get(prefix + "run_id"); truthy(v) {
			p.RunIDs = addName(p.RunIDs, nameText(v))
		}
		if v := get(prefix + "run_test_id"); truthy(v) {
			p.RunTestIDs = addName(p.RunTestIDs, nameText(v))
		}
	}
	marks(source, "fi.simulation.")
	if nested := nestedObject(source, "simulation"); nested != nil {
		marks(objectLookup(nested), "")
	}
}

func readLinks(p *curatedwriter.Provenance, source lookup) {
	for _, key := range callLinkKeys {
		if v := source(key); v != nil {
			p.CallLinks = addName(p.CallLinks, nameText(v))
		}
	}
	if simulator := nestedObject(source, "simulator"); simulator != nil {
		for _, key := range nestedCallLinkKeys {
			if v := simulator[key]; truthy(v) {
				p.CallLinks = addName(p.CallLinks, nameText(v))
			}
		}
	}
}

// nestedObject is {"fi": {group: {...}}} of a source.
func nestedObject(source lookup, group string) map[string]any {
	parent, _ := source("fi").(map[string]any)
	object, _ := parent[group].(map[string]any)
	return object
}

func addName(names []string, name string) []string {
	if name == "" || slices.Contains(names, name) {
		return names
	}
	return append(names, name)
}

// nameText is a value as text, trimmed: a UUID in its one spelling.
func nameText(value any) string {
	var text string
	switch v := value.(type) {
	case string:
		text = v
	case float64:
		// Every number attribute is a float; 42 was sent as 42.
		text = strconv.FormatFloat(v, 'f', -1, 64)
	default:
		encoded, err := json.Marshal(v)
		if err != nil {
			return ""
		}
		text = string(encoded)
	}
	text = strings.TrimSpace(text)
	if id, ok := canonicalUUID(text); ok {
		return id
	}
	if len(text) > maxNameBytes {
		text = strings.ToValidUTF8(text[:maxNameBytes], "")
	}
	return text
}

// truthy is Python's truth of a decoded value.
func truthy(value any) bool {
	switch v := value.(type) {
	case nil:
		return false
	case bool:
		return v
	case string:
		return v != ""
	case int64:
		return v != 0
	case float64:
		return v != 0
	case json.Number:
		f, err := v.Float64()
		return err != nil || f != 0
	case map[string]any:
		return len(v) > 0
	case []any:
		return len(v) > 0
	}
	return true
}

// decodedObject is value as an object: one as it is, or the namedFields of its
// JSON text, which may itself hold quoted JSON text. nil for anything else, and
// with needsWord for a text that names nothing.
func decodedObject(value any, needsWord bool) map[string]any {
	for range 2 {
		text, ok := value.(string)
		if !ok {
			break
		}
		if text = strings.TrimSpace(text); text == "" {
			return nil
		}
		if needsWord && !slices.ContainsFunc(namingWords, func(word string) bool { return strings.Contains(text, word) }) {
			return nil
		}
		if value, ok = decodeNamed(text); ok {
			continue
		}
		// Python writes and reads these, which are not JSON.
		if !strings.Contains(text, "NaN") && !strings.Contains(text, "Infinity") {
			return nil
		}
		if value, ok = decodeNamed(withoutConstants(text)); !ok {
			return nil
		}
	}
	object, _ := value.(map[string]any)
	return object
}

// decodeNamed decodes an object's namedFields, or a quoted text.
func decodeNamed(text string) (any, bool) {
	switch text[0] {
	case '"':
		var quoted string
		err := json.Unmarshal([]byte(text), &quoted)
		return quoted, err == nil
	case '{':
	default:
		return nil, false
	}
	var fields map[string]json.RawMessage
	if json.Unmarshal([]byte(text), &fields) != nil {
		return nil, false
	}
	object := make(map[string]any, 4)
	for key, raw := range fields {
		if _, named := namedFields[key]; !named {
			continue
		}
		decoder := json.NewDecoder(strings.NewReader(string(raw)))
		decoder.UseNumber() // an id sent as a number keeps its digits
		var value any
		if decoder.Decode(&value) != nil {
			return nil, false
		}
		object[key] = value
	}
	return object, true
}

// withoutConstants replaces NaN, Infinity and -Infinity outside JSON strings
// with null.
func withoutConstants(text string) string {
	var out strings.Builder
	out.Grow(len(text))
	inString := false
	for i := 0; i < len(text); i++ {
		switch c := text[i]; {
		case inString && c == '\\' && i+1 < len(text):
			out.WriteByte(c)
			i++
		case c == '"':
			inString = !inString
		case !inString && (c == 'N' || c == 'I' || c == '-'):
			replaced := false
			for _, constant := range []string{"NaN", "Infinity", "-Infinity"} {
				if strings.HasPrefix(text[i:], constant) {
					out.WriteString("null")
					i += len(constant) - 1
					replaced = true
					break
				}
			}
			if replaced {
				continue
			}
		}
		out.WriteByte(text[i])
	}
	return out.String()
}
