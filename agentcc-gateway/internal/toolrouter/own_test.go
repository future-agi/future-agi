package toolrouter

import (
	"slices"
	"testing"
)

func ownTool(server, name, description string, readOnly bool) OwnTool {
	return OwnTool{Name: server + "__" + name, Server: server, Spec: ToolSpec{Name: server + "__" + name, Description: description, Annotations: ToolAnnotations{ReadOnlyHint: readOnly}}}
}

// orchard is a company with tool servers of its own, and one app of the catalog.
var orchard = []OwnTool{
	ownTool("stock", "read_stock", "How many pieces of an article are in stock in each warehouse.", true),
	ownTool("stock", "adjust_stock", "Change the number of pieces of an article after a count.", false),
	ownTool("tickets", "close_ticket", "Close a support ticket.", false),
	ownTool("billing", "refund_payment", "Refund a payment of a customer, whole or in part.", false),
	ownTool("billing", "list_unpaid_invoices", "List the invoices that are not paid yet.", true),
	ownTool("shopify", "cancel_order", "Cancel an order and refund it.", false),
}

func names(hits []SearchHit) (out []string) {
	for _, h := range hits {
		out = append(out, h.FullName)
	}
	return out
}

func TestTheCallersOwnToolsAreFoundFirst(t *testing.T) {
	c, err := Default()
	if err != nil {
		t.Fatal(err)
	}
	for query, want := range map[string]string{
		"read how many pieces are in stock":         "stock__read_stock",
		"change the number of pieces after a count": "stock__adjust_stock",
		"close a support ticket":                    "tickets__close_ticket",
		"refund a payment of a customer":            "billing__refund_payment",
		"list the invoices that are not paid yet":   "billing__list_unpaid_invoices",
		"billing__refund_payment":                   "billing__refund_payment",
	} {
		resp := c.SearchWithOwn(SearchRequest{Query: query}, orchard)
		if got := names(resp.Results); len(got) == 0 || len(got) > 8 || got[0] != want {
			t.Errorf("%q found %v, want %s first and at most 8", query, got, want)
		}
		seen := map[string]bool{}
		for i, h := range resp.Results {
			mine := slices.ContainsFunc(orchard, func(o OwnTool) bool { return o.Name == h.FullName })
			if h.Callable != mine {
				t.Errorf("%q: %s is callable=%v, want %v", query, h.FullName, h.Callable, mine)
			}
			if seen[h.FullName] {
				t.Errorf("%q names %s twice", query, h.FullName)
			}
			seen[h.FullName] = true
			if i > 0 && h.Score > resp.Results[i-1].Score {
				t.Errorf("%q: the scores do not go down at %s", query, h.FullName)
			}
		}
		if resp.OwnToolCount != len(orchard) {
			t.Errorf("own_tool_count = %d", resp.OwnToolCount)
		}
	}
}

// What has nothing to do with the question stays away, and the catalog is searched
// as before.
func TestTheCatalogIsStillSearched(t *testing.T) {
	c, _ := Default()
	req := SearchRequest{Query: "translate a document with deepl", TopK: 5}
	plain, with := c.SearchTools(req), c.SearchWithOwn(req, orchard)
	if len(plain.Results) == 0 || !slices.Equal(names(plain.Results), names(with.Results)) {
		t.Errorf("with own tools that do not match: %v, without: %v", names(with.Results), names(plain.Results))
	}
	none := c.SearchWithOwn(req, nil)
	if !slices.Equal(names(none.Results), names(plain.Results)) || none.RoutedTokens != plain.RoutedTokens || none.TokenReductionPct != plain.TokenReductionPct {
		t.Errorf("without own tools the answer changed: %+v", none)
	}
}

// A search without a match is an empty list (JSON [], not null), as it is without
// own tools.
func TestASearchWithoutAMatchIsAnEmptyList(t *testing.T) {
	c, _ := Default()
	one := orchard[3:4]
	for name, req := range map[string]SearchRequest{
		"no match":                {Query: "qqqq", TopK: 50},
		"no match in a vertical":  {Query: "qqqq", Vertical: "finance"},
		"only what is left out":   {Query: "billing__refund_payment qqqq", ReadOnlyOnly: true, AllowedConnectors: []string{"billing"}},
		"a vertical without tool": {Query: "qqqq", Vertical: "no-such-vertical"},
	} {
		if got := c.SearchWithOwn(req, one).Results; got == nil || len(got) != 0 {
			t.Errorf("%s: %#v, want an empty list that is not nil", name, got)
		}
	}
}

func TestOwnToolsKeepToTheFiltersOfASearch(t *testing.T) {
	c, _ := Default()
	for name, tc := range map[string]struct {
		req  SearchRequest
		want []string
	}{
		"read only":    {SearchRequest{Query: "stock pieces", ReadOnlyOnly: true}, []string{"stock__read_stock"}},
		"one server":   {SearchRequest{Query: "refund", AllowedConnectors: []string{"billing"}}, []string{"billing__refund_payment"}},
		"a vertical":   {SearchRequest{Query: "refund a payment", Vertical: "finance"}, nil},
		"the best one": {SearchRequest{Query: "refund a payment", TopK: 1}, []string{"billing__refund_payment"}},
	} {
		var mine []string
		for _, h := range c.SearchWithOwn(tc.req, orchard).Results {
			if h.Callable {
				mine = append(mine, h.FullName)
			}
		}
		if !slices.Equal(mine, tc.want) {
			t.Errorf("%s: own tools %v, want %v", name, mine, tc.want)
		}
	}
}

func TestAListHasTheCallersOwnToolsFirst(t *testing.T) {
	c, _ := Default()
	all, total := c.ListWithOwn(orchard, "", "", false, 0, 500)
	if want := c.Bundle.ToolCount + len(orchard) - 1; total != want { // shopify__cancel_order is in both
		t.Errorf("total = %d, want %d", total, want)
	}
	for i, tool := range all {
		if tool.Callable != (i < len(orchard)) {
			t.Fatalf("%d: %s is callable=%v", i, tool.FullName, tool.Callable)
		}
	}
	if stock, n := c.ListWithOwn(orchard, "stock", "", false, 0, 0); n != 2 || len(stock) != 2 || !stock[0].Callable {
		t.Errorf("the tools of the server stock: %d of %d", len(stock), n)
	}
	first, _ := c.ListWithOwn(orchard, "", "", false, 0, 4)
	second, _ := c.ListWithOwn(orchard, "", "", false, 4, 4)
	if first[3].FullName != all[3].FullName || second[0].FullName != all[4].FullName || second[3].FullName != all[7].FullName {
		t.Error("two pages are not the list")
	}
	if past, n := c.ListWithOwn(orchard, "", "", false, 100000, 10); past == nil || len(past) != 0 || n != total {
		t.Errorf("a page past the end: %v of %d", past, n)
	}
	if none, n := c.ListWithOwn(nil, "gmail", "", false, 0, 10); n == 0 || none[0].Callable {
		t.Error("without own tools the catalog is not listed as before")
	}
}
