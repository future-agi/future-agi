package gemini_test

import (
	"encoding/json"
	"reflect"
	"testing"

	gemini "github.com/futureagi/agentcc-gateway/internal/translation/gemini"
)

func TestCanonicalSchemaConvertsTypedEnumsAndRefusesInvalid(t *testing.T) {
	t.Run("integer enum strings converted to JSON integers", func(t *testing.T) {
		body := `{"contents":[{"role":"user","parts":[{"text":"hi"}]}],"tools":[{"functionDeclarations":[{"name":"pick","parameters":{"type":"OBJECT","properties":{"count":{"type":"INTEGER","enum":["7","42"]},"ratio":{"type":"NUMBER","enum":["1.5"]},"flag":{"type":"BOOLEAN","enum":["true","false"]}}}}]}]}`
		req, _, err := translator().RequestToCanonical([]byte(body))
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		var schema map[string]any
		if err := json.Unmarshal(req.Tools[0].Function.Parameters, &schema); err != nil {
			t.Fatalf("unmarshal parameters: %v", err)
		}
		props := schema["properties"].(map[string]any)
		countEnum := props["count"].(map[string]any)["enum"].([]any)
		if !reflect.DeepEqual(countEnum, []any{float64(7), float64(42)}) {
			t.Fatalf("integer enum = %#v, want [7 42]", countEnum)
		}
		ratioEnum := props["ratio"].(map[string]any)["enum"].([]any)
		if !reflect.DeepEqual(ratioEnum, []any{float64(1.5)}) {
			t.Fatalf("number enum = %#v, want [1.5]", ratioEnum)
		}
		flagEnum := props["flag"].(map[string]any)["enum"].([]any)
		if !reflect.DeepEqual(flagEnum, []any{true, false}) {
			t.Fatalf("boolean enum = %#v, want [true false]", flagEnum)
		}
	})

	t.Run("invalid integer enum value refused", func(t *testing.T) {
		body := `{"contents":[{"role":"user","parts":[{"text":"hi"}]}],"tools":[{"functionDeclarations":[{"name":"pick","parameters":{"type":"OBJECT","properties":{"count":{"type":"INTEGER","enum":["not-an-int"]}}}}]}]}`
		if _, _, err := translator().RequestToCanonical([]byte(body)); err == nil {
			t.Fatal("expected error for non-integer string in INTEGER enum")
		}
	})
}

func TestCanonicalSchemaTreatsNestedProtoJSONNullsAsUnset(t *testing.T) {
	body := `{"contents":[{"role":"user","parts":[{"text":"hi"}]}],"tools":[{"functionDeclarations":[{"name":"search","parameters":{"type":"OBJECT","description":null,"format":null,"nullable":null,"properties":{"q":{"type":"STRING","pattern":null,"min_length":null},"empty":null},"required":["q"]}}]}]}`
	req, _, err := translator().RequestToCanonical([]byte(body))
	if err != nil {
		t.Fatalf("unexpected error with nested ProtoJSON nulls: %v", err)
	}
	var schema map[string]any
	if err := json.Unmarshal(req.Tools[0].Function.Parameters, &schema); err != nil {
		t.Fatalf("unmarshal parameters: %v", err)
	}
	if _, hasDesc := schema["description"]; hasDesc {
		t.Fatalf("null description should be omitted: %#v", schema)
	}
	props := schema["properties"].(map[string]any)
	if _, hasEmpty := props["empty"]; hasEmpty {
		t.Fatalf("null property schema should be omitted: %#v", props)
	}
	q := props["q"].(map[string]any)
	if q["type"] != "string" {
		t.Fatalf("q.type = %v, want string", q["type"])
	}
	if _, hasPattern := q["pattern"]; hasPattern {
		t.Fatalf("null pattern should be omitted: %#v", q)
	}
}

func TestNativeInspectionAcceptsBooleanParametersJSONSchema(t *testing.T) {
	for _, literal := range []string{"true", "false"} {
		t.Run("parametersJsonSchema="+literal, func(t *testing.T) {
			body := `{"contents":[{"role":"user","parts":[{"text":"hi"}]}],"tools":[{"functionDeclarations":[{"name":"any_args","parametersJsonSchema":` + literal + `}]}]}`
			view, err := gemini.NativeInspectionRequest([]byte(body))
			if err != nil {
				t.Fatalf("expected boolean parametersJsonSchema=%s to be accepted, got: %v", literal, err)
			}
			if len(view.Tools) != 1 || string(view.Tools[0].Function.Parameters) != literal {
				t.Fatalf("tools = %+v, want parameters=%s", view.Tools, literal)
			}
		})
	}

	t.Run("native parameters rejects boolean", func(t *testing.T) {
		body := `{"contents":[{"role":"user","parts":[{"text":"hi"}]}],"tools":[{"functionDeclarations":[{"name":"bad","parameters":true}]}]}`
		if _, err := gemini.NativeInspectionRequest([]byte(body)); err == nil {
			t.Fatal("expected native parameters=true to be refused")
		}
	})
}
