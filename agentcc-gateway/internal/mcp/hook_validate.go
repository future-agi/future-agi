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
			if reflect.DeepEqual(candidate, value) {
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
			return fmt.Sprintf("%s: expected type %q", path, types[0])
		}
	} else if typ, ok := schema["type"].(string); ok && typ != "" && !matchesJSONType(value, typ) {
		return fmt.Sprintf("%s: expected type %q", path, typ)
	}
	if props, ok := schema["properties"].(map[string]interface{}); ok {
		obj, ok := value.(map[string]interface{})
		if !ok {
			return ""
		}
		if req, ok := schema["required"].([]interface{}); ok {
			for _, item := range req {
				name, _ := item.(string)
				if name != "" {
					if _, exists := obj[name]; !exists {
						return fmt.Sprintf("%s.%s: missing required argument", path, name)
					}
				}
			}
		}
		for name, raw := range obj {
			child, ok := props[name].(map[string]interface{})
			if !ok {
				continue
			}
			if err := validateSchemaValue(child, raw, path+"."+name, depth+1); err != "" {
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

// matchesJSONType checks if a Go value matches a JSON Schema type.
func matchesJSONType(val interface{}, jsonType string) bool {
	switch jsonType {
	case "string":
		_, ok := val.(string)
		return ok
	case "number":
		switch val.(type) {
		case float64, int, int64, float32:
			return true
		}
		return false
	case "integer":
		switch v := val.(type) {
		case float64:
			return v == float64(int64(v))
		case int, int64:
			return true
		}
		return false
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
