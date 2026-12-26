package gemini

import (
	"bytes"
	"encoding/json"
)

// strictToolSchema never strips a constraint. Only schema-valued fields in the
// supported vocabulary are traversed; an unknown field is not safe to ignore.
func strictToolSchema(raw json.RawMessage) (json.RawMessage, bool) {
	var schema map[string]any
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var addedItems bool
	if dec.Decode(&schema) != nil || len(schema) == 0 || !prepareStrictSchema(schema, &addedItems) {
		return nil, false
	}
	if !addedItems {
		return raw, true
	}
	out, err := json.Marshal(schema)
	return out, err == nil
}

func prepareStrictSchema(value any, addedItems *bool) bool {
	node, ok := value.(map[string]any)
	if !ok {
		return false
	}
	for key, v := range node {
		switch key {
		case "type":
			if _, ok := v.(string); !ok {
				return false
			}
		case "enum":
			values, ok := v.([]any)
			if !ok {
				return false
			}
			for _, item := range values {
				if item == nil {
					return false
				}
			}
		case "properties":
			props, ok := v.(map[string]any)
			if !ok {
				return false
			}
			for _, prop := range props {
				if !prepareStrictSchema(prop, addedItems) {
					return false
				}
			}
		case "items":
			if !prepareStrictSchema(v, addedItems) {
				return false
			}
		case "additionalProperties":
			// OpenAI and Anthropic strict schemas always carry false here.
			if _, boolean := v.(bool); !boolean && !prepareStrictSchema(v, addedItems) {
				return false
			}
		case "anyOf", "prefixItems":
			branches, ok := v.([]any)
			if !ok {
				return false
			}
			for _, branch := range branches {
				if !prepareStrictSchema(branch, addedItems) {
					return false
				}
			}
		case "title", "description", "format", "required", "minimum", "maximum", "minItems", "maxItems":
			// These values are not subschemas.
		default:
			return false
		}
	}
	if node["type"] == "array" {
		if _, exists := node["items"]; !exists {
			node["items"] = map[string]any{}
			*addedItems = true
		}
	}
	return true
}
