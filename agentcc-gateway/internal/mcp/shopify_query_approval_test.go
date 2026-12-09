package mcp

import (
	"encoding/json"
	"path/filepath"
	"runtime"
	"slices"
	"sort"
	"testing"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
)

const vsShopify = "vs_01M4ZEB9E0J3AADR85Z4T4431S"

// TestShopifyQueryRunsWithoutAnApprovalAndAMutationAsks: Shopify's read-only
// query tool, as the catalog declares it, is added with no approval, so a
// call reaches the upstream; the mutation tool is added behind an approval,
// and a call with none answered never reaches the upstream.
func TestShopifyQueryRunsWithoutAnApprovalAndAMutationAsks(t *testing.T) {
	_, file, _, _ := runtime.Caller(0)
	cat, err := connectors.LoadDir(filepath.Join(filepath.Dir(file), "..", "..", "catalog", "connectors"))
	if err != nil {
		t.Fatal(err)
	}
	app := cat.Records.App("shopify")
	if app == nil {
		t.Fatal("no shopify app in the catalog")
	}
	p := app.Provider("futureagi-rest")
	var names, include, approve []string
	for _, tl := range p.AllTools() {
		names = append(names, tl.Name)
		allowed, approval := catalogAddPolicy(tl, p.Tools.DefaultPosture)
		if allowed {
			include = append(include, "shopify/"+tl.Name)
		}
		if approval {
			approve = append(approve, "shopify/"+tl.Name)
		}
	}
	if !slices.Contains(include, "shopify/shopify_graphql_query") || slices.Contains(approve, "shopify/shopify_graphql_query") {
		t.Fatalf("shopify_graphql_query should run without an approval (include %v, approval %v)", include, approve)
	}
	if !slices.Contains(approve, "shopify/shopify_graphql_mutation") {
		t.Fatalf("shopify_graphql_mutation is not added behind an approval (approval list %v, tools %v)", approve, names)
	}
	sort.Strings(include)

	f := newVSFixture(t, "")
	registerTools(f.Server, "shopify", names...)
	deps := *f.Deps()
	deps.Approvals = connectorApprovals{}
	f.SetDeps(deps)
	reached := map[string][]string{}
	f.hookObserver = func(hook string, cc *CallContext) {
		if hook == hookCheckApproval || hook == hookCallUpstream {
			reached[cc.Tool.ExposedName] = append(reached[cc.Tool.ExposedName], hook)
		}
	}
	vs := map[string]any{"id": vsShopify, "title": "Shopify", "members": []string{"shopify"},
		"access":   map[string]any{"keys": []string{f.principal.KeyID}},
		"tools":    map[string]any{"include": include},
		"approval": map[string]any{"require": "listed", "tools": approve, "validity": "once"}}
	servers := map[string]any{"shopify": map[string]any{"url": "https://connectors.example/shopify/mcp",
		"catalog_ref": "shopify/futureagi-rest@" + p.Version}}
	raw, err := json.Marshal(map[string]any{"mcp": map[string]any{"servers": servers,
		"virtual_servers": map[string]any{"shopify": vs}, "access": map[string]any{"default": "allow"}}})
	if err != nil {
		t.Fatal(err)
	}
	f.cfg = orgConfig(t, string(raw))

	requireApprovalRequired(t, f.callResult(t, "", "shopify__shopify_graphql_mutation", nil), "shopify__shopify_graphql_mutation")
	if slices.Contains(reached["shopify__shopify_graphql_mutation"], hookCallUpstream) {
		t.Fatalf("the mutation tool reached the upstream without an approval: %v", reached["shopify__shopify_graphql_mutation"])
	}
	f.callResult(t, "", "shopify__shopify_graphql_query", nil) // fails upstream (no client), after the approval step
	if !slices.Contains(reached["shopify__shopify_graphql_query"], hookCallUpstream) {
		t.Fatalf("the query tool did not reach the upstream: %v", reached["shopify__shopify_graphql_query"])
	}
}
