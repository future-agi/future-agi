package mcp

import (
	"encoding/json"
	"fmt"
	"reflect"
)

// hookValidateArgs is step 8 of the tools/call chain (chain.go).
const hookValidateArgs = "validateArgs"

// validateArgs checks the call's arguments against the tool's input schema
// through Deps.Validator.
//
// Default: today's basic check (basicValidator). Refusal:
// invalid_arguments.
// Keep observeHook as its first statement.
func validateArgs(s *Server, cc *CallContext) *Denial {
	observeHook(cc, hookValidateArgs)
	if cc.legacy.tool == nil {
		return nil
	}
	return s.Deps().Validator.Validate(cc, cc.legacy.tool.Tool.InputSchema)
}

// basicValidator is today's check: required arguments and top-level types
// (ValidateArgsAgainstSchema, hook_validate.go).
type basicValidator struct{}

func (basicValidator) Validate(cc *CallContext, schema json.RawMessage) *Denial {
	if len(schema) == 0 {
		return nil
	}
	if errMsg := ValidateArgsAgainstSchema(schema, cc.legacy.arguments); errMsg != "" {
		return rpcDenial(ErrCodeInvalidParams, "invalid_arguments", errMsg)
	}
	return nil
}

// ValidateArgsAgainstSchema validates tool call arguments against a JSON Schema.
// Checks required fields and basic type validation.
func ValidateArgsAgainstSchema(schemaRaw json.RawMessage, args map[string]interface{}) string {
	var schema map[string]interface{}
	if err := json.Unmarshal(schemaRaw, &schema); err != nil {
		return ""
	}
	return validateSchemaValue(schema, args, "argument", 0)
}

const maxSchemaDepth = 16

func validateSchemaValue(schema map[string]interface{}, value interface{}, path string, depth int) string {
	if depth > maxSchemaDepth {
		return "schema validation depth exceeded"
	}
	if enum, ok := schema["enum"].([]interface{}); ok {
		matched := false
		for _, candidate := range enum {
			if equalJSONValue(candidate, value) {
				matched = true
				break
			}
		}
		if !matched {
			return fmt.Sprintf("%s: value is not in enum", path)
		}
	}

	if types, ok := schema["type"].([]interface{}); ok {
		matched := false
		for _, typ := range types {
			if t, ok := typ.(string); ok && matchesJSONType(value, t) {
				matched = true
				break
			}
		}
		if !matched && len(types) > 0 {
			return fmt.Sprintf("%s: expected type %s", path, formatJSONTypes(types))
		}
	} else if typ, ok := schema["type"].(string); ok && typ != "" && !matchesJSONType(value, typ) {
		return fmt.Sprintf("%s: expected type %q", path, typ)
	}

	// Required fields are independent of properties. A schema is allowed to
	// describe required keys without listing their property schemas, and those
	// keys still must be present.
	if req, ok := schema["required"].([]interface{}); ok {
		if obj, isObject := value.(map[string]interface{}); isObject {
			for _, item := range req {
				name, _ := item.(string)
				if name != "" {
					if _, exists := obj[name]; !exists {
						return fmt.Sprintf("missing required argument: %q", name)
					}
				}
			}
		}
	}

	if props, ok := schema["properties"].(map[string]interface{}); ok {
		obj, ok := value.(map[string]interface{})
		if !ok {
			return ""
		}
		for name, raw := range obj {
			child, ok := props[name].(map[string]interface{})
			if !ok {
				continue
			}
			childPath := path
			if path == "argument" {
				childPath = fmt.Sprintf("argument %q", name)
			} else {
				childPath = fmt.Sprintf("%s.%s", path, name)
			}
			if err := validateSchemaValue(child, raw, childPath, depth+1); err != "" {
				return err
			}
		}
	}
	if items, ok := schema["items"].(map[string]interface{}); ok {
		arr, ok := value.([]interface{})
		if !ok {
			return ""
		}
		for i, item := range arr {
			if err := validateSchemaValue(items, item, fmt.Sprintf("%s[%d]", path, i), depth+1); err != "" {
				return err
			}
		}
	}
	return ""
}

func formatJSONTypes(types []interface{}) string {
	encoded, err := json.Marshal(types)
	if err == nil {
		return string(encoded)
	}
	return fmt.Sprint(types)
}

// equalJSONValue compares decoded JSON values while treating all JSON number
// representations as the same numeric value (for example int(1) and 1.0).
func equalJSONValue(a, b interface{}) bool {
	if an, ok := jsonNumber(a); ok {
		bn, bok := jsonNumber(b)
		return bok && an == bn
	}
	if reflect.DeepEqual(a, b) {
		return true
	}
	switch av := a.(type) {
	case []interface{}:
		bv, ok := b.([]interface{})
		if !ok || len(av) != len(bv) {
			return false
		}
		for i := range av {
			if !equalJSONValue(av[i], bv[i]) {
				return false
			}
		}
		return true
	case map[string]interface{}:
		bv, ok := b.(map[string]interface{})
		if !ok || len(av) != len(bv) {
			return false
		}
		for k, v := range av {
			if !equalJSONValue(v, bv[k]) {
				return false
			}
		}
		return true
	}
	return false
}

func jsonNumber(v interface{}) (float64, bool) {
	switch n := v.(type) {
	case float64:
		return n, true
	case float32:
		return float64(n), true
	case int:
		return float64(n), true
	case int8:
		return float64(n), true
	case int16:
		return float64(n), true
	case int32:
		return float64(n), true
	case int64:
		return float64(n), true
	case uint:
		return float64(n), true
	case uint8:
		return float64(n), true
	case uint16:
		return float64(n), true
	case uint32:
		return float64(n), true
	case uint64:
		return float64(n), true
	default:
		return 0, false
	}
}

// matchesJSONType checks if a Go value matches a JSON Schema type.
func matchesJSONType(val interface{}, jsonType string) bool {
	switch jsonType {
	case "string":
		_, ok := val.(string)
		return ok
	case "number":
		_, ok := jsonNumber(val)
		return ok
	case "integer":
		n, ok := jsonNumber(val)
		return ok && n == float64(int64(n))
	case "boolean":
		_, ok := val.(bool)
		return ok
	case "array":
		_, ok := val.([]interface{})
		return ok
	case "object":
		_, ok := val.(map[string]interface{})
		return ok
	case "null":
		return val == nil
	}
	return true // Unknown type, allow
}
