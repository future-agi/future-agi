package gemini

import (
	"bytes"
	"encoding/json"
	"fmt"
	"strconv"
	"strings"
)

// rawParameters is the one parameter schema a declaration carries, as written,
// and whether it is JSON Schema (parametersJsonSchema) rather than a native
// Schema (parameters). Setting both, setting one twice, or a null
// parametersJsonSchema is an error.
func (fn geminiFuncDecl) rawParameters() (json.RawMessage, bool, error) {
	// ProtoJSON null leaves the optional Schema message unset. This does not
	// apply to parametersJsonSchema, whose value is JSON Schema itself.
	if bytes.Equal(fn.Parameters, []byte("null")) {
		fn.Parameters = nil
	}
	raw := fn.ParametersJSONSchema
	if fn.ProtoParametersJSONSchema != nil {
		if raw != nil {
			return nil, false, fmt.Errorf("duplicate parametersJsonSchema")
		}
		raw = fn.ProtoParametersJSONSchema
	}
	if raw == nil {
		return fn.Parameters, false, nil
	}
	if fn.Parameters != nil {
		return nil, false, fmt.Errorf("parameters and parametersJsonSchema are mutually exclusive")
	}
	if bytes.Equal(raw, []byte("null")) {
		return nil, false, fmt.Errorf("parametersJsonSchema cannot be null")
	}
	return raw, true, nil
}

func (fn geminiFuncDecl) canonicalParameters() (json.RawMessage, error) {
	raw, jsonSchema, err := fn.rawParameters()
	if err != nil {
		return nil, err
	}
	if jsonSchema {
		return raw, nil // Already JSON Schema; its property names and values are opaque.
	}
	if raw == nil {
		return nil, nil
	}
	var schema map[string]any
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	if err := dec.Decode(&schema); err != nil || schema == nil {
		return nil, fmt.Errorf("parameters must be a schema object")
	}
	out, err := canonicalSchema(schema)
	if err != nil {
		return nil, err
	}
	return json.Marshal(out)
}

// Convert only Schema fields, never user-defined property names, enum values
// or examples. An unconverted native constraint cannot be sent as an unknown
// JSON Schema annotation: a validator would silently ignore it.
func canonicalSchema(value any) (map[string]any, error) {
	schema, ok := value.(map[string]any)
	if !ok {
		return nil, fmt.Errorf("expected a native schema object")
	}
	out := make(map[string]any, len(schema))
	var nullable bool
	for key, v := range schema {
		switch key {
		case "any_of", "additional_properties", "min_items", "max_items", "min_length", "max_length", "min_properties", "max_properties":
			a, b, _ := strings.Cut(key, "_")
			key = a + strings.ToUpper(b[:1]) + b[1:]
		}
		if _, exists := out[key]; exists {
			return nil, fmt.Errorf("duplicate native schema field")
		}
		switch key {
		case "type":
			t, _ := v.(string)
			t = strings.ToLower(t)
			switch t {
			case "object", "array", "string", "integer", "number", "boolean", "null":
				v = t
			default:
				return nil, fmt.Errorf("unsupported native schema type")
			}
		case "nullable":
			nullable, ok = v.(bool)
			if !ok {
				return nil, fmt.Errorf("nullable must be boolean")
			}
			continue
		case "properties":
			props, ok := v.(map[string]any)
			if !ok {
				return nil, fmt.Errorf("properties must be an object")
			}
			for name, prop := range props {
				sub, err := canonicalSchema(prop)
				if err != nil {
					return nil, err
				}
				props[name] = sub
			}
		case "additionalProperties", "items":
			if _, boolean := v.(bool); key == "additionalProperties" && boolean {
				break
			}
			sub, err := canonicalSchema(v)
			if err != nil {
				return nil, err
			}
			v = sub
		case "anyOf":
			branches, ok := v.([]any)
			if !ok || len(branches) == 0 {
				return nil, fmt.Errorf("anyOf must be a nonempty schema array")
			}
			for i, branch := range branches {
				sub, err := canonicalSchema(branch)
				if err != nil {
					return nil, err
				}
				branches[i] = sub
			}
		case "minItems", "maxItems", "minLength", "maxLength", "minProperties", "maxProperties":
			// ProtoJSON encodes int64 limits as decimal strings.
			if text, ok := v.(string); ok {
				n, err := strconv.ParseInt(text, 10, 64)
				if err != nil || n < 0 {
					return nil, fmt.Errorf("invalid native schema limit")
				}
				v = n
			}
		case "example":
			key, v = "examples", []any{v}
		case "format":
			// Native numeric formats (for example int32) are not JSON
			// Schema assertions. Do not silently forward them as annotations.
			switch v {
			case "enum":
				if values, ok := schema["enum"].([]any); ok && len(values) > 0 {
					continue // the enum keyword enforces the values
				}
				return nil, fmt.Errorf("enum format needs enum values")
			case "date", "date-time", "time", "duration", "email", "hostname", "ipv4", "ipv6", "uri", "uuid":
			default:
				return nil, fmt.Errorf("unsupported native schema format")
			}
		case "title", "description", "enum", "required", "pattern", "minimum", "maximum", "default":
			// Same keyword and value in both dialects.
		default:
			return nil, fmt.Errorf("unsupported native schema field")
		}
		out[key] = v
	}
	if nullable {
		// Put all constraints (including enum or anyOf) in the non-null
		// branch. Adding null to type alone could still exclude it.
		return map[string]any{"anyOf": []any{out, map[string]any{"type": "null"}}}, nil
	}
	return out, nil
}
