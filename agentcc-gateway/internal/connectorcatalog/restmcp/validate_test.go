package restmcp

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

// validatorSchema exercises every keyword the validator implements. Its body
// is a JSON body (no x-bodyEncoding).
const validatorSchema = `{"type":"object","x-origin":"https://api.example.test","required":["body"],"additionalProperties":false,
 "properties":{"body":{"type":"object","additionalProperties":false,"properties":{
  "s":{"type":"string","minLength":2,"maxLength":4,"pattern":"b+","x-note":"ignored"},
  "i":{"type":"integer","minimum":1,"maximum":10,"multipleOf":2},
  "n":{"type":"number","exclusiveMinimum":0,"exclusiveMaximum":1},
  "big":{"type":"integer"},
  "e":{"enum":["x",1,{"k":[1,2]}]},
  "c":{"const":2},
  "arr":{"type":"array","items":{"type":"string"},"minItems":1,"maxItems":2,"uniqueItems":true},
  "nums":{"type":"array","uniqueItems":true},
  "dep":{"type":"object","dependentRequired":{"x-a":["b"]}},
  "obj":{"type":"object","properties":{"a":{"type":"string"},"b":{"type":"string"}},"required":["a"],"additionalProperties":false,"minProperties":1,"maxProperties":1},
  "open":{"type":"object","additionalProperties":{"type":"integer"}},
  "any":{"anyOf":[{"type":"string"},{"type":"integer"}]},
  "one":{"oneOf":[{"type":"integer"},{"minimum":5}]},
  "all":{"allOf":[{"type":"integer"},{"maximum":3}]},
  "not":{"not":{"type":"null"}},
  "a/b~c":{"type":"string"},
  "x-name":{"type":"string"},
  "nul":{"type":["string","null"]},
  "untyped":{"properties":{"z":{"type":"boolean"}},"items":{"type":"boolean"}},
  "free":{},
  "nv":{"type":"object","properties":{"never":false}},
  "list":{"type":"array","items":{"type":"object","properties":{"v":{"type":"integer"}},"additionalProperties":false}}
 }}}}`

// nullFormSchema is a form tool's schema: a null member of the body is absent.
const nullFormSchema = `{"type":"object","x-origin":"https://api.example.test","x-bodyEncoding":"form","required":["body"],"additionalProperties":false,
 "properties":{"body":{"type":"object","additionalProperties":false,"required":["to"],"anyOf":[{"required":["text"]},{"required":["html"]}],
  "properties":{"to":{"type":"array","items":{"type":"string"}},"text":{"type":"string"},"html":{"type":"string"}}}}}`

func testTool(t *testing.T, schema string) *Tool {
	t.Helper()
	s, err := parseInputSchema(json.RawMessage(schema))
	if err != nil {
		t.Fatalf("parseInputSchema: %v", err)
	}
	return &Tool{Name: "probe_tool", method: "POST", path: "/p", schema: s}
}

// callArgs runs buildRequest on raw arguments; "" means the call is placed,
// else "<keyword> at <pointer>" (or the text of any other refusal).
func callArgs(t *testing.T, tool *Tool, raw string) (string, *request) {
	t.Helper()
	var args map[string]json.RawMessage
	if err := json.Unmarshal([]byte(raw), &args); err != nil {
		t.Fatalf("test arguments %s: %v", raw, err)
	}
	req, err := tool.buildRequest(args)
	if err == nil {
		return "", req
	}
	var ae *argError
	if !errors.As(err, &ae) {
		t.Fatalf("refusal %v is not an *argError", err)
	}
	if ae.keyword == "" {
		return err.Error(), nil
	}
	if want := fmt.Sprintf("invalid_arguments: %s at %q", ae.keyword, ae.pointer); err.Error() != want {
		t.Errorf("refusal text %q, want %q", err.Error(), want)
	}
	return ae.keyword + " at " + ae.pointer, nil
}

