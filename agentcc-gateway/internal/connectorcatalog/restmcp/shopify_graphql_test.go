package restmcp

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

const (
	shopHeader   = "X-Shopify-Shop-URL"
	shopURL      = "https://acme.myshopify.com"
	shopToken    = "shpat_synthetic0123456789abcdef"
	shopGraphQL  = "/admin/api/2026-10/graphql.json"
	shopQueryTl  = "shopify_graphql_query"
	shopMutateTl = "shopify_graphql_mutation"
)

func shopifyApp(t *testing.T) *App {
	t.Helper()
	cat, err := connectors.LoadDir(repoPath(t, "agentcc-gateway/catalog/connectors"))
	if err != nil {
		t.Fatal(err)
	}
	return compileOne(t, cat.Records, "shopify")
}

func callShopify(rt *runtimeUnder, t *testing.T, tool, document string) rpcReply {
	t.Helper()
	args, _ := json.Marshal(map[string]any{"body": map[string]any{"query": document}})
	body := `{"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"` + tool + `","arguments":` + string(args) + `}}`
	return rt.post(t, "/shopify/mcp", body, "MCP-Protocol-Version", "2025-11-25",
		"X-Shopify-Access-Token", shopToken, shopHeader, shopURL)
}

// TestShopifyIsARestProviderWithTwoCuratedTools: the record is an untrusted
// REST provider that takes the shop's own host, with a read-only query tool
// and a destructive mutation tool.
func TestShopifyIsARestProviderWithTwoCuratedTools(t *testing.T) {
	cat, err := connectors.LoadDir(repoPath(t, "agentcc-gateway/catalog/connectors"))
	if err != nil {
		t.Fatal(err)
	}
	app := cat.Records.App("shopify")
	if app == nil {
		t.Fatal("no shopify app in the catalog")
	}
	p := app.Provider("futureagi-rest")
	if p == nil || p.Kind != manifest.KindREST || p.Trusted {
		t.Fatalf("shopify must be an untrusted futureagi-rest provider, got %+v", p)
	}
	if p.Tools.DefaultPosture != "ask" {
		t.Errorf("defaultPosture = %q, want ask", p.Tools.DefaultPosture)
	}
	var selector, secret int
	for _, part := range p.Auth.CredentialParts {
		switch {
		case part.Kind == "host_selector":
			selector++
			if len(part.Hosts) != 1 || part.Hosts[0] != "myshopify.com" {
				t.Errorf("host selector hosts = %v, want [myshopify.com]", part.Hosts)
			}
		case part.Secret && part.Name == "X-Shopify-Access-Token":
			secret++
		}
	}
	if selector != 1 || secret != 1 {
		t.Errorf("want one host selector and the X-Shopify-Access-Token secret, got %d and %d", selector, secret)
	}
	names := map[string]manifest.Tool{}
	for _, tool := range p.AllTools() {
		names[tool.Name] = tool
	}
	if len(names) != 2 || names[shopQueryTl].Name == "" || names[shopMutateTl].Name == "" {
		t.Fatalf("want exactly %s and %s, got %v", shopQueryTl, shopMutateTl, names)
	}
	if !names[shopMutateTl].Annotations.DestructiveHint || names[shopMutateTl].Annotations.ReadOnlyHint {
		t.Errorf("the mutation tool must be destructive and not read-only: %+v", names[shopMutateTl].Annotations)
	}
	if !names[shopQueryTl].Annotations.ReadOnlyHint {
		t.Errorf("the query tool must be read-only: %+v", names[shopQueryTl].Annotations)
	}
}

// TestShopifyQueryToolRunsWithoutAnApprovalAndTheMutationToolAsks: the query
// tool is read-only and its posture is auto, so a query returns its data with
// no approval; that is safe because its input schema names the query
// operation type, which makes the runtime refuse any other document. The
// mutation tool is destructive and asks first.
func TestShopifyQueryToolRunsWithoutAnApprovalAndTheMutationToolAsks(t *testing.T) {
	cat, err := connectors.LoadDir(repoPath(t, "agentcc-gateway/catalog/connectors"))
	if err != nil {
		t.Fatal(err)
	}
	p := cat.Records.App("shopify").Provider("futureagi-rest")
	for _, tool := range p.AllTools() {
		var root struct {
			Operation string `json:"x-graphqlOperation"`
		}
		if err := json.Unmarshal(tool.InputSchema, &root); err != nil {
			t.Fatalf("%s: input schema: %v", tool.Name, err)
		}
		posture := tool.EffectivePosture(p.Tools.DefaultPosture)
		switch tool.Name {
		case shopQueryTl:
			if posture != manifest.PostureAuto {
				t.Errorf("%s posture = %q, want auto: a read-only query must run without an approval", tool.Name, posture)
			}
			if root.Operation != "query" {
				t.Errorf("%s x-graphqlOperation = %q, want query: only that makes the runtime refuse a mutation", tool.Name, root.Operation)
			}
		case shopMutateTl:
			if posture != manifest.PostureAsk {
				t.Errorf("%s posture = %q, want ask", tool.Name, posture)
			}
			if root.Operation != "mutation" {
				t.Errorf("%s x-graphqlOperation = %q, want mutation", tool.Name, root.Operation)
			}
		}
	}
}

