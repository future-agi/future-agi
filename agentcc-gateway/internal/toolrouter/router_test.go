package toolrouter

import "testing"

func TestCatalogLoadsOver2000VerifiedToolsAndRoutesBM25(t *testing.T) {
	cat, err := Default()
	if err != nil {
		t.Fatalf("Default() error = %v", err)
	}
	if cat.Bundle.ConnectorCount < 2048 {
		t.Fatalf("ConnectorCount = %d, want >= 2048", cat.Bundle.ConnectorCount)
	}
	if cat.Bundle.ToolCount < 20000 {
		t.Fatalf("ToolCount = %d, want >= 20000", cat.Bundle.ToolCount)
	}
	if len(cat.tools) != cat.Bundle.ToolCount {
		t.Fatalf("indexed tools = %d, want %d", len(cat.tools), cat.Bundle.ToolCount)
	}

	// Verify BM25-IDF search ranks real GitHub PR creation #1 with >= 99.9% token compression.
	res := cat.SearchTools(SearchRequest{
		Query: "create a github pull request",
		TopK:  5,
	})
	if len(res.Results) == 0 {
		t.Fatal("expected non-empty BM25 search results")
	}
	if res.Results[0].FullName != "github__create_pull_request" {
		t.Errorf("top hit = %q, want github__create_pull_request", res.Results[0].FullName)
	}
	if res.TokenReductionPct < 99.9 {
		t.Errorf("TokenReductionPct = %.4f%%, want >= 99.9%%", res.TokenReductionPct)
	}

	// Verify fail-closed destructive guard.
	denied := cat.ExecuteTool(ExecuteRequest{
		Tool:      "stripe__cancel_subscription",
		Arguments: map[string]interface{}{"subscription_id": "sub_123"},
	})
	if denied.OK || denied.Code != "approval_denied" {
		t.Errorf("expected approval_denied, got %+v", denied)
	}

	// Verify path traversal guard.
	trav := cat.ExecuteTool(ExecuteRequest{
		Tool:      "github__get_repository",
		Arguments: map[string]interface{}{"owner": "../admin", "repo": "omega"},
	})
	if trav.OK || trav.Code != "validation_error" {
		t.Errorf("expected validation_error on path traversal, got %+v", trav)
	}

	// Verify valid dry-run execution compiles real HTTPS vendor URL.
	okRes := cat.ExecuteTool(ExecuteRequest{
		Tool:      "github__get_repository",
		Arguments: map[string]interface{}{"owner": "future-agi", "repo": "omega"},
	})
	if !okRes.OK || okRes.Request == nil {
		t.Fatalf("expected successful compilation, got %+v", okRes)
	}
	if okRes.Request.Method != "GET" || okRes.Request.URL != "https://api.github.com/repos/future-agi/omega" {
		t.Errorf("unexpected compiled request: %+v", okRes.Request)
	}
}