func TestValidatorKeywords(t *testing.T) {
	tool := testTool(t, validatorSchema)
	cases := []struct{ body, want string }{
		{`{}`, ""},
		{`[]`, "type at /body"},
		// strings: code points, unanchored pattern
		{`{"s":"abc"}`, ""},
		{`{"s":"bébé"}`, ""},
		{`{"s":"b"}`, "minLength at /body/s"},
		{`{"s":"bbbbb"}`, "maxLength at /body/s"},
		{`{"s":"aca"}`, "pattern at /body/s"},
		{`{"s":3}`, "type at /body/s"},
		// numbers
		{`{"i":4}`, ""},
		{`{"i":4.0}`, ""},
		{`{"i":0}`, "minimum at /body/i"},
		{`{"i":12}`, "maximum at /body/i"},
		{`{"i":3}`, "multipleOf at /body/i"},
		{`{"i":2.5}`, "type at /body/i"},
		{`{"i":"4"}`, "type at /body/i"},
		{`{"n":0.5}`, ""},
		{`{"n":0}`, "exclusiveMinimum at /body/n"},
		{`{"n":1}`, "exclusiveMaximum at /body/n"},
		{`{"n":true}`, "type at /body/n"},
		// enum and const, compared as JSON values
		{`{"e":"x"}`, ""},
		{`{"e":1.0}`, ""},
		{`{"e":{"k":[10e-1,2]}}`, ""},
		{`{"e":"y"}`, "enum at /body/e"},
		{`{"e":{"k":[2,1]}}`, "enum at /body/e"},
		{`{"c":20e-1}`, ""},
		{`{"c":0.2e1}`, ""},
		{`{"c":3}`, "const at /body/c"},
		{`{"c":"2"}`, "const at /body/c"},
		// arrays
		{`{"arr":["a","b"]}`, ""},
		{`{"arr":[]}`, "minItems at /body/arr"},
		{`{"arr":["a","b","c"]}`, "maxItems at /body/arr"},
		{`{"arr":["a","a"]}`, "uniqueItems at /body/arr"},
		{`{"arr":["a",1]}`, "type at /body/arr/1"},
		{`{"nums":[1,1.0]}`, "uniqueItems at /body/nums"},
		{`{"nums":[{"a":1,"b":2},{"b":2,"a":1}]}`, "uniqueItems at /body/nums"},
		{`{"nums":[1,"1",[1],{"a":1}]}`, ""},
		{`{"list":[{"v":1},{"v":"x"}]}`, "type at /body/list/1/v"},
		// objects
		{`{"obj":{"a":"x"}}`, ""},
		{`{"obj":{}}`, "required at /body/obj"},
		{`{"obj":{"a":"x","b":"y"}}`, "maxProperties at /body/obj"},
		{`{"obj":{"a":1}}`, "type at /body/obj/a"},
		{`{"open":{"k":1}}`, ""},
		{`{"open":{"k":"one"}}`, "additionalProperties at /body/open"},
		{`{"dep":{"b":1}}`, ""},
		{`{"dep":{"x-a":1,"b":1}}`, ""},
		{`{"dep":{"x-a":1}}`, "dependentRequired at /body/dep"},
		// combinators
		{`{"any":"x"}`, ""},
		{`{"any":2}`, ""},
		{`{"any":2.5}`, "anyOf at /body/any"},
		{`{"one":2}`, ""},
		{`{"one":7.5}`, ""},
		{`{"one":7}`, "oneOf at /body/one"},
		{`{"one":2.5}`, "oneOf at /body/one"},
		{`{"one":"x"}`, ""},
		{`{"all":2}`, ""},
		{`{"all":4}`, "maximum at /body/all"},
		{`{"not":1}`, ""},
		{`{"not":null}`, "not at /body/not"},
		// null is an ordinary value outside a form body
		{`{"nul":null}`, ""},
		{`{"s":null}`, "type at /body/s"},
		// properties and items apply without a type
		{`{"untyped":{"z":true}}`, ""},
		{`{"untyped":{"z":1}}`, "type at /body/untyped/z"},
		{`{"untyped":[true,1]}`, "type at /body/untyped/1"},
		// Object and array keywords with no "type" imply object or array.
		{`{"untyped":"anything"}`, "type at /body/untyped"},
		{`{"free":{"any":[1,{"x":null}]}}`, ""},
		{`{"nv":{"never":1}}`, "properties at /body/nv/never"},
		// declared names are escaped (RFC 6901); x- names inside properties are names
		{`{"a/b~c":1}`, "type at /body/a~1b~0c"},
		{`{"x-name":1}`, "type at /body/x-name"},
	}
	for _, c := range cases {
		got, _ := callArgs(t, tool, `{"body":`+c.body+`}`)
		if got != c.want {
			t.Errorf("body %s: got %q, want %q", c.body, got, c.want)
		}
	}
}

