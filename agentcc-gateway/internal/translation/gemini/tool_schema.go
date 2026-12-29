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
		case "any_of", "additional_properties", "min_items", "max_items", "min_length", "max_length", "min_properties", "max_properties", "property_ordering":
			a, b, _ := strings.Cut(key, "_")
			key = a + strings.ToUpper(b[:1]) + b[1:]
		}
		// ProtoJSON encodes unset optional fields as explicit null. Skip them
		// (except inside default/example where null can be a literal value).
		if v == nil && key != "default" && key != "example" {
			continue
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
			converted := make(map[string]any, len(props))
			for name, prop := range props {
				if prop == nil {
					continue
				}
				sub, err := canonicalSchema(prop)
				if err != nil {
					return nil, err
				}
				converted[name] = sub
			}
			v = converted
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
			converted := make([]any, len(branches))
			for i, branch := range branches {
				sub, err := canonicalSchema(branch)
				if err != nil {
					return nil, err
				}
				converted[i] = sub
			}
			v = converted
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
	if err := canonicalizeTypedEnum(out); err != nil {
		return nil, err
	}
	if nullable {
		// Put all constraints (including enum or anyOf) in the non-null
		// branch. Adding null to type alone could still exclude it.
		return map[string]any{"anyOf": []any{out, map[string]any{"type": "null"}}}, nil
	}
	return out, nil
}

// canonicalizeTypedEnum converts Gemini's string-encoded native enum values
// to the JSON Schema type declared by out["type"]. Gemini's Schema.enum is
// always []string in protobuf, so an INTEGER enum like ["7"] must become [7]
// (or be refused if it cannot parse as the declared type) rather than being
// forwarded as strings to a strict JSON Schema validator.
func canonicalizeTypedEnum(out map[string]any) error {
	rawEnum, exists := out["enum"]
	if !exists {
		return nil
	}
	values, ok := rawEnum.([]any)
	if !ok {
		return fmt.Errorf("enum must be an array")
	}
	schemaType, _ := out["type"].(string)
	if schemaType == "" || schemaType == "string" {
		return nil
	}
	converted := make([]any, len(values))
	for i, item := range values {
		switch schemaType {
		case "integer":
			switch val := item.(type) {
			case string:
				n, err := strconv.ParseInt(val, 10, 64)
				if err != nil {
					return fmt.Errorf("invalid integer enum value")
				}
				converted[i] = n
			case json.Number:
				n, err := strconv.ParseInt(val.String(), 10, 64)
				if err != nil {
					return fmt.Errorf("invalid integer enum value")
				}
				converted[i] = n
			default:
				return fmt.Errorf("invalid integer enum value")
			}
		case "number":
			switch val := item.(type) {
			case string:
				f, err := strconv.ParseFloat(val, 64)
				if err != nil {
					return fmt.Errorf("invalid number enum value")
				}
				converted[i] = f
			case json.Number:
				f, err := strconv.ParseFloat(val.String(), 64)
				if err != nil {
					return fmt.Errorf("invalid number enum value")
				}
				converted[i] = f
			default:
				return fmt.Errorf("invalid number enum value")
			}
		case "boolean":
			switch val := item.(type) {
			case string:
				b, err := strconv.ParseBool(val)
				if err != nil {
					return fmt.Errorf("invalid boolean enum value")
				}
				converted[i] = b
			case bool:
				converted[i] = val
			default:
				return fmt.Errorf("invalid boolean enum value")
			}
		default:
			converted[i] = item
		}
	}
	out["enum"] = converted
	return nil
}
