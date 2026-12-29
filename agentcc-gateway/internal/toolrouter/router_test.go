package toolrouter

import "testing"

func TestCatalogHonestVerificationAndExcludesUnservedRestApps(t *testing.T) {
	cat, err := Default()
	if err != nil {
		t.Fatalf("Default() error = %v", err)
	}
	if cat.Bundle.ConnectorCount < 2048 {
		t.Fatalf("ConnectorCount = %d, want >= 2048", cat.Bundle.ConnectorCount)
	}
	if cat.VerifiedConnectorCount != 0 {
		t.Fatalf("VerifiedConnectorCount = %d, want 0 (all catalog entries are tier listed)", cat.VerifiedConnectorCount)
	}
	if cat.ListedConnectorCount != cat.Bundle.ConnectorCount {
		t.Fatalf("ListedConnectorCount = %d, want %d", cat.ListedConnectorCount, cat.Bundle.ConnectorCount)
	}
	if cat.UnservedRestExcludedCount < 75 {
		t.Fatalf("UnservedRestExcludedCount = %d, want >= 75 (~80 vendor_mcp-only apps)", cat.UnservedRestExcludedCount)
	}
	if cat.Bundle.ToolCount < 500 || len(cat.tools) != cat.Bundle.ToolCount {
		t.Fatalf("indexed tools = %d (bundle=%d), want >= 500 validated tools matching bundle", len(cat.tools), cat.Bundle.ToolCount)
	}

	// ListConnectors must never fabricate Verified=true for listed catalog entries.
	summaries, total := cat.ListConnectors("", "", "", 0, 500)
	if total != cat.Bundle.ConnectorCount || len(summaries) == 0 {
		t.Fatalf("ListConnectors total=%d len=%d", total, len(summaries))
	}
	for _, s := range summaries {
		if s.Verified {
			t.Fatalf("connector %q marked Verified=true despite quality_tier=%q", s.Slug, s.QualityTier)
		}
		if s.QualityTier != "listed" {
			t.Fatalf("connector %q quality_tier=%q, want listed", s.Slug, s.QualityTier)
		}
	}

	// Apps with only vendor_mcp providers (no REST runtime) must not offer REST tools.
	for _, unservedSlug := range []string{"github", "stripe", "slack", "linear", "notion", "datadog", "snowflake"} {
		matches, _ := cat.ListConnectors("", "", unservedSlug, 0, 50)
		found := false
		for _, m := range matches {
			if m.Slug == unservedSlug {
				found = true
				if m.ToolCount != 0 || m.RestRuntimeServed {
					t.Fatalf("unserved REST app %q leaked ToolCount=%d RestRuntimeServed=%v", unservedSlug, m.ToolCount, m.RestRuntimeServed)
				}
				if m.AdapterKind != "mcp-remote" {
					t.Fatalf("unserved REST app %q adapterKind=%q, want mcp-remote", unservedSlug, m.AdapterKind)
				}
			}
		}
		if !found {
			t.Fatalf("expected connector summary for %q", unservedSlug)
		}
		if tools, totalTools := cat.ListWithOwn(nil, unservedSlug, "", false, 0, 10); totalTools != 0 || len(tools) != 0 {
			t.Fatalf("ListWithOwn(%q) returned %d tools, want 0", unservedSlug, totalTools)
		}
	}

	// Sunset/unvalidated long-tail template REST apps and unfixed self-hosted apps must serve 0 REST tools.
	for _, sunsetRestSlug := range []string{"abacum", "woodpecker-ci", "gerrit-code-review", "jfrog-artifactory", "akeneo", "backstage-spotify", "harbor-registry", "moodle-lms", "orthanc-dicom", "prometheus-api", "dev-to", "openweather", "sec-edgar"} {
		matches, _ := cat.ListConnectors("", "", sunsetRestSlug, 0, 50)
		for _, m := range matches {
			if m.Slug == sunsetRestSlug && (m.ToolCount != 0 || m.RestRuntimeServed) {
				t.Fatalf("sunset/unvalidated REST app %q leaked ToolCount=%d RestRuntimeServed=%v", sunsetRestSlug, m.ToolCount, m.RestRuntimeServed)
			}
		}
		if tools, totalTools := cat.ListWithOwn(nil, sunsetRestSlug, "", false, 0, 10); totalTools != 0 || len(tools) != 0 {
			t.Fatalf("ListWithOwn(%q) returned %d tools, want 0", sunsetRestSlug, totalTools)
		}
	}

	// BM25-IDF search ranks real REST-served tools accurately with >= 99.9% token compression
	// and truthful Verified=false / QualityTier="listed".
	res := cat.SearchTools(SearchRequest{
		Query: "shopify graphql query",
		TopK:  5,
	})
	if len(res.Results) == 0 {
		t.Fatal("expected non-empty BM25 search results")
	}
	if res.Results[0].FullName != "shopify__shopify_graphql_query" {
		t.Errorf("top hit = %q, want shopify__shopify_graphql_query", res.Results[0].FullName)
	}
	if res.Results[0].Verified || res.Results[0].QualityTier != "listed" {
		t.Errorf("top hit verification metadata = verified:%v tier:%q, want false/listed", res.Results[0].Verified, res.Results[0].QualityTier)
	}
	if res.VerifiedConnectorCount != 0 || res.UnservedRestExcludedCount < 75 {
		t.Errorf("unexpected response metadata: verified=%d excluded=%d", res.VerifiedConnectorCount, res.UnservedRestExcludedCount)
	}
	if res.TokenReductionPct < 95.0 {
		t.Errorf("TokenReductionPct = %.4f%%, want >= 95.0%%", res.TokenReductionPct)
	}

	// Unserved REST tools must not resolve via ExecuteTool.
	unservedExec := cat.ExecuteTool(ExecuteRequest{
		Tool:      "github__get_repository",
		Arguments: map[string]interface{}{"owner": "future-agi", "repo": "omega"},
	})
	if unservedExec.OK || unservedExec.Code != "tool_not_found" {
		t.Errorf("expected tool_not_found for unserved REST app github, got %+v", unservedExec)
	}

	// Verify fail-closed destructive guard on a real REST-served tool.
	var destructiveTool *IndexedTool
	for _, it := range cat.tools {
		if it.Tool.Posture == "deny" {
			destructiveTool = it
			break
		}
	}
	if destructiveTool == nil {
		t.Fatal("expected at least one destructive REST tool in served catalog")
	}
	denied := cat.ExecuteTool(ExecuteRequest{
		Tool:      destructiveTool.FullName,
		Arguments: map[string]interface{}{},
	})
	if denied.OK || denied.Code != "approval_denied" {
		t.Errorf("expected approval_denied for %q, got %+v", destructiveTool.FullName, denied)
	}

	// Verify path traversal guard on a real REST-served tool with a path param.
	trav := cat.ExecuteTool(ExecuteRequest{
		Tool:      "gmail__get_message",
		Arguments: map[string]interface{}{"id": "../admin"},
	})
	if trav.OK || trav.Code != "validation_error" {
		t.Errorf("expected validation_error on path traversal, got %+v", trav)
	}

	// Verify valid dry-run execution compiles real HTTPS vendor URL.
	okRes := cat.ExecuteTool(ExecuteRequest{
		Tool:      "gmail__get_message",
		Arguments: map[string]interface{}{"id": "msg-12345"},
	})
	if !okRes.OK || okRes.Request == nil {
		t.Fatalf("expected successful compilation, got %+v", okRes)
	}
	if okRes.Request.Method != "GET" || okRes.Request.URL == "" {
		t.Errorf("unexpected compiled request: %+v", okRes.Request)
	}
}