// TestShopifyChecksAKeyWithAReadOnlyShopQuery: the record's verify tool is
// the query tool, called with the fixed query { shop { name } }; the runtime
// accepts those arguments and sends that query, and only it, to the shop's
// own host, so a key the shop refuses is refused at add.
func TestShopifyChecksAKeyWithAReadOnlyShopQuery(t *testing.T) {
	cat, err := connectors.LoadDir(repoPath(t, "agentcc-gateway/catalog/connectors"))
	if err != nil {
		t.Fatal(err)
	}
	p := cat.Records.App("shopify").Provider("futureagi-rest")
	v := p.Auth.Verify
	if v == nil || v.Tool != shopQueryTl {
		t.Fatalf("auth.verify = %+v, want the tool %s", v, shopQueryTl)
	}
	app := shopifyApp(t)
	shop := newVendorFake(t, jsonAnswer(200, map[string]any{"data": map[string]any{"shop": map[string]any{"name": "Acme"}}}))
	rt := startRuntime(t, []*App{app}, map[string]string{shopURL: shop.URL})
	body := `{"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"` + v.Tool + `","arguments":` + string(v.Arguments) + `}}`
	r := rt.post(t, "/shopify/mcp", body, "MCP-Protocol-Version", "2025-11-25",
		"X-Shopify-Access-Token", shopToken, shopHeader, shopURL)
	if res := decodeCall(t, r); res.IsError {
		t.Fatalf("the verify call failed: %s", res.text())
	}
	reqs := shop.requests()
	if len(reqs) != 1 || reqs[0].Method != "POST" || reqs[0].Path != shopGraphQL {
		t.Fatalf("the verify call sent %d requests (%+v), want one POST %s", len(reqs), reqs, shopGraphQL)
	}
	var sent map[string]any
	if err := json.Unmarshal(reqs[0].Body, &sent); err != nil || len(sent) != 1 || sent["query"] != "{ shop { name } }" {
		t.Errorf("the verify call's body was %s, want only the query { shop { name } }", reqs[0].Body)
	}
}

// TestShopifySendsOnlyToTheShopsOwnHost: a query goes to the host the
// connection names, at the pinned API version path, with the access token in
// X-Shopify-Access-Token, and the host setting is not forwarded.
func TestShopifySendsOnlyToTheShopsOwnHost(t *testing.T) {
	app := shopifyApp(t)
	shop := newVendorFake(t, jsonAnswer(200, map[string]any{"data": map[string]any{"shop": map[string]any{"name": "Acme"}}}))
	other := newVendorFake(t, jsonAnswer(200, map[string]any{}))
	rt := startRuntime(t, []*App{app}, map[string]string{shopURL: shop.URL, "https://your-store.myshopify.com": other.URL})
	r := callShopify(rt, t, shopQueryTl, "{ shop { name } }")
	if res := decodeCall(t, r); res.IsError {
		t.Fatalf("the call failed: %s", res.text())
	}
	reqs := shop.requests()
	if len(reqs) != 1 || len(other.requests()) != 0 {
		t.Fatalf("shop host got %d requests and the placeholder host %d, want 1 and 0", len(reqs), len(other.requests()))
	}
	if reqs[0].Method != "POST" || reqs[0].Path != shopGraphQL {
		t.Errorf("request was %s %s, want POST %s", reqs[0].Method, reqs[0].Path, shopGraphQL)
	}
	if got := reqs[0].Header.Get("X-Shopify-Access-Token"); got != shopToken {
		t.Errorf("the access token reached the shop as %q", got)
	}
	if got := reqs[0].Header.Get(shopHeader); got != "" {
		t.Errorf("the host setting was forwarded: %q", got)
	}
	var sent struct {
		Query string `json:"query"`
	}
	if err := json.Unmarshal(reqs[0].Body, &sent); err != nil || sent.Query != "{ shop { name } }" {
		t.Errorf("the body was %s", reqs[0].Body)
	}
}

