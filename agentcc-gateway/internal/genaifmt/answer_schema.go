package genaifmt

import (
	"bytes"
	"encoding/json"
	"slices"
	"strconv"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// maxSchemaDepth is how deep a schema is read. Gemini takes 32 nested objects;
// a deeper one is handed on as it is and left to the provider.
const maxSchemaDepth = 100

// AnswerJSONSchema writes a schema in Gemini's own dialect (responseSchema) as
// JSON Schema: type names in lower case, nullable as a choice with null,
// propertyOrdering as the order of the properties, limits as numbers. Models
// write an answer in the order of its schema, so the order is kept. A schema
// that is JSON Schema already comes back byte for byte.
func AnswerJSONSchema(raw json.RawMessage) json.RawMessage {
	if out, changed, ok := jsonSchema(raw, 0); ok && changed {
		return out
	}
	return raw
}

func isNull(raw json.RawMessage) bool { return string(bytes.TrimSpace(raw)) == "null" }

func text(raw json.RawMessage) (string, bool) {
	var s string
	err := json.Unmarshal(raw, &s)
	return s, err == nil && !isNull(raw)
}

// jsonSchema converts one schema. ok is false for one that is nested too deep.
func jsonSchema(raw json.RawMessage, depth int) (out json.RawMessage, changed, ok bool) {
	if depth > maxSchemaDepth {
		return nil, false, false
	}
	fields, isObject := models.ObjectMembers(raw)
	if !isObject { // true, false or something that is no schema
		return raw, false, true
	}
	var kind string
	var nullable bool
	var order []string
	kept := fields[:0:0]
	for _, field := range fields {
		name, value := field.Name, field.Value
		switch name {
		case "any_of", "additional_properties", "min_items", "max_items", "min_length", "max_length", "min_properties", "max_properties", "property_ordering":
			head, tail, _ := strings.Cut(name, "_")
			name, changed = head+strings.ToUpper(tail[:1])+tail[1:], true
		}
		if isNull(value) && name != "default" && name != "example" && name != "const" {
			changed = true // an unset field, written out
			continue
		}
		switch name {
		case "type":
			if native, isText := text(value); isText {
				if native == "TYPE_UNSPECIFIED" {
					changed = true
					continue
				}
				kind = strings.ToLower(native)
				if kind != native {
					value, changed = json.RawMessage(strconv.Quote(kind)), true
				}
			}
		case "nullable":
			if json.Unmarshal(value, &nullable) == nil {
				changed = true
				continue
			}
		case "propertyOrdering":
			if json.Unmarshal(value, &order) == nil {
				changed = true
				continue
			}
		case "properties":
			children, isMap := models.ObjectMembers(value)
			if !isMap {
				break
			}
			inside := false
			for i, child := range children {
				sub, subChanged, subOK := jsonSchema(child.Value, depth+1)
				if !subOK {
					return nil, false, false
				}
				children[i].Value, inside = sub, inside || subChanged
			}
			if inside {
				value, changed = models.JoinMembers(children), true
			}
		case "items", "additionalProperties":
			sub, subChanged, subOK := jsonSchema(value, depth+1)
			if !subOK {
				return nil, false, false
			}
			value, changed = sub, changed || subChanged
		case "anyOf":
			var branches []json.RawMessage
			if json.Unmarshal(value, &branches) != nil {
				break
			}
			inside := false
			for i, branch := range branches {
				sub, subChanged, subOK := jsonSchema(branch, depth+1)
				if !subOK {
					return nil, false, false
				}
				branches[i], inside = sub, inside || subChanged
			}
			if inside {
				value, _ = json.Marshal(branches)
				changed = true
			}
		case "minItems", "maxItems", "minLength", "maxLength", "minProperties", "maxProperties":
			// ProtoJSON writes 64-bit limits as text.
			if limit, isText := text(value); isText {
				if n, err := strconv.ParseInt(limit, 10, 64); err == nil {
					value, changed = json.RawMessage(strconv.FormatInt(n, 10)), true
				}
			}
		case "example":
			name, value, changed = "examples", slices.Concat([]byte("["), value, []byte("]")), true
		case "format":
			if format, _ := text(value); format == "enum" {
				changed = true // says only that enum follows
				continue
			}
		}
		kept = append(kept, models.Member{Name: name, Value: value})
	}
	for i := range kept {
		switch kept[i].Name {
		case "enum":
			if values, typed := typedEnum(kept[i].Value, kind); typed {
				kept[i].Value, changed = values, true
			}
		case "properties":
			if children, isMap := models.ObjectMembers(kept[i].Value); isMap && len(order) > 0 {
				kept[i].Value = models.JoinMembers(ordered(children, order))
			}
		}
	}
	if !changed {
		return raw, false, true
	}
	if nullable {
		return slices.Concat([]byte(`{"anyOf":[`), models.JoinMembers(kept), []byte(`,{"type":"null"}]}`)), true, true
	}
	return models.JoinMembers(kept), true, true
}

// ordered puts the properties that order names first, in that order.
func ordered(properties []models.Member, order []string) []models.Member {
	place := make(map[string]int, len(order))
	for i, name := range order {
		place[name] = i - len(order)
	}
	slices.SortStableFunc(properties, func(a, b models.Member) int { return place[a.Name] - place[b.Name] })
	return properties
}

// typedEnum turns the values of an enum, which Gemini always writes as text,
// into values of the schema's own type.
func typedEnum(raw json.RawMessage, kind string) (json.RawMessage, bool) {
	var values []string
	if (kind != "integer" && kind != "number" && kind != "boolean") || json.Unmarshal(raw, &values) != nil {
		return nil, false
	}
	typed := make([]json.RawMessage, len(values))
	for i, value := range values {
		var parsed any
		if json.Unmarshal([]byte(value), &parsed) != nil {
			return nil, false
		}
		_, isBool := parsed.(bool)
		_, isNumber := parsed.(float64)
		if (kind == "boolean") != isBool || (kind != "boolean") != isNumber {
			return nil, false
		}
		typed[i] = json.RawMessage(value)
	}
	out, err := json.Marshal(typed)
	return out, err == nil
}

// FitsResponseSchema reports whether responseSchema can hold the schema as it
// is. That field takes only the fields of Gemini's Schema message, and answers
// 400 to any other one, additionalProperties and $ref included; everything else
// goes into responseJsonSchema.
func FitsResponseSchema(raw json.RawMessage) bool { return fits(raw, 0) }

func fits(raw json.RawMessage, depth int) bool {
	fields, ok := models.ObjectMembers(raw)
	if !ok || depth > maxSchemaDepth {
		return false
	}
	var kind string
	var properties, items bool
	for _, field := range fields {
		switch field.Name {
		case "type":
			native, isText := text(field.Value)
			if !isText {
				return false
			}
			kind = strings.ToLower(native)
		case "properties":
			children, isMap := models.ObjectMembers(field.Value)
			if !isMap {
				return false
			}
			for _, child := range children {
				if !fits(child.Value, depth+1) {
					return false
				}
			}
			properties = len(children) > 0
		case "items":
			items = true
			if !fits(field.Value, depth+1) {
				return false
			}
		case "anyOf":
			var branches []json.RawMessage
			if json.Unmarshal(field.Value, &branches) != nil {
				return false
			}
			for _, branch := range branches {
				if !fits(branch, depth+1) {
					return false
				}
			}
		case "enum":
			var values []*string
			if json.Unmarshal(field.Value, &values) != nil || slices.Contains(values, nil) {
				return false
			}
		case "title", "description", "format", "nullable", "required", "propertyOrdering", "pattern", "default", "example",
			"minimum", "maximum", "minItems", "maxItems", "minLength", "maxLength", "minProperties", "maxProperties":
		default:
			return false
		}
	}
	// An object without properties and a list without items are refused there.
	return (kind != "object" || properties) && (kind != "array" || items)
}
