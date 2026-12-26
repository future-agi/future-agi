package models

import (
	"bytes"
	"cmp"
	"encoding/json"
	"maps"
	"math"
	"slices"
	"strings"
)

// GeminiToolSchema is the parameters of a function as they are sent to Gemini in
// parametersJsonSchema, and whether something of them is missing there. Gemini
// refuses many a keyword of JSON Schema, and the gateway takes them out. What they say
// is said in other words first, where Gemini has them: a reference is replaced by what
// it leads to, a const is an enum of one, a limit that is excluded is the next whole
// number, and null stays among the types. before is the form in which such a schema
// went out before that.
//
// The words that Gemini takes are listed at its responseJsonSchema:
// https://ai.google.dev/api/generate-content (generationConfig.responseJsonSchema)
func GeminiToolSchema(raw json.RawMessage, before bool) (sent json.RawMessage, missing bool) {
	plain, lost := withoutUnknownWords(raw)
	if before || !lost {
		return plain, lost
	}
	fuller, stillLost, ok := saidOtherwise(raw)
	if !ok {
		return plain, lost
	}
	return fuller, stillLost
}

// withLongerToolSchemas is req with the parameters of its functions as Gemini is sent them,
// where that is longer than what the client wrote: a definition is written out at each of
// its places.
func withLongerToolSchemas(model string, req *ChatCompletionRequest) *ChatCompletionRequest {
	if !strings.Contains(strings.ToLower(model), "gemini") {
		return req
	}
	var longer *ChatCompletionRequest
	for i, t := range req.Tools {
		raw := t.Function.Parameters
		if !bytes.ContainsAny(raw, `$\`) && !bytes.Contains(raw, []byte("const")) {
			continue // nothing in it grows
		}
		sent, _ := GeminiToolSchema(raw, req.SchemaAsBefore)
		if len(sent) <= len(raw) {
			continue
		}
		if longer == nil {
			clone := *req
			clone.Tools = slices.Clone(req.Tools)
			longer = &clone
		}
		longer.Tools[i].Function.Parameters = sent
	}
	return cmp.Or(longer, req)
}

// withoutUnknownWords is raw without the keywords that Gemini refuses, and whether one
// of them said something about the arguments. raw itself is the answer when it has none.
func withoutUnknownWords(raw json.RawMessage) (json.RawMessage, bool) {
	if len(raw) == 0 {
		return raw, false
	}
	var schema any
	if err := json.Unmarshal(raw, &schema); err != nil {
		return raw, false
	}
	var strip geminiStrip
	if !strip.node(schema) {
		return raw, false
	}
	normalized, err := json.Marshal(schema)
	if err != nil {
		return raw, false
	}
	return normalized, strip.lost
}

// saidOtherwise is withoutUnknownWords for a schema whose keywords were replaced
// where Gemini has other words for them. ok is false when there was nothing to
// replace, and for a schema that would grow too large.
func saidOtherwise(raw json.RawMessage) (sent json.RawMessage, lost, ok bool) {
	var schema any
	if json.Unmarshal(raw, &schema) != nil {
		return nil, false, false
	}
	root, _ := schema.(map[string]any)
	words := &geminiWords{root: root, left: maxToolSchemaNodes}
	schema = words.node(schema, nil)
	if !words.changed || words.left < 0 {
		return nil, false, false
	}
	strip := geminiStrip{keepsNull: true}
	strip.node(schema)
	out, err := json.Marshal(schema)
	if err != nil || len(out) > maxToolSchemaSize && len(out) > len(raw) {
		return nil, false, false
	}
	return out, strip.lost, true
}

// A definition can be used many times and be written out each time.
const (
	maxToolSchemaNodes = 5_000
	maxToolSchemaSize  = 256 << 10
)

type geminiWords struct {
	root    map[string]any
	left    int // how many nodes may follow
	changed bool
}

// node is a schema in Gemini's words. within holds the references that it stands
// in: one of them again would never end, and says nothing there.
func (w *geminiWords) node(value any, within []string) any {
	node, ok := value.(map[string]any)
	if w.left--; !ok || w.left < 0 {
		return value
	}
	node = maps.Clone(node)
	if target, isText := node["$ref"].(string); isText && !slices.Contains(within, target) {
		if definition, found := w.definition(target); found {
			w.changed = true
			within = append(slices.Clone(within), target)
			delete(node, "$ref")
			// What stands beside a reference says it more closely.
			merged := maps.Clone(definition)
			maps.Copy(merged, node)
			return w.node(merged, within)
		}
	}
	if all, isList := node["allOf"].([]any); isList && len(all) == 1 {
		if one, isSchema := all[0].(map[string]any); isSchema {
			w.changed = true
			delete(node, "allOf")
			merged := maps.Clone(one)
			maps.Copy(merged, node)
			return w.node(merged, within)
		}
	}
	if only, isText := node["const"].(string); isText && node["enum"] == nil {
		w.changed = true
		delete(node, "const")
		node["enum"] = []any{only}
		if node["type"] == nil {
			node["type"] = "string"
		}
	}
	if kinds, isList := node["type"].([]any); isList && len(kinds) == 2 && slices.Contains(kinds, any("null")) {
		w.changed = true // geminiStrip keeps it as it is
	}
	if kinds, _ := node["type"].([]any); node["type"] == "integer" || slices.Contains(kinds, any("integer")) && len(kinds) == 2 && slices.Contains(kinds, any("null")) {
		w.nextWhole(node, "exclusiveMinimum", "minimum", 1)
		w.nextWhole(node, "exclusiveMaximum", "maximum", -1)
	}
	if properties, isMap := node["properties"].(map[string]any); isMap {
		properties = maps.Clone(properties)
		for name, property := range properties {
			properties[name] = w.node(property, within)
		}
		node["properties"] = properties
	}
	for _, key := range []string{"items", "anyOf", "oneOf", "prefixItems"} {
		switch child := node[key].(type) {
		case map[string]any:
			node[key] = w.node(child, within)
		case []any:
			child = slices.Clone(child)
			for i := range child {
				child[i] = w.node(child[i], within)
			}
			node[key] = child
		}
	}
	return node
}

// nextWhole says a limit that is excluded with the one that is not, which must not
// stand there yet.
func (w *geminiWords) nextWhole(node map[string]any, excluded, included string, step float64) {
	limit, isNumber := node[excluded].(float64)
	if !isNumber || node[included] != nil || limit != math.Trunc(limit) || math.Abs(limit) > 1<<52 {
		return
	}
	w.changed = true
	delete(node, excluded)
	node[included] = limit + step
}

// definition is what a reference within the schema leads to.
func (w *geminiWords) definition(target string) (map[string]any, bool) {
	var definition map[string]any
	for _, folder := range []string{"$defs", "definitions"} {
		if name, ok := strings.CutPrefix(target, "#/"+folder+"/"); ok {
			definitions, _ := w.root[folder].(map[string]any)
			definition, _ = definitions[strings.NewReplacer("~1", "/", "~0", "~").Replace(name)].(map[string]any)
		}
	}
	return definition, definition != nil
}

// geminiStrip takes the keywords out that Gemini refuses in a function's parameters.
type geminiStrip struct {
	keepsNull bool // ["string","null"] stays
	lost      bool // one of them said something about the arguments
}

// saysNothing are keywords that say nothing about the arguments, or nothing that a
// model would do otherwise without them.
var saysNothing = []string{"$schema", "$id", "$defs", "definitions", "examples", "default", "readOnly", "writeOnly"}

func (g *geminiStrip) node(value any) bool {
	changed := false
	switch node := value.(type) {
	case map[string]any:
		if kinds, ok := node["type"].([]any); ok && !(g.keepsNull && len(kinds) == 2 && slices.Contains(kinds, any("null"))) {
			for _, kind := range kinds {
				if text, isString := kind.(string); isString && text != "null" {
					node["type"] = text
					changed = true
					g.lost = g.lost || len(kinds) > 1
					break
				}
			}
		}
		if enum, ok := node["enum"].([]any); ok {
			withoutNull := make([]any, 0, len(enum))
			for _, item := range enum {
				if item != nil {
					withoutNull = append(withoutNull, item)
				}
			}
			if len(withoutNull) != len(enum) {
				node["enum"] = withoutNull
				changed = true
			}
		}
		if node["type"] == "array" {
			if _, ok := node["items"]; !ok {
				// JSON Schema permits an omitted items field (any item). Vertex requires the
				// field to be present, and an empty schema preserves the same meaning.
				node["items"] = map[string]any{}
				changed = true
			}
		}
		for _, key := range []string{
			"$schema", "$id", "$defs", "definitions", "$ref", "propertyNames",
			"patternProperties", "additionalProperties", "unevaluatedProperties",
			"unevaluatedItems", "contains", "minContains", "maxContains", "dependencies",
			"dependentRequired", "dependentSchemas", "if", "then", "else",
			"not", "allOf", "contentEncoding", "contentMediaType", "examples",
			"default", "readOnly", "writeOnly", "const", "exclusiveMinimum",
			"exclusiveMaximum", "multipleOf", "minProperties", "maxProperties",
		} {
			if said, ok := node[key]; ok {
				delete(node, key)
				changed = true
				// A model adds no field that is not described, whether it may or not.
				closed, isBool := said.(bool)
				g.lost = g.lost || !slices.Contains(saysNothing, key) && !(isBool && (key == "additionalProperties" || !closed))
			}
		}
		// A properties map is keyed by user-defined argument names. Those names may
		// themselves be JSON Schema keywords (for example, "default"), so visit
		// only its schema values rather than treating the map as a schema.
		if properties, ok := node["properties"].(map[string]any); ok {
			for _, propertySchema := range properties {
				changed = g.node(propertySchema) || changed
			}
		}
		for _, key := range []string{"items", "anyOf", "oneOf"} {
			if child, ok := node[key]; ok {
				changed = g.node(child) || changed
			}
		}
	case []any:
		for _, child := range node {
			changed = g.node(child) || changed
		}
	}
	return changed
}