// TestShopifyRefusesAHostOutsideMyshopify: a connection that names another
// domain gets no request.
func TestShopifyRefusesAHostOutsideMyshopify(t *testing.T) {
	app := shopifyApp(t)
	fake := newVendorFake(t, jsonAnswer(200, map[string]any{}))
	rt := startRuntime(t, []*App{app}, map[string]string{"https://acme.example.com": fake.URL, shopURL: fake.URL})
	args, _ := json.Marshal(map[string]any{"body": map[string]any{"query": "{ shop { name } }"}})
	body := `{"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"` + shopQueryTl + `","arguments":` + string(args) + `}}`
	r := rt.post(t, "/shopify/mcp", body, "MCP-Protocol-Version", "2025-11-25",
		"X-Shopify-Access-Token", shopToken, shopHeader, "https://acme.example.com")
	if r.Error == nil {
		t.Fatalf("a host outside myshopify.com was served: %s", r.Raw)
	}
	if strings.Contains(r.Raw, "acme.example.com") {
		t.Errorf("the refusal repeats the host: %s", r.Raw)
	}
	if n := len(fake.requests()); n != 0 {
		t.Fatalf("%d requests went out", n)
	}
}

var shopifyDocuments = []struct {
	name, doc string
	// kind is what the document is: "query", "mutation" or "subscription",
	// or "mixed" when it holds a mutation next to a query.
	kind string
}{
	{"shorthand query", `{ shop { name } }`, "query"},
	{"named query with variables", `query Products($n: Int!) { products(first: $n) { edges { node { id } } } }`, "query"},
	{"query with a fragment", `query { shop { ...F } } fragment F on Shop { name }`, "query"},
	{"comment names a mutation", "# mutation { x }\n{ shop { name } }", "query"},
	{"string argument names a mutation", `{ products(first: 1, query: "mutation { x }") { edges { node { id } } } }`, "query"},
	{"block string names a mutation", "{ products(first: 1, query: \"\"\"\nmutation {\n\"\"\") { edges { node { id } } } }", "query"},
	{"field named mutation", `{ shop { mutation } }`, "query"},
	{"mutation", `mutation { productCreate(input: {title: "x"}) { product { id } } }`, "mutation"},
	{"named mutation after a comment", "# hi\n  ,\nmutation Make { productCreate(input: {title: \"x\"}) { product { id } } }", "mutation"},
	{"mutation with a BOM and commas", "\ufeff,,mutation Make($i: ProductInput!) { productCreate(input: $i) { product { id } } }", "mutation"},
	{"subscription", `subscription { shop { name } }`, "subscription"},
	{"query then mutation", `query A { shop { name } } mutation B { productDelete(input: {id: "gid://shopify/Product/1"}) { deletedProductId } }`, "mixed"},
	{"mutation then query", `mutation B { productDelete(input: {id: "gid://shopify/Product/1"}) { deletedProductId } } query A { shop { name } }`, "mixed"},
	{"mutation after a string with a brace", `query A { products(first: 1, query: "}") { edges { node { id } } } } mutation B { productCreate(input: {title: "x"}) { product { id } } }`, "mixed"},
	{"query then subscription", `query A { shop { name } } subscription S { shop { name } }`, "mixed"},
	{"escaped quote in a string then a mutation", `{ products(first: 1, query: "a\"b") { edges { node { id } } } } mutation M { productDelete(input: {id: "x"}) { deletedProductId } }`, "mixed"},
	{"escaped quote in a string, query only", `{ products(first: 1, query: "a\"} mutation { x }") { edges { node { id } } } }`, "query"},
	{"escaped triple quote in a block string then a mutation", "{ products(first: 1, query: \"\"\"x \\\"\"\" y\"\"\") { edges { node { id } } } } mutation M { productDelete(input: {id: \"x\"}) { deletedProductId } }", "mixed"},
	{"two mutations", `mutation A { productCreate(input: {title: "a"}) { product { id } } } mutation B { productCreate(input: {title: "b"}) { product { id } } }`, "mutation"},
	{"not a document", `this is not graphql`, "invalid"},
	{"empty document", ``, "invalid"},
	{"unbalanced braces", `query { shop { name }`, "invalid"},
}

// TestShopifyQueryToolRefusesEveryNonQueryDocument: the operation type is
// read from the document's own structure, so a mutation or subscription is
// refused before any request is made, whatever comments or strings say.
func TestShopifyQueryToolRefusesEveryNonQueryDocument(t *testing.T) {
	app := shopifyApp(t)
	for _, c := range shopifyDocuments {
		t.Run(c.name, func(t *testing.T) {
			fake := newVendorFake(t, jsonAnswer(200, map[string]any{"data": map[string]any{}}))
			rt := startRuntime(t, []*App{app}, map[string]string{shopURL: fake.URL})
			res := decodeCall(t, callShopify(rt, t, shopQueryTl, c.doc))
			sent := len(fake.requests())
			if c.kind == "query" {
				if res.IsError || sent != 1 {
					t.Fatalf("a query was refused (isError=%v, %d requests): %s", res.IsError, sent, res.text())
				}
				return
			}
			if !res.IsError || sent != 0 {
				t.Fatalf("a %s document ran through the query tool (isError=%v, %d requests)", c.kind, res.IsError, sent)
			}
			if strings.Contains(res.text(), shopToken) {
				t.Errorf("the refusal carries the token")
			}
		})
	}
}

