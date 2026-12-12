package restmcp

import "testing"

// impliedSchema puts schemas with object or array keywords and no "type"
// under every keyword that holds a schema.
const impliedSchema = `{"type":"object","x-origin":"https://api.example.test","required":["body"],"additionalProperties":false,
 "properties":{"body":{"type":"object","additionalProperties":false,"properties":{
  "one":{"oneOf":[{"type":"string"},{"properties":{"a":{"type":"string"}},"additionalProperties":false}]},
  "onearr":{"oneOf":[{"type":"string"},{"items":{"type":"integer"}}]},
  "any":{"anyOf":[{"type":"string"},{"required":["a"]}]},
  "all":{"allOf":[{"maxItems":2}]},
  "not":{"not":{"required":["a"]}},
  "notarr":{"not":{"minItems":2}},
  "items":{"type":"array","items":{"properties":{"a":{"type":"string"}}}},
  "addl":{"type":"object","additionalProperties":{"required":["a"]}},
  "prop":{"type":"object","properties":{"p":{"minProperties":1}}}
 }}}}`

// TestValidatorReadsImpliedTypesUnderEveryKeyword: a schema with object or
// array keywords and no "type" is read as that type wherever it sits: under
// oneOf, anyOf, allOf, not, items, additionalProperties and properties.
func TestValidatorReadsImpliedTypesUnderEveryKeyword(t *testing.T) {
	tool := testTool(t, impliedSchema)
	body := tool.schema.check
	for _, c := range []struct {
		name string
		s    *vschema
		want typeSet
	}{
		{"oneOf", body.props["one"].oneOf[1], tObject},
		{"oneOf array", body.props["onearr"].oneOf[1], tArray},
		{"anyOf", body.props["any"].anyOf[1], tObject},
		{"allOf", body.props["all"].allOf[0], tArray},
		{"not", body.props["not"].not, tObject},
		{"not array", body.props["notarr"].not, tArray},
		{"items", body.props["items"].items, tObject},
		{"additionalProperties", body.props["addl"].addl, tObject},
		{"properties", body.props["prop"].props["p"], tObject},
	} {
		if c.s.types != c.want {
			t.Errorf("%s: read as types %b, want %b", c.name, c.s.types, c.want)
		}
	}
	for _, c := range []struct{ args, want string }{
		// A value of neither branch's type matches no branch.
		{`{"body":{"one":5}}`, "oneOf at /body/one"},
		{`{"body":{"one":[]}}`, "oneOf at /body/one"},
		{`{"body":{"one":"s"}}`, ""},
		{`{"body":{"one":{"a":"s"}}}`, ""},
		{`{"body":{"one":{"b":"s"}}}`, "oneOf at /body/one"},
		{`{"body":{"onearr":true}}`, "oneOf at /body/onearr"},
		{`{"body":{"onearr":{}}}`, "oneOf at /body/onearr"},
		{`{"body":{"onearr":[1]}}`, ""},
		{`{"body":{"onearr":["s"]}}`, "oneOf at /body/onearr"},
		{`{"body":{"any":5}}`, "anyOf at /body/any"},
		{`{"body":{"any":{}}}`, "anyOf at /body/any"},
		{`{"body":{"any":{"a":1}}}`, ""},
		{`{"body":{"all":"s"}}`, "type at /body/all"},
		{`{"body":{"all":[1,2,3]}}`, "maxItems at /body/all"},
		{`{"body":{"not":{"a":1}}}`, "not at /body/not"},
		{`{"body":{"not":{}}}`, ""},
		{`{"body":{"notarr":[1,2]}}`, "not at /body/notarr"},
		{`{"body":{"notarr":[1]}}`, ""},
		{`{"body":{"items":["s"]}}`, "type at /body/items/0"},
		{`{"body":{"items":[{"a":"s"}]}}`, ""},
		{`{"body":{"addl":{"k":"s"}}}`, "additionalProperties at /body/addl"},
		{`{"body":{"addl":{"k":{"a":1}}}}`, ""},
		{`{"body":{"prop":{"p":"s"}}}`, "type at /body/prop/p"},
		{`{"body":{"prop":{"p":{"q":1}}}}`, ""},
	} {
		if got, _ := callArgs(t, tool, c.args); got != c.want {
			t.Errorf("%s: got %q, want %q", c.args, got, c.want)
		}
	}
}
