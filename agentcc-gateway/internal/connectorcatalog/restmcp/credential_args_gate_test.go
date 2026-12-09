package restmcp

import (
	"encoding/json"
	"sort"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

// Credentials never enter the arguments an approval binds: a REST tool's
// credential is placed on the vendor request by the runtime, from the
// connection's stored credential that the gateway sends after the approval
// step, and never from the call's arguments. No input schema of the gated
// REST connectors declares a credential-bearing property, and the runtime
// gate refuses arguments that carry one, at the top, in a closed object and
// in an open one (Shopify's GraphQL variables), before anything is sent.

// synthCredValue is the value every injected credential field carries.
const synthCredValue = "key-synthetic-000"

// credentialLikeNames are generic names of a credential field, in the
// spellings a caller might use.
var credentialLikeNames = []string{"api_key", "apikey", "apiKey", "API-Key", "password", "authorization",
	"Authorization", "access_token", "accessToken", "headers", "cookie", "secret_key", "client_secret", "refresh_token"}

// gatedCredentialParts is the name of every credential part (and constant)
// each gated REST connector's provider declares, from the catalog.
func gatedCredentialParts(t *testing.T) map[string][]string {
	t.Helper()
	cat, err := connectors.LoadDir(repoPath(t, "agentcc-gateway/catalog/connectors"))
	if err != nil {
		t.Fatal(err)
	}
	out := map[string][]string{}
	for id := range gateApps {
		app := cat.Records.App(id)
		if app == nil || len(app.Providers) == 0 {
			t.Fatalf("the catalog has no %s provider", id)
		}
		for _, p := range app.Providers[0].Auth.CredentialParts {
			out[id] = append(out[id], p.Name)
		}
		if len(out[id]) == 0 {
			t.Fatalf("%s declares no credential parts", id)
		}
	}
	return out
}

// normalName is a name compared as the runtime compares it: without case,
// width or separators.
func normalName(s string) string { return credentialNameKey(s) }

// schemaPropertyNames is every property name declared anywhere in a JSON
// schema, and every x-wireName.
func schemaPropertyNames(v any, out map[string]bool) {
	switch x := v.(type) {
	case map[string]any:
		if props, ok := x["properties"].(map[string]any); ok {
			for name := range props {
				out[name] = true
			}
		}
		if w, ok := x[keyWireName].(string); ok {
			out[w] = true
		}
		for _, c := range x {
			schemaPropertyNames(c, out)
		}
	case []any:
		for _, c := range x {
			schemaPropertyNames(c, out)
		}
	}
}

// TestGatedConnectorSchemasDeclareNoCredentialProperty: no tool of Mailgun,
// Mailjet, ActiveCampaign or Shopify declares, at any depth, a property (or
// a wire name) that is a credential: a generic credential name or one of
// the connector's own credential part names.
func TestGatedConnectorSchemasDeclareNoCredentialProperty(t *testing.T) {
	cat, err := connectors.LoadDir(repoPath(t, "agentcc-gateway/catalog/connectors"))
	if err != nil {
		t.Fatal(err)
	}
	parts := gatedCredentialParts(t)
	for id := range gateApps {
		forbidden := map[string]string{}
		for _, n := range append(append([]string(nil), credentialLikeNames...), parts[id]...) {
			forbidden[normalName(n)] = n
		}
		app := cat.Records.App(id)
		var tools []manifest.Tool
		for _, p := range app.Providers {
			tools = append(tools, p.AllTools()...)
		}
		if len(tools) == 0 {
			t.Fatalf("%s lists no tools", id)
		}
		for _, tl := range tools {
			var schema any
			if err := json.Unmarshal(tl.InputSchema, &schema); err != nil {
				t.Fatalf("%s/%s inputSchema: %v", id, tl.Name, err)
			}
			names := map[string]bool{}
			schemaPropertyNames(schema, names)
			for name := range names {
				if cred, ok := forbidden[normalName(name)]; ok {
					t.Errorf("%s/%s declares %q, a credential name (%s)", id, tl.Name, name, cred)
				}
			}
		}
	}
}

// credentialCall is one valid call of a gated connector's write or query
// tool, and where in its arguments a field can be added: top is the
// arguments object, each of objects is a JSON pointer to an object in it.
type credentialCall struct {
	app, tool string
	args      string
	objects   []string
}

var credentialCalls = []credentialCall{
	{app: "mailgun", tool: "send_message",
		args: `{"domain_name":"mg.example.test","body":{"from":"desk@mg.example.test","to":["ann@example.test"],` +
			`"subject":"Hello","text":"Hi there"}}`,
		objects: []string{"/body"}},
	{app: "mailjet", tool: "send_email", args: `{"body":{"Messages":[` + gateMessage + `]}}`,
		objects: []string{"/body", "/body/Messages/0", "/body/Messages/0/From", "/body/Messages/0/To/0"}},
	{app: "activecampaign", tool: "create_contact", args: `{"body":{"contact":{"email":"ann@example.test","firstName":"Ann"}}}`,
		objects: []string{"/body", "/body/contact"}},
	{app: "shopify", tool: shopQueryTl,
		args:    `{"body":{"query":"query($n: Int!) { products(first: $n) { edges { node { id } } } }","variables":{"n":1}}}`,
		objects: []string{"/body", "/body/variables"}},
	{app: "shopify", tool: shopMutateTl,
		args:    `{"body":{"query":"mutation($id: ID!) { tagsAdd(id: $id, tags: [\"vip\"]) { userErrors { message } } }","variables":{"id":"gid://shopify/Customer/1"}}}`,
		objects: []string{"/body", "/body/variables"}},
}

// withMember is args with the member name: value added to the object at
// pointer ("" is the arguments object itself).
func withMember(t *testing.T, args, pointer, name string) string {
	t.Helper()
	var root any
	dec := json.NewDecoder(strings.NewReader(args))
	dec.UseNumber()
	if err := dec.Decode(&root); err != nil {
		t.Fatalf("args %s: %v", args, err)
	}
	obj := root
	if pointer != "" {
		for _, tok := range strings.Split(pointer[1:], "/") {
			switch x := obj.(type) {
			case map[string]any:
				obj = x[tok]
			case []any:
				i := 0
				for _, r := range tok {
					i = i*10 + int(r-'0')
				}
				obj = x[i]
			}
		}
	}
	m, ok := obj.(map[string]any)
	if !ok {
		t.Fatalf("%s in %s is not an object", pointer, args)
	}
	m[name] = synthCredValue
	out, err := json.Marshal(root)
	if err != nil {
		t.Fatal(err)
	}
	return string(out)
}

// TestRuntimeGateSendsTheCredentialCallsAsGiven: each call below, as given,
// passes the gate and reaches the vendor once, with the connection's own
// credential headers only.
func TestRuntimeGateSendsTheCredentialCallsAsGiven(t *testing.T) {
	for _, c := range credentialCalls {
		r, reqs := gateCall(t, c.app, c.tool, c.args)
		res := decodeCall(t, r)
		if res.IsError || len(reqs) != 1 {
			t.Fatalf("%s/%s: isError=%v (%s), %d vendor requests; want the call sent once", c.app, c.tool, res.IsError, res.text(), len(reqs))
		}
		if strings.Contains(string(reqs[0].Body), synthCredValue) || strings.Contains(reqs[0].Query, synthCredValue) {
			t.Fatalf("%s/%s: the vendor got the synthetic value", c.app, c.tool)
		}
	}
}

// TestRuntimeGateRefusesCredentialFieldsInArguments: a credential field
// added to a valid call, at the top of the arguments or in any object of
// its body (closed or open), is refused before anything is sent, and the
// refusal repeats neither its name nor its value.
func TestRuntimeGateRefusesCredentialFieldsInArguments(t *testing.T) {
	parts := gatedCredentialParts(t)
	for _, c := range credentialCalls {
		names := append(append([]string(nil), credentialLikeNames...), parts[c.app]...)
		sort.Strings(names)
		for _, pointer := range append([]string{""}, c.objects...) {
			for _, name := range names {
				t.Run(c.app+"/"+c.tool+pointer+"/"+name, func(t *testing.T) {
					r, reqs := gateCall(t, c.app, c.tool, withMember(t, c.args, pointer, name))
					if r.Error != nil || r.Status != 200 {
						t.Fatalf("tools/call answered HTTP %d, JSON-RPC error %+v; want an isError tool result", r.Status, r.Error)
					}
					var res callResult
					if err := json.Unmarshal(r.Result, &res); err != nil {
						t.Fatal(err)
					}
					if !res.IsError || len(reqs) != 0 {
						t.Fatalf("not refused: isError=%v, %d vendor request(s) (first body %q)", res.IsError, len(reqs), firstBody(reqs))
					}
					if !strings.HasPrefix(res.text(), c.tool+" was not called: ") {
						t.Fatalf("refusal %q", res.text())
					}
					if strings.Contains(r.Raw, synthCredValue) {
						t.Fatalf("the refusal repeats the value: %s", r.Raw)
					}
					if pointer != "" && strings.Contains(r.Raw, name) {
						t.Fatalf("the refusal repeats the name %q: %s", name, r.Raw)
					}
				})
			}
		}
	}
}

func firstBody(reqs []recorded) string {
	if len(reqs) == 0 {
		return ""
	}
	return string(reqs[0].Body)
}