// TestShopifyMutationToolRunsOnlyMutations: it refuses a query, a
// subscription and a document that also holds a query or a subscription.
func TestShopifyMutationToolRunsOnlyMutations(t *testing.T) {
	app := shopifyApp(t)
	for _, c := range shopifyDocuments {
		t.Run(c.name, func(t *testing.T) {
			fake := newVendorFake(t, jsonAnswer(200, map[string]any{"data": map[string]any{}}))
			rt := startRuntime(t, []*App{app}, map[string]string{shopURL: fake.URL})
			res := decodeCall(t, callShopify(rt, t, shopMutateTl, c.doc))
			sent := len(fake.requests())
			if c.kind == "mutation" {
				if res.IsError || sent != 1 {
					t.Fatalf("a mutation was refused (isError=%v, %d requests): %s", res.IsError, sent, res.text())
				}
				return
			}
			if !res.IsError || sent != 0 {
				t.Fatalf("a %s document ran through the mutation tool (isError=%v, %d requests)", c.kind, res.IsError, sent)
			}
		})
	}
}

// TestShopifyBodyIsSentAsCheckedOrNotAtAll: the runtime sends the document it
// read, so a body that a vendor could read differently from the runtime (a key
// given twice, a key beyond query and variables, a query that is not a
// string) is refused before any request is made.
func TestShopifyBodyIsSentAsCheckedOrNotAtAll(t *testing.T) {
	app := shopifyApp(t)
	for name, body := range map[string]string{
		"query given twice":          `{"query":"{ shop { name } }","query":"mutation { productDelete(input: {id: \"x\"}) { deletedProductId } }"}`,
		"operationName":              `{"query":"{ shop { name } }","operationName":"Other"}`,
		"extensions":                 `{"query":"{ shop { name } }","extensions":{"persistedQuery":{"version":1}}}`,
		"query is not a string":      `{"query":["{ shop { name } }"]}`,
		"variables is not an object": `{"query":"{ shop { name } }","variables":"x"}`,
		"no query":                   `{"variables":{"a":1}}`,
	} {
		t.Run(name, func(t *testing.T) {
			fake := newVendorFake(t, jsonAnswer(200, map[string]any{"data": map[string]any{}}))
			rt := startRuntime(t, []*App{app}, map[string]string{shopURL: fake.URL})
			msg := `{"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"` + shopQueryTl + `","arguments":{"body":` + body + `}}}`
			r := rt.post(t, "/shopify/mcp", msg, "MCP-Protocol-Version", "2025-11-25",
				"X-Shopify-Access-Token", shopToken, shopHeader, shopURL)
			if res := decodeCall(t, r); !res.IsError {
				t.Fatalf("the body was served: %s", res.text())
			}
			if n := len(fake.requests()); n != 0 {
				t.Fatalf("%d requests went out", n)
			}
		})
	}
	t.Run("variables are sent as given", func(t *testing.T) {
		fake := newVendorFake(t, jsonAnswer(200, map[string]any{"data": map[string]any{}}))
		rt := startRuntime(t, []*App{app}, map[string]string{shopURL: fake.URL})
		msg := `{"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"` + shopQueryTl + `","arguments":{"body":{"query":"query($n:Int!){ products(first:$n){ edges { node { id } } } }","variables":{"n":3}}}}}`
		r := rt.post(t, "/shopify/mcp", msg, "MCP-Protocol-Version", "2025-11-25",
			"X-Shopify-Access-Token", shopToken, shopHeader, shopURL)
		if res := decodeCall(t, r); res.IsError {
			t.Fatalf("refused: %s", res.text())
		}
		reqs := fake.requests()
		if len(reqs) != 1 {
			t.Fatalf("%d requests", len(reqs))
		}
		var sent struct {
			Query     string         `json:"query"`
			Variables map[string]any `json:"variables"`
		}
		if err := json.Unmarshal(reqs[0].Body, &sent); err != nil || sent.Variables["n"] != float64(3) || !strings.HasPrefix(sent.Query, "query($n") {
			t.Errorf("the body was %s", reqs[0].Body)
		}
	})
}
