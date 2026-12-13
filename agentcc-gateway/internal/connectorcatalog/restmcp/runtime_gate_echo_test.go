package restmcp

import (
	"encoding/json"
	"strings"
	"testing"
)

// openGraphQLSchema is a GraphQL tool whose body schema does not close the
// body, so the GraphQL reader, not the validator, is what refuses a key
// beyond query and variables.
const openGraphQLSchema = `{"type":"object","x-origin":"https://api.example.test","x-graphqlOperation":"query","required":["body"],
 "properties":{"body":{"type":"object"}}}`

// TestGraphQLBodyRefusalsNameNoCallerKey: a GraphQL body with a key beyond
// query and variables, or a key given twice, is refused without repeating the
// caller's key or its value.
func TestGraphQLBodyRefusalsNameNoCallerKey(t *testing.T) {
	tool := testTool(t, openGraphQLSchema)
	got, req := callArgs(t, tool, `{"body":{"query":"{ shop { name } }","xMarkerKey9d4f":"marker-value-9d4f"}}`)
	if req != nil || got == "" {
		t.Fatalf("a body with another key was placed")
	}
	if strings.Contains(got, "xMarkerKey9d4f") || strings.Contains(got, "marker-value-9d4f") {
		t.Errorf("the refusal %q repeats the caller's key or value", got)
	}
	for _, body := range []string{
		`{"query":"{ shop { name } }","xMarkerKey9d4f":1}`,
		`{"query":"{ shop { name } }","xMarkerKey9d4f":1,"xMarkerKey9d4f":2}`,
		`{"xMarkerKey9d4f":1,"xMarkerKey9d4f":2,"query":"{ shop { name } }"}`,
	} {
		_, err := graphQLBody(json.RawMessage(body), "query")
		if err == nil {
			t.Errorf("%s was placed", body)
			continue
		}
		if strings.Contains(err.Error(), "xMarkerKey9d4f") {
			t.Errorf("the refusal %q repeats the caller's key", err)
		}
	}
}

// TestPathSegmentRefusalQuotesNoValue: a path argument that names no resource
// is refused without quoting what the caller gave.
func TestPathSegmentRefusalQuotesNoValue(t *testing.T) {
	for _, v := range []string{`""`, `"."`, `".."`} {
		_, err := pathSegment("id", json.RawMessage(v))
		if err == nil {
			t.Errorf("%s was placed", v)
			continue
		}
		if want := `argument "id" must name a resource, not be empty, "." or ".."`; err.Error() != want {
			t.Errorf("%s: refusal %q, want %q", v, err, want)
		}
	}
}