func TestValidatorIntegersAreExact(t *testing.T) {
	tool := testTool(t, validatorSchema)
	for body, want := range map[string]string{
		`{"big":1e400}`:                      "",
		`{"big":1.0}`:                        "",
		`{"big":-0}`:                         "",
		`{"big":12345678901234567890123456}`: "",
		`{"big":1.5}`:                        "type at /body/big",
		`{"big":1.0000000000000000000001}`:   "type at /body/big",
		`{"big":9007199254740993.5}`:         "type at /body/big",
		`{"big":1e-400}`:                     "type at /body/big",
	} {
		if got, _ := callArgs(t, tool, `{"body":`+body+`}`); got != want {
			t.Errorf("body %s: got %q, want %q", body, got, want)
		}
	}
	if canonicalNumber("100") != canonicalNumber("1e2") || canonicalNumber("0.010") != canonicalNumber("1E-2") ||
		canonicalNumber("-0.0") != canonicalNumber("0") || canonicalNumber("1") == canonicalNumber("-1") {
		t.Error("canonicalNumber does not compare numbers by value")
	}
}

// TestValidatorPointerHoldsNoCallerName: a member the schema does not declare
// is refused at the object that holds it; neither its name nor any value
// reaches the refusal.
func TestValidatorPointerHoldsNoCallerName(t *testing.T) {
	tool := testTool(t, validatorSchema)
	for _, c := range []struct{ body, want string }{
		{`{"zz/secret-name":"secret-value"}`, "additionalProperties at /body"},
		{`{"obj":{"secret-name":1}}`, "required at /body/obj"},
		{`{"obj":{"a":"x","secret-name":1}}`, "maxProperties at /body/obj"},
		{`{"secret-name":1,"s":"bb"}`, "additionalProperties at /body"},
		{`{"open":{"secret-name":"secret-value"}}`, "additionalProperties at /body/open"},
		{`{"list":[{"v":1,"secret-name":2}]}`, "additionalProperties at /body/list/0"},
		{`{"free":{"secret-name":{"k":1,"k":2}}}`, "duplicateKey at /body/free"},
		{`{"open":{"secret-name":{"k":1,"k":2}}}`, "duplicateKey at /body/open"},
	} {
		var args map[string]json.RawMessage
		_ = json.Unmarshal([]byte(`{"body":`+c.body+`}`), &args)
		_, err := tool.buildRequest(args)
		if err == nil {
			t.Errorf("body %s was placed", c.body)
			continue
		}
		if strings.Contains(err.Error(), "secret") {
			t.Errorf("refusal %q quotes the caller's name or value", err)
		}
		if got, _ := callArgs(t, tool, `{"body":`+c.body+`}`); got != c.want {
			t.Errorf("body %s: got %q, want %q", c.body, got, c.want)
		}
	}
}

func TestValidatorRefusesRepeatedNamesAtDepth(t *testing.T) {
	tool := testTool(t, validatorSchema)
	for body, want := range map[string]string{
		`{"obj":{"a":"x","a":"y"}}`:                "duplicateKey at /body/obj",
		`{"list":[{"v":1},{"v":1,"v":2}]}`:         "duplicateKey at /body/list/1",
		`{"free":[[{"q":1,"q":1}]]}`:               "duplicateKey at /body/free/0/0",
		`{"s":"bb","s":"bb"}`:                      "duplicateKey at /body",
		`{"s":1,"obj":{"a":"x","a":"x"}}`:          "duplicateKey at /body/obj",
		`{"untyped":{"z":true,"y":{"m":1,"m":1}}}`: "duplicateKey at /body/untyped",
	} {
		if got, _ := callArgs(t, tool, `{"body":`+body+`}`); got != want {
			t.Errorf("body %s: got %q, want %q", body, got, want)
		}
	}
}

