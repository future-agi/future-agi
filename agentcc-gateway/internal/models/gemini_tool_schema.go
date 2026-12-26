package models

import (
	"bytes"
	"cmp"
	"encoding/json"
	"maps"
	"math"
	"net/url"
	"reflect"
	"slices"
	"strings"
	"sync"
)

// GeminiToolSchema is the parameters of a function as they are sent to Gemini in
// parametersJsonSchema, and whether something of them is missing there. Gemini
// refuses many a keyword of JSON Schema, and the gateway takes them out. What they say
// is said in other words first, where Gemini has them: a const is an enum of one, a
// limit that is excluded is the next whole number, and null stays among the types. A
// reference stays one, and what it leads to goes along once, in $defs. before is the
// form in which such a schema went out before that.
//
// Google lists $ref and $defs among what it takes and recommends them for what is
// repeated; a schema that is written out can have 15 levels only:
// https://docs.cloud.google.com/vertex-ai/generative-ai/docs/multimodal/function-calling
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

// ToolWords keeps what GeminiToolSchema made of the functions of one request, by where the
// client's schema stands in memory. The copies of the request that attempts are made from
// share it.
type ToolWords struct {
	mu   sync.Mutex
	made map[*byte]geminiForms
}

type geminiForms struct {
	of           int // the length of the client's schema
	plain, sent  json.RawMessage
	lost, misses bool
}

// GeminiTool is GeminiToolSchema for a function of the request, in the form that it has.
func (r *ChatCompletionRequest) GeminiTool(raw json.RawMessage) (sent json.RawMessage, missing bool) {
	forms := r.geminiForms(raw)
	if r.ToolsAsBefore {
		return forms.plain, forms.lost
	}
	return forms.sent, forms.misses
}

// SaysMoreToGemini reports whether a function goes out with more than before.
func (r *ChatCompletionRequest) SaysMoreToGemini(raw json.RawMessage) bool {
	forms := r.geminiForms(raw)
	return !bytes.Equal(forms.plain, forms.sent)
}

func (r *ChatCompletionRequest) geminiForms(raw json.RawMessage) geminiForms {
	work := func() geminiForms {
		forms := geminiForms{of: len(raw)}
		forms.plain, forms.lost = GeminiToolSchema(raw, true)
		forms.sent, forms.misses = forms.plain, forms.lost
		if forms.lost {
			forms.sent, forms.misses = GeminiToolSchema(raw, false)
		}
		return forms
	}
	if r.ToolWords == nil || len(raw) == 0 {
		return work()
	}
	r.ToolWords.mu.Lock()
	defer r.ToolWords.mu.Unlock()
	forms, known := r.ToolWords.made[&raw[0]]
	if known && forms.of == len(raw) {
		return forms
	}
	if r.ToolWords.made == nil {
		r.ToolWords.made = map[*byte]geminiForms{}
	}
	forms = work()
	r.ToolWords.made[&raw[0]] = forms
	return forms
}

