package restmcp

import (
	"encoding/json"
	"errors"
	"net/url"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

// A tool whose inputSchema root carries x-bodyEncoding: form sends its body
// input as application/x-www-form-urlencoded: one key per declared field,
// under the field's x-wireName when it has one, an array as one key per
// element, and a boolean as x-formValues says (else true or false).

const formMarker = "zq9formvalue"

// formSchema is a send tool shaped like Mailgun's messages POST.
const formSchema = `{"type":"object","properties":{
 "domain_name":{"type":"string","description":"The sending domain."},
 "body":{"type":"object","description":"The message.","properties":{
  "from":{"type":"string"},
  "to":{"type":"array","items":{"type":"string"}},
  "subject":{"type":"string"},
  "text":{"type":"string"},
  "html":{"type":"string"},
  "tag":{"type":"array","items":{"type":"string"},"x-wireName":"o:tag"},
  "testmode":{"type":"boolean","x-wireName":"o:testmode","x-formValues":{"true":"yes"}},
  "dkim":{"type":"boolean","x-wireName":"o:dkim","x-formValues":{"true":"yes","false":"no"}},
  "plain":{"type":"boolean"},
  "count":{"type":"integer"},
  "reply_to":{"type":"string","x-wireName":"h:Reply-To"}},
  "required":["from","to","subject"],"additionalProperties":false,
  "anyOf":[{"required":["text"]},{"required":["html"]}]}},
 "required":["domain_name","body"],"additionalProperties":false,
 "x-origin":"https://balanceplatform-api-test.adyen.com","x-bodyEncoding":"form"}`

func formTool(name, method, path, schema string) manifest.Tool {
	return manifest.Tool{Name: name, Description: "Send a message.", Posture: "ask",
		Annotations: manifest.Annotations{OpenWorldHint: true},
		Operation:   &manifest.Operation{Method: method, Path: path}, InputSchema: json.RawMessage(schema)}
}

// formAppWith compiles the example Adyen app (an API key in X-API-Key) with
// its tools replaced.
func formAppWith(t *testing.T, tools ...manifest.Tool) (*App, error) {
	t.Helper()
	src := cn4Catalog(t).App("adyen")
	if src == nil {
		t.Fatal("no adyen app in the rest example catalog")
	}
	app := *src
	p := *src.Providers[0]
	p.Tools.Items = tools
	p.GeneratedTools = nil
	p.Auth.CredentialParts = []manifest.CredentialPart{keyPart()}
	p.Auth.Verify = nil
	app.Providers = []*manifest.Provider{&p}
	apps, err := Compile(&manifest.Catalog{Apps: []*manifest.App{&app}})
	if err != nil {
		return nil, err
	}
	return apps[0], nil
}

func sendApp(t *testing.T) *App {
	t.Helper()
	app, err := formAppWith(t, formTool("send_message", "POST", "/v3/{domain_name}/messages", formSchema))
	if err != nil {
		t.Fatalf("Compile: %v", err)
	}
	return app
}

func TestFormToolSendsAFormBodyWithRepeatedKeys(t *testing.T) {
	fake := newVendorFake(t, jsonAnswer(200, map[string]any{"id": "<m@mg.example.com>", "message": "Queued. Thank you."}))
	rt := startRuntime(t, []*App{sendApp(t)}, map[string]string{adyenOrigin: fake.URL})
	args := `{"domain_name":"mg.example.com","body":{"from":"Ann <ann@mg.example.com>","to":["bob@example.com","cy@example.com"],
	  "subject":"Hi","text":"Hello & bye","tag":["t1","t2"],"testmode":true,"dkim":false,"plain":false,"count":3,
	  "reply_to":"desk@example.com","html":null}}`
	r := call(rt, t, "send_message", args, "X-API-Key", testAPIKey)
	if res := decodeCall(t, r); res.IsError {
		t.Fatalf("the call failed: %s", res.text())
	}
	got := fake.requests()
	if len(got) != 1 {
		t.Fatalf("%d requests went out, want 1", len(got))
	}
	req := got[0]
	if req.Method != "POST" || req.Path != "/v3/mg.example.com/messages" || req.Query != "" {
		t.Errorf("request %s %s?%s", req.Method, req.Path, req.Query)
	}
	if ct := req.Header.Get("Content-Type"); ct != "application/x-www-form-urlencoded" {
		t.Errorf("Content-Type %q, want application/x-www-form-urlencoded", ct)
	}
	if strings.HasPrefix(strings.TrimSpace(string(req.Body)), "{") || json.Valid(req.Body) {
		t.Errorf("a JSON body went out: %s", req.Body)
	}
	if req.Header.Get("X-API-Key") != testAPIKey {
		t.Errorf("the credential was not placed as for a JSON tool")
	}
	form, err := url.ParseQuery(string(req.Body))
	if err != nil {
		t.Fatalf("the body is not a form: %v", err)
	}
	want := url.Values{
		"from": {"Ann <ann@mg.example.com>"}, "to": {"bob@example.com", "cy@example.com"}, "subject": {"Hi"},
		"text": {"Hello & bye"}, "o:tag": {"t1", "t2"}, "o:testmode": {"yes"}, "o:dkim": {"no"}, "plain": {"false"},
		"count": {"3"}, "h:Reply-To": {"desk@example.com"},
	}
	if len(form) != len(want) {
		t.Errorf("form keys %v, want %v", keys(form), keys(want))
	}
	for k, vs := range want {
		if strings.Join(form[k], "\x00") != strings.Join(vs, "\x00") {
			t.Errorf("form %s = %q, want %q", k, form[k], vs)
		}
	}
}

func TestFormBooleanWithNoFalseValueIsLeftOut(t *testing.T) {
	fake := newVendorFake(t, jsonAnswer(200, map[string]any{"message": "Queued."}))
	rt := startRuntime(t, []*App{sendApp(t)}, map[string]string{adyenOrigin: fake.URL})
	args := `{"domain_name":"mg.example.com","body":{"from":"a@mg.example.com","to":["b@example.com"],"subject":"s","text":"t","testmode":false,"dkim":true}}`
	if res := decodeCall(t, call(rt, t, "send_message", args, "X-API-Key", testAPIKey)); res.IsError {
		t.Fatalf("the call failed: %s", res.text())
	}
	form, _ := url.ParseQuery(string(fake.requests()[0].Body))
	if _, sent := form["o:testmode"]; sent {
		t.Errorf("testmode false was sent as %q; the spec's enum has no value for false", form["o:testmode"])
	}
	if form.Get("o:dkim") != "yes" {
		t.Errorf("dkim true went out as %q", form.Get("o:dkim"))
	}
}

func keys(v url.Values) []string {
	out := make([]string, 0, len(v))
	for k := range v {
		out = append(out, k)
	}
	return out
}

// TestFormBodyRefusalsNeverEchoAValue: a body the form cannot carry is
// refused before any request, and neither the refusal nor a log line
// carries a value the caller gave.
func TestFormBodyRefusalsNeverEchoAValue(t *testing.T) {
	const ok = `"from":"a@mg.example.com","to":["b@example.com"],"subject":"s","text":"t"`
	for name, body := range map[string]string{
		"a field the tool does not define":   `{` + ok + `,"bogus":"` + formMarker + `"}`,
		"an undefined field named by value":  `{` + ok + `,"` + formMarker + `":"x"}`,
		"an object value":                    `{"from":{"v":"` + formMarker + `"},"to":["b@example.com"],"subject":"s"}`,
		"a list for a single field":          `{"from":["` + formMarker + `"],"to":["b@example.com"],"subject":"s"}`,
		"a single value for a list field":    `{"from":"a@mg.example.com","to":"` + formMarker + `","subject":"s"}`,
		"an object inside a list":            `{"from":"a@mg.example.com","to":[{"a":"` + formMarker + `"}],"subject":"s"}`,
		"text for a boolean":                 `{` + ok + `,"testmode":"` + formMarker + `"}`,
		"text for an integer":                `{` + ok + `,"count":"` + formMarker + `"}`,
		"a fraction for an integer":          `{` + ok + `,"count":1.` + strings.Repeat("5", 3) + `}`,
		"a field given twice":                `{` + ok + `,"subject":"` + formMarker + `"}`,
		"a missing required field":           `{"to":["` + formMarker + `"],"subject":"s","text":"t"}`,
		"a body that is text":                `"` + formMarker + `"`,
		"a body that is a list":              `["` + formMarker + `"]`,
		"a null inside a list":               `{"from":"a@mg.example.com","to":["` + formMarker + `",null],"subject":"s"}`,
		"a nested list":                      `{"from":"a@mg.example.com","to":[["` + formMarker + `"]],"subject":"s"}`,
		"invalid JSON after a value":         `{"from":"` + formMarker + `","to":["b@example.com"],"subject":"s",}`,
		"a list for a single field (number)": `{` + ok + `,"count":[1,"` + formMarker + `"]}`,
	} {
		t.Run(name, func(t *testing.T) {
			fake := newVendorFake(t, jsonAnswer(200, map[string]any{}))
			rt := startRuntime(t, []*App{sendApp(t)}, map[string]string{adyenOrigin: fake.URL})
			r := call(rt, t, "send_message", `{"domain_name":"mg.example.com","body":`+body+`}`, "X-API-Key", testAPIKey)
			if strings.Contains(r.Raw, formMarker) {
				t.Errorf("the answer carries the value: %s", r.Raw)
			}
			if r.Error == nil {
				if res := decodeCall(t, r); !res.IsError {
					t.Fatalf("the body was served: %s", res.text())
				}
			}
			if n := len(fake.requests()); n != 0 {
				t.Fatalf("%d requests went out", n)
			}
			if strings.Contains(rt.logs.String(), formMarker) {
				t.Errorf("a log line carries the value: %s", rt.logs.String())
			}
		})
	}
}

// TestCompileRefusesAFormToolItCannotServe: a form tool is served only when
// every field it declares can go out as text, under one name each.
func TestCompileRefusesAFormToolItCannotServe(t *testing.T) {
	edit := func(from, to string) string {
		if !strings.Contains(formSchema, from) {
			t.Fatalf("formSchema has no %s", from)
		}
		return strings.Replace(formSchema, from, to, 1)
	}
	cases := map[string]manifest.Tool{
		"an encoding the runtime does not know": formTool("s", "POST", "/v3/{domain_name}/messages",
			edit(`"x-bodyEncoding":"form"`, `"x-bodyEncoding":"multipart"`)),
		"a form with no body input": formTool("s", "POST", "/v3/x/messages",
			`{"type":"object","properties":{"to":{"type":"string"}},"x-origin":"https://balanceplatform-api-test.adyen.com","x-bodyEncoding":"form"}`),
		"a body that is not an object of fields": formTool("s", "POST", "/v3/x/messages",
			`{"type":"object","properties":{"body":{"type":"string"}},"required":["body"],"x-origin":"https://balanceplatform-api-test.adyen.com","x-bodyEncoding":"form"}`),
		"a field holding an object": formTool("s", "POST", "/v3/{domain_name}/messages",
			edit(`"subject":{"type":"string"}`, `"subject":{"type":"object","properties":{"a":{"type":"string"}}}`)),
		"a list of objects": formTool("s", "POST", "/v3/{domain_name}/messages",
			edit(`"to":{"type":"array","items":{"type":"string"}}`, `"to":{"type":"array","items":{"type":"object"}}`)),
		"a field with no type": formTool("s", "POST", "/v3/{domain_name}/messages",
			edit(`"subject":{"type":"string"}`, `"subject":{"description":"any"}`)),
		"form values on a string": formTool("s", "POST", "/v3/{domain_name}/messages",
			edit(`"reply_to":{"type":"string","x-wireName":"h:Reply-To"}`, `"reply_to":{"type":"string","x-wireName":"h:Reply-To","x-formValues":{"true":"yes"}}`)),
		"form values for something other than true and false": formTool("s", "POST", "/v3/{domain_name}/messages",
			edit(`"x-formValues":{"true":"yes"}`, `"x-formValues":{"maybe":"yes"}`)),
		"an empty wire name": formTool("s", "POST", "/v3/{domain_name}/messages",
			edit(`"x-wireName":"o:tag"`, `"x-wireName":""`)),
		"two fields under one wire name": formTool("s", "POST", "/v3/{domain_name}/messages",
			edit(`"x-wireName":"h:Reply-To"`, `"x-wireName":"from"`)),
		"a GraphQL form": formTool("s", "POST", "/v3/{domain_name}/messages",
			edit(`"x-bodyEncoding":"form"`, `"x-bodyEncoding":"form","x-graphqlOperation":"mutation"`)),
		"a wire name on a JSON body field": formTool("s", "POST", "/v3/{domain_name}/messages",
			edit(`,"x-bodyEncoding":"form"`, ``)),
	}
	for name, tool := range cases {
		t.Run(name, func(t *testing.T) {
			_, err := formAppWith(t, tool)
			var ce *CompileError
			if !errors.As(err, &ce) {
				t.Fatalf("Compile served the tool (err %v)", err)
			}
		})
	}
}