func TestValidatorDepthCap(t *testing.T) {
	tool := testTool(t, validatorSchema)
	nested := func(levels int) string {
		return strings.Repeat("[", levels) + strings.Repeat("]", levels)
	}
	// The arguments object is level 1 and body level 2, so free holds 62
	// levels at most.
	if got, _ := callArgs(t, tool, `{"body":{"free":`+nested(62)+`}}`); got != "" {
		t.Errorf("64 levels: %q, want placed", got)
	}
	want := "depth at /body/free" + strings.Repeat("/0", 62)
	if got, _ := callArgs(t, tool, `{"body":{"free":`+nested(63)+`}}`); got != want {
		t.Errorf("65 levels: %q, want %q", got, want)
	}
	if got, _ := callArgs(t, tool, `{"body":{"free":`+nested(5000)+`}}`); got != want {
		t.Errorf("5000 levels: %q, want %q", got, want)
	}
	deepObject := strings.Repeat(`{"k":`, 100) + "1" + strings.Repeat("}", 100)
	if got, _ := callArgs(t, tool, `{"body":{"open":{"name":`+deepObject+`}}}`); got != "depth at /body/open" {
		t.Errorf("deep under an undeclared name: %q", got)
	}
}

func TestValidatorFormBodyNullIsAbsent(t *testing.T) {
	tool := testTool(t, nullFormSchema)
	got, req := callArgs(t, tool, `{"body":{"to":["a@example.test"],"text":null,"html":"<p>hi</p>"}}`)
	if got != "" {
		t.Fatalf("refused: %q", got)
	}
	if string(req.body) != "html=%3Cp%3Ehi%3C%2Fp%3E&to=a%40example.test" {
		t.Errorf("form body %q", req.body)
	}
	for body, want := range map[string]string{
		`{"to":["a@example.test"],"text":null}`:            "anyOf at /body",
		`{"to":null,"text":"x"}`:                           "required at /body",
		`{"to":["a@example.test"],"text":"x","text":null}`: "duplicateKey at /body",
		`{"to":["a@example.test"],"text":"x","cc":"y"}`:    "additionalProperties at /body",
		`{"to":[null],"text":"x"}`:                         "type at /body/to/0",
	} {
		if got, _ := callArgs(t, tool, `{"body":`+body+`}`); got != want {
			t.Errorf("body %s: got %q, want %q", body, got, want)
		}
	}
}

// TestValidatorLeavesPlacementUnchanged: a valid JSON body is sent exactly as
// json.Compact writes the caller's value, and the top-level refusals that ran
// before the validator keep their text.
func TestValidatorLeavesPlacementUnchanged(t *testing.T) {
	tool := testTool(t, validatorSchema)
	body := `{ "s" : "abb", "e" : {"k":[1.0, 2]}, "big": 1e400, "free": {"z": [1, {"y": "é"}]} }`
	got, req := callArgs(t, tool, `{"body":`+body+`}`)
	if got != "" {
		t.Fatalf("refused: %q", got)
	}
	var want bytes.Buffer
	_ = json.Compact(&want, []byte(body))
	if !bytes.Equal(req.body, want.Bytes()) {
		t.Errorf("body %s, want %s", req.body, want.Bytes())
	}
	if got, _ := callArgs(t, tool, `{"other":1}`); !strings.Contains(got, "unknown argument") {
		t.Errorf("unknown argument: %q", got)
	}
	if got, _ := callArgs(t, tool, `{}`); got != `missing required argument "body"` {
		t.Errorf("missing body: %q", got)
	}
	if got, _ := callArgs(t, tool, `{"body":null}`); got != `missing required argument "body"` {
		t.Errorf("null body: %q", got)
	}
}

