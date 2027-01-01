package restmcp

import (
	"strings"
	"testing"
)

func TestQuickBooksRealmHeaderRoutesCompanyInfoAndNeverLeaks(t *testing.T) {
	fake := newVendorFake(t, jsonAnswer(200, map[string]any{"CompanyInfo": map[string]any{}}))
	app := compileOne(t, mustRepoCatalog(t), "quickbooks")
	rt := startRuntime(t, []*App{app}, map[string]string{"https://quickbooks.api.intuit.com": fake.URL})

	for _, args := range []string{`{}`, `null`} {
		t.Run(args, func(t *testing.T) {
			body := `{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"get_company_info","arguments":` + args + `}}`
			res := decodeCall(t, rt.post(t, "/quickbooks/mcp", body, "MCP-Protocol-Version", "2025-11-25", "Authorization", "Bearer "+testToken, "X-Agentcc-QuickBooks-RealmId", "123456789"))
			if res.IsError {
				t.Fatalf("call failed: %s", res.text())
			}
			reqs := fake.requests()
			req := reqs[len(reqs)-1]
			if req.Path != "/v3/company/123456789/companyinfo/123456789" {
				t.Fatalf("path %q", req.Path)
			}
			for name := range req.Header {
				if strings.EqualFold(name, "X-Agentcc-QuickBooks-RealmId") {
					t.Fatalf("internal realm header leaked as %q", name)
				}
			}
		})
	}
}

func TestNonQuickBooksBearerDoesNotCopyRealmHeader(t *testing.T) {
	fake := newVendorFake(t, jsonAnswer(200, map[string]any{"data": []any{}}))
	app := compileOne(t, mustRepoCatalog(t), "salesloft")
	rt := startRuntime(t, []*App{app}, map[string]string{"https://api.salesloft.com": fake.URL})
	body := `{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"create_person","arguments":{"body":{"email_address":"a@example.com"}}}}`
	res := decodeCall(t, rt.post(t, "/salesloft/mcp", body, "MCP-Protocol-Version", "2025-11-25", "Authorization", "Bearer "+testToken, "X-Agentcc-QuickBooks-RealmId", "123456789"))
	if res.IsError {
		t.Fatalf("call failed: %s", res.text())
	}
	req := fake.requests()[0]
	for name := range req.Header {
		if strings.EqualFold(name, "X-Agentcc-QuickBooks-RealmId") {
			t.Fatalf("internal realm header leaked as %q", name)
		}
	}
}

func TestQuickBooksRealmPathTraversalIsBlockedOrEscaped(t *testing.T) {
	fake := newVendorFake(t, jsonAnswer(200, map[string]any{"CompanyInfo": map[string]any{}}))
	app := compileOne(t, mustRepoCatalog(t), "quickbooks")
	rt := startRuntime(t, []*App{app}, map[string]string{"https://quickbooks.api.intuit.com": fake.URL})
	for _, realm := range []string{"..", "../../x"} {
		t.Run(realm, func(t *testing.T) {
			body := `{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"get_company_info","arguments":{"realmId":"` + realm + `"}}}`
			before := len(fake.requests())
			res := decodeCall(t, rt.post(t, "/quickbooks/mcp", body, "MCP-Protocol-Version", "2025-11-25", "Authorization", "Bearer "+testToken))
			reqs := fake.requests()
			if realm == ".." {
				if !res.IsError || len(reqs) != before {
					t.Fatalf("dot traversal was not blocked: error=%v requests=%d", res.IsError, len(reqs)-before)
				}
				return
			}
			if len(reqs) != before+1 {
				t.Fatalf("escaped traversal made %d requests", len(reqs)-before)
			}
			path := reqs[len(reqs)-1].Path
			if strings.Contains(path, "/../") || !strings.Contains(path, "%2F") {
				t.Fatalf("unsafe traversal path %q", path)
			}
		})
	}
}