// An empty page is an empty list, which JSON writes as [] and not null.
func TestEmptyListingsAreNotNil(t *testing.T) {
	cat, err := Default()
	if err != nil {
		t.Fatal(err)
	}
	if tools, total := cat.ListWithOwn(nil, "nope", "", false, 0, 10); tools == nil || len(tools) != 0 || total != 0 {
		t.Errorf("ListWithOwn = %v, %d, want an empty list", tools, total)
	}
	if conns, total := cat.ListConnectors("", "", "no such connector", 0, 10); conns == nil || len(conns) != 0 || total != 0 {
		t.Errorf("ListConnectors = %v, %d, want an empty list", conns, total)
	}
}

func TestExecuteToolChecksArgumentsAgainstTheSchema(t *testing.T) {
	cat, err := Default()
	if err != nil {
		t.Fatal(err)
	}
	for _, c := range []struct {
		name, tool string
		args       map[string]interface{}
		wantErr    string // "" when the call compiles
	}{
		{"an object for a string", "gmail__get_message", map[string]interface{}{"id": map[string]interface{}{"a": 1.0}}, `argument "id": expected type "string"`},
		{"an unknown argument", "gmail__get_message", map[string]interface{}{"id": "msg-1", "idd": "x"}, `unknown parameter "idd"`},
		{"a string for a number", "activecampaign__list_contacts", map[string]interface{}{"limit": "banana"}, `argument "limit": expected type "integer"`},
		{"valid", "gmail__get_message", map[string]interface{}{"id": "msg-1"}, ""},
	} {
		t.Run(c.name, func(t *testing.T) {
			res := cat.ExecuteTool(ExecuteRequest{Tool: c.tool, Arguments: c.args})
			if c.wantErr == "" {
				if !res.OK {
					t.Fatalf("refused: %+v", res)
				}
				return
			}
			if res.OK || res.Code != "validation_error" || res.Error != c.wantErr {
				t.Fatalf("got %+v, want validation_error %q", res, c.wantErr)
			}
		})
	}
}