func TestValidatorRefusesUncheckedKeywordsAtCompile(t *testing.T) {
	for _, sub := range []string{
		`{"$ref":"#/$defs/x"}`,
		`{"type":"object","patternProperties":{"^a":{}}}`,
		`{"dependentSchemas":{"a":{}}}`,
		`{"if":{"type":"string"},"then":{"minLength":1}}`,
		`{"prefixItems":[{}]}`,
		`{"contains":{"type":"string"}}`,
		`{"propertyNames":{"maxLength":3}}`,
		`{"unevaluatedProperties":false}`,
		`{"items":[{"type":"string"}]}`,
		`{"type":"string","pattern":"(?=a)b"}`,
		`{"minLength":-1}`,
		`{"multipleOf":0}`,
		`{"anyOf":[]}`,
	} {
		schema := `{"type":"object","x-origin":"https://api.example.test","properties":{"body":{"type":"object","properties":{"f":` + sub + `}}}}`
		if _, err := parseInputSchema(json.RawMessage(schema)); err == nil {
			t.Errorf("a schema with %s compiled", sub)
		} else if !strings.Contains(err.Error(), "/properties/body/properties/f") {
			t.Errorf("refusal %q does not say where", err)
		}
	}
	// Annotations and x- keywords are not assertions.
	ok := `{"type":"object","x-origin":"https://api.example.test","$schema":"https://json-schema.org/draft/2020-12/schema","properties":{"f":
	  {"type":"string","description":"d","title":"t","default":"x","examples":["y"],"format":"email","deprecated":true,"readOnly":true,
	   "writeOnly":false,"$comment":"c","$id":"i","contentEncoding":"base64","contentMediaType":"text/plain","nullable":true,"x-anything":{"$ref":1}}}}`
	if _, err := parseInputSchema(json.RawMessage(ok)); err != nil {
		t.Errorf("annotations refused: %v", err)
	}
}

// TestValidatorCompilesEveryCatalogTool: every REST tool of the repository
// catalog, sunset ones included, and of the example catalogs has an
// inputSchema the validator compiles, and the catalogs the runtime serves
// still compile with no refusal. (The connector-smoke fixture is not served
// by this runtime: its tools carry no x-origin.)
func TestValidatorCompilesEveryCatalogTool(t *testing.T) {
	catalogs := map[string]*manifest.Catalog{}
	for _, rel := range []string{"agentcc-gateway/catalog/connectors", testCN4Catalog, "scripts/connector-smoke/tests/fixtures/catalog"} {
		var (
			cat *connectors.Catalog
			err error
		)
		if rel == "agentcc-gateway/catalog/connectors" {
			cat, err = loadRepoCatalog(t)
		} else {
			if _, statErr := os.Stat(repoPath(t, rel)); os.IsNotExist(statErr) && rel == "scripts/connector-smoke/tests/fixtures/catalog" {
				continue
			}
			cat, err = connectors.LoadDir(repoPath(t, rel))
		}
		if err != nil {
			t.Fatalf("%s does not load: %v", rel, err)
		}
		catalogs[rel] = cat.Records
	}
	for rel, cat := range catalogs {
		tools := 0
		for _, a := range cat.Apps {
			for _, p := range a.Providers {
				if p.Kind != manifest.KindREST {
					continue
				}
				for _, mt := range p.AllTools() {
					tools++
					if _, err := compileValidator(mt.InputSchema, ""); err != nil {
						t.Errorf("%s: %s/%s tool %s: %v", rel, a.ID, p.ID, mt.Name, err)
					}
					if name := unknownTypeName(decodeAny(mt.InputSchema), false); name != "" {
						t.Errorf("%s: %s/%s tool %s names the unknown type %q", rel, a.ID, p.ID, mt.Name, name)
					}
				}
			}
		}
		if tools == 0 {
			t.Errorf("%s has no REST tool", rel)
		}
		if rel == "scripts/connector-smoke/tests/fixtures/catalog" {
			continue
		}
		if _, err := Compile(cat); err != nil {
			t.Errorf("%s: Compile: %v", rel, err)
		}
	}
}

