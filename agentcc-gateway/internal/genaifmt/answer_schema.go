package genaifmt

import (
	"encoding/json"
	"slices"
	"strconv"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// AnswerJSONSchema writes a schema in Gemini's own dialect (responseSchema) as
// JSON Schema: type names in lower case, nullable as a choice with null,
// propertyOrdering as the order of the properties, limits as numbers. Models
// write an answer in the order of its schema, so the order is kept. A schema
// that is JSON Schema already comes back byte for byte.
func AnswerJSONSchema(raw json.RawMessage) json.RawMessage {
	if schema := models.ReadSchema(raw); schema != nil && jsonSchema(schema) {
		return schema.JSON()
	}
	return raw
}

// jsonSchema converts one schema in its place and reports whether it changed.
func jsonSchema(schema *models.Value) (changed bool) {
	var kind string
	var nullable bool
	var order []string
	kept := schema.Fields[:0]
	for _, field := range schema.Fields {
		name, value := field.Name, field.Value
		switch name {
		case "any_of", "additional_properties", "min_items", "max_items", "min_length", "max_length", "min_properties", "max_properties", "property_ordering":
			head, tail, _ := strings.Cut(name, "_")
			name, changed = head+strings.ToUpper(tail[:1])+tail[1:], true
		}
		if value.IsNull() && name != "default" && name != "example" && name != "const" {
			changed = true // an unset field, written out
			continue
		}
		switch name {
		case "type":
			if native, isText := value.Text(); isText {
				if native == "TYPE_UNSPECIFIED" {
					changed = true
					continue
				}
				kind = strings.ToLower(native)
				if kind != native {
					value, changed = models.TextValue(kind), true
				}
			}
		case "nullable":
			if json.Unmarshal(value.JSON(), &nullable) == nil {
				changed = true
				continue
			}
		case "propertyOrdering":
			if names, isList := value.Texts(); isList {
				order, changed = names, true
				continue
			}
		case "properties":
			for _, property := range value.Fields {
				changed = jsonSchema(property.Value) || changed
			}
		case "items", "additionalProperties":
			changed = jsonSchema(value) || changed
		case "anyOf":
			for _, branch := range value.List {
				changed = jsonSchema(branch) || changed
			}
		case "minItems", "maxItems", "minLength", "maxLength", "minProperties", "maxProperties":
			// ProtoJSON writes 64-bit limits as text.
			if limit, isText := value.Text(); isText {
				if n, err := strconv.ParseInt(limit, 10, 64); err == nil {
					value, changed = models.RawValue(strconv.FormatInt(n, 10)), true
				}
			}
		case "example":
			name, value, changed = "examples", models.ListValue(value), true
		case "format":
			if format, _ := value.Text(); format == "enum" {
				changed = true // says only that enum follows
				continue
			}
		}
		kept = append(kept, models.Member{Name: name, Value: value})
	}
	schema.Fields = kept
	for _, field := range kept {
		switch field.Name {
		case "enum":
			changed = typeEnum(field.Value, kind) || changed
		case "properties":
			sortProperties(field.Value.Fields, order)
		}
	}
	if nullable {
		inner := *schema
		*schema = *models.ObjectValue(models.Member{Name: "anyOf", Value: models.ListValue(&inner,
			models.ObjectValue(models.Member{Name: "type", Value: models.TextValue("null")}))})
	}
	return changed
}

// sortProperties puts the properties that order names first, in that order.
func sortProperties(properties []models.Member, order []string) {
	place := make(map[string]int, len(order))
	for i, name := range order {
		place[name] = i - len(order)
	}
	slices.SortStableFunc(properties, func(a, b models.Member) int { return place[a.Name] - place[b.Name] })
}

// typeEnum turns the values of an enum, which Gemini always writes as text,
// into values of the schema's own type.
func typeEnum(enum *models.Value, kind string) bool {
	values, isTexts := enum.Texts()
	if !isTexts || kind != "integer" && kind != "number" && kind != "boolean" {
		return false
	}
	typed := make([]*models.Value, len(values))
	for i, value := range values {
		var parsed any
		if json.Unmarshal([]byte(value), &parsed) != nil {
			return false
		}
		_, isBool := parsed.(bool)
		_, isNumber := parsed.(float64)
		if (kind == "boolean") != isBool || (kind != "boolean") != isNumber {
			return false
		}
		typed[i] = models.RawValue(strings.TrimSpace(value))
	}
	enum.List = typed
	return true
}

// FitsResponseSchema reports whether responseSchema can hold the schema as it
// is. That field takes only the fields of Gemini's Schema message, and answers
// 400 to any other one, additionalProperties and $ref included; everything else
// goes into responseJsonSchema. A schema that is not read stays where it always
// went.
func FitsResponseSchema(raw json.RawMessage) bool {
	schema := models.ReadSchema(raw)
	return schema == nil || fits(schema)
}

func fits(schema *models.Value) bool {
	if !schema.IsObject() {
		return false
	}
	var kind string
	var properties, items bool
	for _, field := range schema.Fields {
		value := field.Value
		switch field.Name {
		case "type":
			native, isText := value.Text()
			if !isText {
				return false
			}
			kind = strings.ToLower(native)
		case "properties":
			if !value.IsObject() || slices.ContainsFunc(value.Fields, func(child models.Member) bool { return !fits(child.Value) }) {
				return false
			}
			properties = len(value.Fields) > 0
		case "items":
			items = true
			if !fits(value) {
				return false
			}
		case "anyOf":
			if !value.IsList() || slices.ContainsFunc(value.List, func(branch *models.Value) bool { return !fits(branch) }) {
				return false
			}
		case "enum":
			if _, isTexts := value.Texts(); !isTexts {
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
