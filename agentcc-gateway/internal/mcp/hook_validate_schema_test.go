package mcp

import (
	"encoding/json"
	"testing"
)

func TestValidateArgsAgainstSchemaRequiredWithoutProperties(t *testing.T) {
	schema := json.RawMessage(`{"type":"object","required":["token"]}`)
	if got := ValidateArgsAgainstSchema(schema, map[string]interface{}{}); got != `missing required argument: "token"` {
		t.Fatalf("missing required error = %q", got)
	}
}

func TestValidateArgsAgainstSchemaUnionNullableAndNumericEnum(t *testing.T) {
	schema := json.RawMessage(`{"type":"object","properties":{"value":{"type":["string","null"]},"mode":{"enum":[1]}}}`)
	for name, args := range map[string]map[string]interface{}{
		"null":   {"value": nil, "mode": 1.0},
		"string": {"value": "ok", "mode": 1},
	} {
		t.Run(name, func(t *testing.T) {
			if got := ValidateArgsAgainstSchema(schema, args); got != "" {
				t.Fatalf("validation error = %q", got)
			}
		})
	}
	bad := map[string]interface{}{"value": true, "mode": 1.0}
	if got := ValidateArgsAgainstSchema(schema, bad); got != `argument "value": expected type ["string","null"]` {
		t.Fatalf("union type error = %q", got)
	}
}

func TestValidateArgsAgainstSchemaNestedErrorFormat(t *testing.T) {
	schema := json.RawMessage(`{"type":"object","properties":{"config":{"type":"object","properties":{"count":{"type":"integer"}}}}}`)
	args := map[string]interface{}{"config": map[string]interface{}{"count": "nope"}}
	if got := ValidateArgsAgainstSchema(schema, args); got != `argument "config".count: expected type "integer"` {
		t.Fatalf("nested type error = %q", got)
	}
}