// TestValidatorRefusesUndeclaredMailjetContent: through the runtime, Mailjet's
// send_email refuses a second message, a header block or an attachment before
// anything goes out, with the keyword and pointer in the text and _meta.
func TestValidatorRefusesUndeclaredMailjetContent(t *testing.T) {
	cat, err := loadRepoCatalog(t)
	if err != nil {
		t.Fatal(err)
	}
	app := compileOne(t, cat.Records, "mailjet")
	fake := newVendorFake(t, jsonAnswer(200, map[string]any{"Messages": []any{map[string]any{"Status": "success"}}}))
	rt := startRuntime(t, []*App{app}, map[string]string{"https://api.mailjet.com": fake.URL})
	call := func(args string) callResult {
		msg := `{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"send_email","arguments":` + args + `}}`
		return decodeCall(t, rt.post(t, "/mailjet/mcp", msg, "MCP-Protocol-Version", "2025-11-25",
			"X-Mailjet-API-Key", "synthetic-mailjet-key-0001", "X-Mailjet-Secret-Key", "synthetic-mailjet-secret-0002"))
	}
	one := `{"From":{"Email":"desk@example.test"},"To":[{"Email":"ann@example.test"}],"Subject":"Hi","TextPart":"Hello"}`
	for _, c := range []struct{ args, keyword, pointer string }{
		{`{"body":{"Messages":[` + one + `,` + one + `]}}`, "maxItems", "/body/Messages"},
		{`{"body":{"Messages":[{"From":{"Email":"desk@example.test"},"To":[{"Email":"ann@example.test"}],"Headers":{"X-Secret-Hdr":"v"}}]}}`, "additionalProperties", "/body/Messages/0"},
		{`{"body":{"Messages":[{"From":{"Email":"desk@example.test"},"To":[{"Email":"ann@example.test"}],"Attachments":[{"Filename":"a.txt"}]}]}}`, "additionalProperties", "/body/Messages/0"},
		{`{"body":{"Messages":[{"From":{"Email":"desk@example.test","Email":"other@example.test"},"To":[{"Email":"ann@example.test"}]}]}}`, "duplicateKey", "/body/Messages/0/From"},
		{`{"body":{"Messages":[` + one + `]},"body":{"Messages":[` + one + `]}}`, "duplicateKey", ""},
	} {
		res := call(c.args)
		wantText := fmt.Sprintf("%s was not called: invalid_arguments: %s at %q", "send_email", c.keyword, c.pointer)
		if !res.IsError || res.text() != wantText {
			t.Errorf("%s: answered %v %q, want %q", c.args, res.IsError, res.text(), wantText)
		}
		var meta map[string]string
		if err := json.Unmarshal(res.Meta[MetaArgumentError], &meta); err != nil ||
			meta["code"] != "invalid_arguments" || meta["keyword"] != c.keyword || meta["path"] != c.pointer || len(meta) != 3 {
			t.Errorf("%s: _meta %s", c.args, res.Meta[MetaArgumentError])
		}
		if strings.Contains(res.text()+string(res.Meta[MetaArgumentError]), "Secret") {
			t.Errorf("the refusal quotes a caller's name")
		}
	}
	if n := len(fake.requests()); n != 0 {
		t.Fatalf("%d requests went out for refused calls", n)
	}
	args := `{"body":{"SandboxMode":true,"Messages":[` + one + `]}}`
	if res := call(args); res.IsError {
		t.Fatalf("the valid send answered %s", res.text())
	}
	got := fake.requests()
	if len(got) != 1 {
		t.Fatalf("%d requests went out", len(got))
	}
	var want bytes.Buffer
	_ = json.Compact(&want, []byte(`{"SandboxMode":true,"Messages":[`+one+`]}`))
	if !bytes.Equal(got[0].Body, want.Bytes()) {
		t.Errorf("sent %s, want %s", got[0].Body, want.Bytes())
	}
	if res := call(`{"body":{"Messages":[` + one + `]},"extra":1}`); !strings.Contains(res.text(), "unknown argument") || res.Meta[MetaArgumentError] != nil {
		t.Errorf("unknown argument answered %q, %s", res.text(), res.Meta[MetaArgumentError])
	}
}

// unknownTypeName is the first type name in a schema that JSON Schema does not
// define: the runtime refuses such a tool at compile, so no catalog tool may
// use one.
func unknownTypeName(v any, inNameMap bool) string {
	switch t := v.(type) {
	case map[string]any:
		for k, val := range t {
			switch {
			case inNameMap:
				if n := unknownTypeName(val, false); n != "" {
					return n
				}
			case dataKeywords[k]:
			case k == "type":
				names, _ := val.([]any)
				if one, ok := val.(string); ok {
					names = []any{one}
				}
				for _, n := range names {
					if name, _ := n.(string); typeBits[name] == 0 {
						return name
					}
				}
			default:
				if n := unknownTypeName(val, nameMaps[k]); n != "" {
					return n
				}
			}
		}
	case []any:
		for _, val := range t {
			if n := unknownTypeName(val, false); n != "" {
				return n
			}
		}
	}
	return ""
}
