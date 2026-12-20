package gemini_test

import (
	"encoding/json"
	"reflect"
	"strings"
	"testing"
)

func TestNativeToolPolicySubsets(t *testing.T) {
	for _, mode := range []string{"ANY", "AUTO", "MODE_UNSPECIFIED", ""} {
		for _, names := range [][]string{{"first", "second"}, {"first"}} {
			t.Run(mode+"/"+names[len(names)-1], func(t *testing.T) {
				input := map[string]any{
					"contents":   []any{map[string]any{"role": "user", "parts": []any{map[string]string{"text": "synthetic"}}}},
					"tools":      []any{map[string]any{"functionDeclarations": []any{map[string]string{"name": "first"}, map[string]string{"name": "second"}, map[string]string{"name": "excluded"}}}},
					"toolConfig": map[string]any{"functionCallingConfig": map[string]any{"mode": mode, "allowedFunctionNames": names}},
				}
				req, drops, err := translator().RequestToCanonical(mustMarshal(t, input))
				if err != nil {
					t.Fatal(err)
				}
				if len(drops) != 0 {
					t.Fatalf("subset must not be dropped: %v", drops)
				}
				var choice struct {
					Type    string `json:"type"`
					Allowed struct {
						Mode  string `json:"mode"`
						Tools []struct {
							Type string `json:"type"`
							Name string `json:"name"`
						} `json:"tools"`
					} `json:"allowed_tools"`
				}
				if err := json.Unmarshal(req.ToolChoice, &choice); err != nil {
					t.Fatalf("restricted subset became unrestricted choice %s: %v", req.ToolChoice, err)
				}
				wantMode := "auto"
				if mode == "ANY" {
					wantMode = "required"
				}
				if choice.Type != "allowed_tools" || choice.Allowed.Mode != wantMode {
					t.Errorf("choice=%s; want restricted %s", req.ToolChoice, wantMode)
				}
				var got []string
				for _, tool := range choice.Allowed.Tools {
					if tool.Type != "function" {
						t.Errorf("unexpected tool type %q", tool.Type)
					}
					got = append(got, tool.Name)
				}
				if !reflect.DeepEqual(got, names) {
					t.Errorf("allowed names=%v want %v", got, names)
				}
				if len(req.Tools) != 3 {
					t.Errorf("declarations lost during canonicalization: %v", req.Tools)
				}
			})
		}
	}
}

// VALIDATED reads as auto with every function strict; AUTO leaves strict unset.
func TestNativeToolPolicyValidatedMode(t *testing.T) {
	for _, tc := range []struct {
		name, config, wantChoice string
		wantStrict               bool
	}{
		{"validated", `{"mode":"VALIDATED"}`, `"auto"`, true},
		{"validated-subset", `{"mode":"VALIDATED","allowedFunctionNames":["first"]}`,
			`{"allowed_tools":{"mode":"auto","tools":[{"name":"first","type":"function"}]},"type":"allowed_tools"}`, true},
		{"auto", `{"mode":"AUTO"}`, `"auto"`, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			const schema = `{"type":"object","properties":{"city":{"type":"string"}},"required":["city"],"additionalProperties":false}`
			body := `{"contents":[{"role":"user","parts":[{"text":"synthetic"}]}],"tools":[{"functionDeclarations":[{"name":"first"},{"name":"second","parametersJsonSchema":` + schema + `}]}],"toolConfig":{"functionCallingConfig":` + tc.config + `}}`
			req, drops, err := translator().RequestToCanonical([]byte(body))
			if err != nil {
				t.Fatal(err)
			}
			if len(drops) != 0 {
				t.Fatalf("unexpected drops: %v", drops)
			}
			if string(req.ToolChoice) != tc.wantChoice {
				t.Errorf("tool_choice = %s, want %s", req.ToolChoice, tc.wantChoice)
			}
			if len(req.Tools) != 2 {
				t.Fatalf("tools = %+v, want two", req.Tools)
			}
			if got := string(req.Tools[1].Function.Parameters); got != schema {
				t.Errorf("second function parameters = %s, want %s", got, schema)
			}
			if tc.name == "validated-subset" {
				proto := strings.NewReplacer("toolConfig", "tool_config", "functionCallingConfig", "function_calling_config", "allowedFunctionNames", "allowed_function_names").Replace(body)
				other, drops, err := translator().RequestToCanonical([]byte(proto))
				if err != nil || len(drops) != 0 || !reflect.DeepEqual(other, req) {
					t.Fatalf("protobuf field names changed the restricted request: %+v, drops %v, err %v", other, drops, err)
				}
			}
			for _, tool := range req.Tools {
				got := tool.Function.Strict != nil && *tool.Function.Strict
				if got != tc.wantStrict || (!tc.wantStrict && tool.Function.Strict != nil) {
					t.Errorf("%s: strict = %v, want %v", tool.Function.Name, tool.Function.Strict, tc.wantStrict)
				}
			}
		})
	}
}

func TestValidatedEmptySchemaIsNotAZeroArgumentDeclaration(t *testing.T) {
	body := `{"tools":[{"functionDeclarations":[{"name":"first","parametersJsonSchema":{}}]}],"toolConfig":{"functionCallingConfig":{"mode":"VALIDATED"}}}`
	if _, _, err := translator().RequestToCanonical([]byte(body)); err == nil {
		t.Fatal("accepted an explicit unconstrained schema as a strict declaration")
	}
}

func TestNativeToolPolicyInvalidSubset(t *testing.T) {
	for _, tc := range []struct{ name, config string }{
		{"unknown", `{"mode":"ANY","allowedFunctionNames":["first","missing"]}`},
		{"duplicate", `{"mode":"ANY","allowedFunctionNames":["first","first"]}`},
		{"empty-name", `{"mode":"AUTO","allowedFunctionNames":[""]}`},
		{"unknown-mode", `{"mode":"INVALID","allowedFunctionNames":["first"]}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			body := `{"contents":[{"parts":[{"text":"synthetic"}]}],"tools":[{"functionDeclarations":[{"name":"first"}]}],"toolConfig":{"functionCallingConfig":` + tc.config + `}}`
			if req, _, err := translator().RequestToCanonical([]byte(body)); err == nil {
				t.Fatalf("invalid restriction accepted: %+v", req)
			}
		})
	}
}