// WithGeminiToolSchemas is req with the parameters of its functions as Gemini is sent
// them, where the gateway says something in other words and that is longer than what the
// client wrote.
func WithGeminiToolSchemas(req *ChatCompletionRequest) *ChatCompletionRequest {
	if req.ToolsAsBefore {
		return req
	}
	var longer *ChatCompletionRequest
	for i, t := range req.Tools {
		raw := t.Function.Parameters
		sent, _ := req.GeminiTool(raw)
		if len(sent) <= len(raw) || !req.SaysMoreToGemini(raw) {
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
// replace.
func saidOtherwise(raw json.RawMessage) (sent json.RawMessage, lost, ok bool) {
	var root map[string]any
	if json.Unmarshal(raw, &root) != nil || root == nil {
		return nil, false, false
	}
	words := &geminiWords{root: root, defs: map[string]any{}}
	schema, isSchema := words.node(words.withoutRootReference()).(map[string]any)
	if !isSchema || !words.changed {
		return nil, false, false
	}
	strip := geminiStrip{fuller: true, lost: words.lost}
	strip.node(schema)
	for _, definition := range words.defs {
		strip.node(definition)
	}
	if len(words.defs) > 0 {
		schema["$defs"] = words.defs
	}
	out, err := json.Marshal(schema)
	return out, strip.lost, err == nil
}

type geminiWords struct {
	root    map[string]any
	defs    map[string]any // what a reference leads to, by its name
	changed bool
	lost    bool // a reference was taken out
}

// maxRootSteps is how many references, or an allOf of one, are followed at the root. The
// makers of schemas write one or two there, and each step copies what the last one had.
const maxRootSteps = 8

// withoutRootReference is the schema with what it refers to as a whole in its place:
// Gemini wants an object with the parameters there.
func (w *geminiWords) withoutRootReference() map[string]any {
	node := w.root
	for range maxRootSteps {
		target, _ := node["$ref"].(string)
		if definition, found := w.definition(target); found {
			node = w.beside(definition, node, "$ref")
		} else if one := allOfOne(node); one != nil && one["$ref"] != nil {
			node = w.beside(one, node, "allOf")
		} else {
			return node
		}
		w.changed = true
	}
	node = maps.Clone(node)
	delete(node, "$ref")
	w.lost = true
	return node
}

// allOfOne is the schema of an allOf that has one, as Pydantic writes it, or nil.
func allOfOne(node map[string]any) map[string]any {
	all, _ := node["allOf"].([]any)
	if len(all) != 1 {
		return nil
	}
	one, _ := all[0].(map[string]any)
	return one
}

// beside is schema and what node says besides key, both in one: the arguments of both, and
// what either of them requires. Where they say two things of one, node's is taken, and
// something is lost.
func (w *geminiWords) beside(schema, node map[string]any, key string) map[string]any {
	merged := maps.Clone(schema)
	for name, said := range node {
		if name == key {
			continue
		}
		other, both := merged[name]
		switch {
		case !both || name == "title" || name == "description" || slices.Contains(saysNothing, name):
		case name == "properties":
			arguments, _ := other.(map[string]any)
			own, isMap := said.(map[string]any)
			for argument := range own {
				if _, twice := arguments[argument]; twice {
					w.lost = true
				}
			}
			if isMap && arguments != nil {
				said = joined(arguments, own)
			}
		case name == "required":
			first, _ := other.([]any)
			if second, isList := said.([]any); isList {
				said = eachOnce(slices.Concat(first, second))
			}
		case !reflect.DeepEqual(other, said):
			w.lost = true
		}
		merged[name] = said
	}
	return merged
}

// eachOnce is names without those that stand there before.
func eachOnce(names []any) []any {
	known := make(map[string]bool, len(names))
	return slices.DeleteFunc(names, func(name any) bool {
		text, isText := name.(string)
		if !isText {
			return false
		}
		twice := known[text]
		known[text] = true
		return twice
	})
}

func joined(one, two map[string]any) map[string]any {
	both := maps.Clone(one)
	maps.Copy(both, two)
	return both
}

// node is a schema in Gemini's words.
func (w *geminiWords) node(value any) any {
	node, ok := value.(map[string]any)
	if !ok {
		return value
	}
	node = maps.Clone(node)
	if one := allOfOne(node); one != nil {
		w.changed = true
		node = w.beside(one, node, "allOf")
	}
	reference := w.reference(node)
	if only, isText := node["const"].(string); isText && node["enum"] == nil {
		w.changed = true
		delete(node, "const")
		node["enum"] = []any{only}
		if node["type"] == nil {
			node["type"] = "string"
		}
	}
	kinds, _ := node["type"].([]any)
	orNull := len(kinds) == 2 && slices.Contains(kinds, any("null"))
	if orNull {
		w.changed = true // geminiStrip keeps it as it is
	}
	if node["type"] == "integer" || orNull && slices.Contains(kinds, any("integer")) {
		w.nextWhole(node, "exclusiveMinimum", "minimum", 1)
		w.nextWhole(node, "exclusiveMaximum", "maximum", -1)
	}
	if properties, isMap := node["properties"].(map[string]any); isMap {
		properties = maps.Clone(properties)
		for name, property := range properties {
			properties[name] = w.node(property)
		}
		node["properties"] = properties
	}
	for _, key := range []string{"items", "anyOf", "oneOf", "prefixItems"} {
		switch child := node[key].(type) {
		case map[string]any:
			node[key] = w.node(child)
		case []any:
			child = slices.Clone(child)
			for i := range child {
				child[i] = w.node(child[i])
			}
			node[key] = child
		}
	}
	if reference == nil {
		return node
	}
	if len(node) == 0 {
		return reference
	}
	node["anyOf"] = []any{reference} // nothing may stand beside a reference
	return node
}

// reference takes the reference out of node, which is a clone, and is a schema with
// nothing else in it. It is nil where there is none, or none that Gemini takes: it has
// to lead to a definition of the schema.
func (w *geminiWords) reference(node map[string]any) map[string]any {
	said, there := node["$ref"]
	if !there {
		return nil
	}
	delete(node, "$ref")
	target, _ := said.(string)
	definition, found := w.definition(target)
	if !found || node["anyOf"] != nil {
		w.lost = true
		return nil
	}
	w.changed = true
	for _, key := range saysNothing {
		delete(node, key)
	}
	name := definitionName(target[strings.LastIndex(target, "/")+1:])
	if _, known := w.defs[name]; !known {
		w.defs[name] = nil // it can lead back to itself
		w.defs[name] = w.node(definition)
	}
	return map[string]any{"$ref": "#/$defs/" + strings.NewReplacer("~", "~0", "/", "~1").Replace(name)}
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

// definition is what a reference leads to. One name in both folders has no place in the
// one that Gemini has.
func (w *geminiWords) definition(target string) (map[string]any, bool) {
	for folder, other := range map[string]string{"$defs": "definitions", "definitions": "$defs"} {
		name, here := strings.CutPrefix(target, "#/"+folder+"/")
		if !here || strings.Contains(name, "/") {
			continue
		}
		definitions, _ := w.root[folder].(map[string]any)
		others, _ := w.root[other].(map[string]any)
		definition, _ := definitions[definitionName(name)].(map[string]any)
		return definition, definition != nil && others[definitionName(name)] == nil
	}
	return nil, false
}

// definitionName is a name as it stands in the schema, for one in a reference.
func definitionName(name string) string {
	if plain, err := url.PathUnescape(name); err == nil {
		name = plain
	}
	return strings.NewReplacer("~1", "/", "~0", "~").Replace(name)
}

// geminiStrip takes the keywords out that Gemini refuses in a function's parameters.
type geminiStrip struct {
	fuller bool // after geminiWords: ["string","null"] and the references stay
	lost   bool // one of them said something about the arguments
}

// saysNothing are keywords that say nothing about the arguments, or nothing that a
// model would do otherwise without them.
var saysNothing = []string{"$schema", "$id", "$defs", "definitions", "examples", "default", "readOnly", "writeOnly"}

func (g *geminiStrip) node(value any) bool {
	changed := false
	switch node := value.(type) {
	case map[string]any:
		if kinds, ok := node["type"].([]any); ok && !(g.fuller && len(kinds) == 2 && slices.Contains(kinds, any("null"))) {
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
		kinds, _ := node["type"].([]any)
		if node["type"] == "array" || g.fuller && slices.Contains(kinds, any("array")) {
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
			if said, ok := node[key]; ok && !(key == "$ref" && g.fuller) {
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
		if places, ok := node["prefixItems"].([]any); ok && !g.fuller {
			// They always went out as they are, and what Gemini does not take there is lost.
			g.lost = g.lost || slices.ContainsFunc(places, saysMore)
		}
		for _, key := range []string{"items", "anyOf", "oneOf", "prefixItems"} {
			if child, ok := node[key]; ok && (key != "prefixItems" || g.fuller) {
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

// saysMore reports whether a schema has a keyword that Gemini refuses and that says
// something. It leaves the schema as it is.
func saysMore(schema any) bool {
	written, err := json.Marshal(schema)
	if err != nil {
		return false
	}
	_, lost := withoutUnknownWords(written)
	return lost
}
