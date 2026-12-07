package gemini

import (
	"bytes"
	"encoding/json"
	"fmt"
	"strings"
)

func (fn geminiFuncDecl) canonicalParameters() (json.RawMessage, error) {
	raw := fn.ParametersJSONSchema
	if fn.ProtoParametersJSONSchema != nil {
		if raw != nil {
			return nil, fmt.Errorf("duplicate parametersJsonSchema")
		}
		raw = fn.ProtoParametersJSONSchema
	}
	if raw != nil {
		if fn.Parameters != nil {
			return nil, fmt.Errorf("parameters and parametersJsonSchema are mutually exclusive")
		}
		if bytes.Equal(raw, []byte("null")) {
			return nil, fmt.Errorf("parametersJsonSchema cannot be null")
		}
		return raw, nil // Already JSON Schema; its property names and values are opaque.
	}
	if fn.Parameters == nil {
		return nil, nil
	}
	var schema map[string]any
	dec := json.NewDecoder(bytes.NewReader(fn.Parameters))
	dec.UseNumber()
	if err := dec.Decode(&schema); err != nil || schema == nil {
		return nil, fmt.Errorf("parameters must be a schema object")
	}
	canonicalizeSchemaTypes(schema)
	return json.Marshal(schema)
}

// Schema.type is a protobuf enum; lower its name only in schema positions.
// In particular, neither an argument named "type" nor an enum value is a type.
func canonicalizeSchemaTypes(schema map[string]any) {
	if kind, ok := schema["type"].(string); ok {
		schema["type"] = strings.ToLower(kind)
	}
	for _, key := range []string{"properties", "defs", "$defs"} {
		children, _ := schema[key].(map[string]any)
		for _, child := range children {
			if sub, ok := child.(map[string]any); ok {
				canonicalizeSchemaTypes(sub)
			}
		}
	}
	if items, ok := schema["items"].(map[string]any); ok {
		canonicalizeSchemaTypes(items)
	}
	if branches, ok := schema["anyOf"].([]any); ok {
		for _, branch := range branches {
			if sub, ok := branch.(map[string]any); ok {
				canonicalizeSchemaTypes(sub)
			}
		}
	}
}
