package server

import (
	"encoding/json"
	"fmt"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"net/http"
	"net/http/httptest"
	"sort"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/toolrouter"
)

func TestGatewayToolsRoutesListSearchExecute(t *testing.T) {
	s := &Server{}

	// 1. GET /v1/tools (REST-served connector gmail has tools; vendor_mcp-only github has 0 REST tools)
	listReq := httptest.NewRequest(http.MethodGet, "/v1/tools?connector=gmail&limit=10&connectors_limit=25", nil)
	listRec := httptest.NewRecorder()
	s.handleListTools(listRec, listReq)
	if listRec.Code != http.StatusOK {
		t.Fatalf("GET /v1/tools status = %d, want 200", listRec.Code)
	}
	var listBody struct {
		ConnectorCount  int              `json:"connector_count"`
		TotalConnectors int              `json:"totalConnectors"`
		ToolCount       int              `json:"tool_count"`
		TotalTools      int              `json:"totalTools"`
		TotalMatched    int              `json:"total_matched"`
		VerticalCounts  map[string]int   `json:"verticalCounts"`
		Connectors      []map[string]any `json:"connectors"`
	}
	if err := json.Unmarshal(listRec.Body.Bytes(), &listBody); err != nil {
		t.Fatalf("decode /v1/tools: %v", err)
	}
	if listBody.ConnectorCount < 2048 || listBody.TotalConnectors != listBody.ConnectorCount {
		t.Fatalf("GET /v1/tools connector_count = %d (totalConnectors %d), want >= 2048", listBody.ConnectorCount, listBody.TotalConnectors)
	}
	if listBody.ToolCount < 500 || listBody.TotalTools != listBody.ToolCount {
		t.Fatalf("GET /v1/tools tool_count = %d (totalTools %d), want >= 500 validated tools", listBody.ToolCount, listBody.TotalTools)
	}
	if len(listBody.VerticalCounts) < 25 {
		t.Fatalf("GET /v1/tools verticalCounts len = %d, want >= 25", len(listBody.VerticalCounts))
	}
	if len(listBody.Connectors) != 25 {
		t.Fatalf("GET /v1/tools paginated connectors len = %d, want 25", len(listBody.Connectors))
	}
	if listBody.TotalMatched < 1 {
		t.Fatalf("GET /v1/tools?connector=gmail total_matched = %d, want >= 1", listBody.TotalMatched)
	}

	// 2. POST /v1/tools/search (+ p95 < 25ms latency proof over 100 queries)
	searchQueries := []string{
		"shopify graphql query",
		"list s3 buckets storage",
		"create calendar event meeting",
		"send email notification",
		"query database records",
	}
	var latMs []float64
	for i := 0; i < 100; i++ {
		q := searchQueries[i%len(searchQueries)]
		searchReq := httptest.NewRequest(http.MethodPost, "/v1/tools/search", strings.NewReader(`{"query":"`+q+`","top_k":5}`))
		searchRec := httptest.NewRecorder()
		t0 := time.Now()
		s.handleSearchTools(searchRec, searchReq)
		latMs = append(latMs, float64(time.Since(t0).Microseconds())/1000.0)
		if searchRec.Code != http.StatusOK {
			t.Fatalf("POST /v1/tools/search status = %d, want 200", searchRec.Code)
		}
		if i == 0 {
			var searchBody toolrouter.SearchResponse
			if err := json.Unmarshal(searchRec.Body.Bytes(), &searchBody); err != nil {
				t.Fatalf("decode /v1/tools/search: %v", err)
			}
			if searchBody.TotalToolsIndexed < 500 || len(searchBody.Results) == 0 {
				t.Fatalf("unexpected search response: %+v", searchBody)
			}
			if searchBody.TokenReductionPct < 95.0 {
				t.Errorf("TokenReductionPct = %.4f%%, want >= 95.0%%", searchBody.TokenReductionPct)
			}
			if searchBody.Results[0].Connector != "shopify" {
				t.Errorf("expected top hit connector shopify, got %s (%s)", searchBody.Results[0].Connector, searchBody.Results[0].FullName)
			}
		}
	}
	sort.Float64s(latMs)
	p95 := latMs[int(float64(len(latMs))*0.95)]
	t.Logf("HTTP /v1/tools/search 100-query latency: p50=%.3fms p95=%.3fms", latMs[len(latMs)/2], p95)
	if p95 >= 25.0 {
		t.Fatalf("HTTP /v1/tools/search p95 = %.3fms, want < 25.0ms", p95)
	}

	// 3. POST /v1/tools/execute (unserved vendor_mcp-only app returns 404 tool_not_found; REST-served tool compiles dry-run URL)
	unservedReq := httptest.NewRequest(http.MethodPost, "/v1/tools/execute", strings.NewReader(`{"tool":"github__get_repository","arguments":{"owner":"future-agi","repo":"omega"}}`))
	unservedRec := httptest.NewRecorder()
	s.handleExecuteTool(unservedRec, unservedReq)
	if unservedRec.Code != http.StatusNotFound {
		t.Fatalf("unserved REST app status = %d, want 404 (%s)", unservedRec.Code, unservedRec.Body.String())
	}

	execReq := httptest.NewRequest(http.MethodPost, "/v1/tools/execute", strings.NewReader(`{"tool":"gmail__get_message","arguments":{"id":"msg-12345"}}`))
	execRec := httptest.NewRecorder()
	s.handleExecuteTool(execRec, execReq)
	if execRec.Code != http.StatusOK {
		t.Fatalf("POST /v1/tools/execute status = %d, want 200 (%s)", execRec.Code, execRec.Body.String())
	}
	var execBody toolrouter.ExecuteResponse
	if err := json.Unmarshal(execRec.Body.Bytes(), &execBody); err != nil {
		t.Fatalf("decode /v1/tools/execute: %v", err)
	}
	if !execBody.OK || execBody.Request == nil || !strings.Contains(execBody.Request.URL, "msg-12345") {
		t.Fatalf("unexpected execute response: %+v", execBody)
	}

	// 4. Truth F7: dry_run=false MUST return 501 execution_not_supported (never lie with ok:true).
	liveReq := httptest.NewRequest(http.MethodPost, "/v1/tools/execute", strings.NewReader(`{"tool":"gmail__get_message","arguments":{"id":"msg-12345"},"dry_run":false}`))
	liveRec := httptest.NewRecorder()
	s.handleExecuteTool(liveRec, liveReq)
	if liveRec.Code != http.StatusNotImplemented {
		t.Fatalf("POST /v1/tools/execute dry_run=false status = %d, want 501; body=%s", liveRec.Code, liveRec.Body.String())
	}
	var liveBody toolrouter.ExecuteResponse
	if err := json.Unmarshal(liveRec.Body.Bytes(), &liveBody); err != nil {
		t.Fatalf("decode dry_run=false response: %v", err)
	}
	if liveBody.OK || liveBody.Code != "execution_not_supported" {
		t.Fatalf("dry_run=false got %+v, want OK=false Code=execution_not_supported", liveBody)
	}
	if strings.Contains(liveBody.Error, "/mcp") {
		t.Errorf("dry_run=false names /mcp on a gateway without MCP: %q", liveBody.Error)
	}
	withMCP := httptest.NewRecorder()
	(&Server{cfg: config.DefaultConfig(), mcp: &mcp.Server{}}).handleExecuteTool(withMCP, httptest.NewRequest(http.MethodPost, "/v1/tools/execute", strings.NewReader(`{"tool":"gmail__get_message","dry_run":false}`)))
	if !strings.Contains(withMCP.Body.String(), "/mcp") {
		t.Errorf("dry_run=false on a gateway with MCP does not name /mcp: %s", withMCP.Body.String())
	}

	// 5. Truthfulness: unverified connectors must never be reported as verified,
	// and unserved vendor_mcp-only connectors (slack, github, stripe) expose 0 REST tools.
	verifyReq := httptest.NewRequest(http.MethodGet, "/v1/tools?limit=1&connectors_limit=5000", nil)
	verifyRec := httptest.NewRecorder()
	s.handleListTools(verifyRec, verifyReq)
	if verifyRec.Code != http.StatusOK {
		t.Fatalf("GET /v1/tools full connector check status = %d, want 200", verifyRec.Code)
	}
	var verifyBody struct {
		VerifiedConnectorCount int `json:"verified_connector_count"`
		Connectors             []struct {
			ID       string `json:"id"`
			Verified bool   `json:"verified"`
		} `json:"connectors"`
	}
	if err := json.Unmarshal(verifyRec.Body.Bytes(), &verifyBody); err != nil {
		t.Fatalf("decode full /v1/tools: %v", err)
	}
	if verifyBody.VerifiedConnectorCount != 0 {
		t.Fatalf("verified_connector_count = %d, want 0", verifyBody.VerifiedConnectorCount)
	}
	for _, c := range verifyBody.Connectors {
		if c.Verified {
			t.Fatalf("connector %q reported verified=true despite listed-only catalog tier", c.ID)
		}
	}
	for _, slug := range []string{"slack", "github", "stripe"} {
		req := httptest.NewRequest(http.MethodGet, "/v1/tools?connector="+slug+"&limit=10", nil)
		rec := httptest.NewRecorder()
		s.handleListTools(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("GET /v1/tools?connector=%s status = %d", slug, rec.Code)
		}
		var b struct {
			TotalMatched int `json:"total_matched"`
		}
		if err := json.Unmarshal(rec.Body.Bytes(), &b); err != nil {
			t.Fatalf("decode /v1/tools?connector=%s: %v", slug, err)
		}
		if b.TotalMatched != 0 {
			t.Fatalf("GET /v1/tools?connector=%s total_matched = %d, want 0", slug, b.TotalMatched)
		}
	}
}

// Through the routes, with the key of an organization that has one server with one
// tool: the list and the search have the tool first, a search without a match has an
// empty list, and execute says where to call the tool.
func TestToolsRoutesHaveTheOrganizationsOwnTools(t *testing.T) {
	srv := newCrossOrgServer(t)
	ask := func(method, path, body string, status int) (string, map[string]json.RawMessage) {
		t.Helper()
		w := serve(srv, method, path, body, "Bearer key-org-a")
		var fields map[string]json.RawMessage
		if err := json.Unmarshal(w.Body.Bytes(), &fields); w.Code != status || err != nil {
			t.Fatalf("%s %s %s = %d %.300s (%v), want %d", method, path, body, w.Code, w.Body.String(), err, status)
		}
		return w.Body.String(), fields
	}
	type entry struct {
		FullName string `json:"full_name"`
		Callable bool   `json:"callable"`
	}
	own := entry{FullName: "github__search", Callable: true}
	entries := func(raw json.RawMessage) (out []entry) {
		t.Helper()
		if err := json.Unmarshal(raw, &out); err != nil {
			t.Fatal(err)
		}
		return out
	}
	number := func(raw json.RawMessage) (n int) {
		t.Helper()
		if err := json.Unmarshal(raw, &n); err != nil {
			t.Fatalf("%s: %v", raw, err)
		}
		return n
	}

	_, list := ask(http.MethodGet, "/v1/tools?limit=2", "", http.StatusOK)
	if data := entries(list["data"]); len(data) != 2 || data[0] != own || data[1].Callable {
		t.Errorf("the list begins with %+v, want the organization's tool and then one of the catalog", data)
	}
	if n := number(list["own_tool_count"]); n != 1 {
		t.Errorf("own_tool_count = %d", n)
	}
	if all, catalog := number(list["total_matched"]), number(list["tool_count"]); all != catalog+1 {
		t.Errorf("total_matched = %d with a catalog of %d", all, catalog)
	}
	if list["own_tools_unknown"] != nil {
		t.Error("the list says that the organization's tools could not be read")
	}

	_, found := ask(http.MethodPost, "/v1/tools/search", `{"query":"github__search"}`, http.StatusOK)
	if hits := entries(found["results"]); len(hits) == 0 || hits[0] != own {
		t.Errorf("the search found %+v, want the organization's tool first", hits)
	}
	for _, body := range []string{`{"query":"qqqq"}`, `{"query":"qqqq","vertical":"finance"}`} {
		if _, none := ask(http.MethodPost, "/v1/tools/search", body, http.StatusOK); string(none["results"]) != "[]" {
			t.Errorf("%s: results = %s, want []", body, none["results"])
		}
	}

	// Omitted dry_run defaults to dry_run=true (safe preview).
	dryText, dryFields := ask(http.MethodPost, "/v1/tools/execute", `{"tool":"github__search","arguments":{}}`, http.StatusOK)
	if string(dryFields["ok"]) != "true" || string(dryFields["source"]) != `"mcp"` || string(dryFields["dry_run"]) != "true" || string(dryFields["validated"]) != "true" {
		t.Errorf("default omitted dry_run org tool execute got %s", dryText)
	}

	text, execFields := ask(http.MethodPost, "/v1/tools/execute", `{"tool":"github__search","arguments":{},"dry_run":false}`, http.StatusOK)
	if string(execFields["ok"]) != "true" || string(execFields["source"]) != `"mcp"` || !strings.Contains(text, `"text":"ok"`) {
		t.Errorf("live org tool execute got %s", text)
	}
}

type stubCredResolver struct {
	resolve func(*mcp.CallContext) (*mcp.AuthOverride, *mcp.Denial)
}

func (r stubCredResolver) Resolve(cc *mcp.CallContext) (*mcp.AuthOverride, *mcp.Denial) {
	return r.resolve(cc)
}

type stubToolGuard struct {
	blockInput bool
}

func (g stubToolGuard) CheckPre(toolName, serverID string, args map[string]interface{}) string {
	if g.blockInput {
		return "blocked by test firewall"
	}
	return ""
}

func (g stubToolGuard) CheckPost(toolName, serverID string, result *mcp.ToolCallResult) string {
	return ""
}

func TestToolsExecuteMCPModesDryRunGetSchemaAuthRequiredGuardrailAndIsolation(t *testing.T) {
	srv := newCrossOrgServer(t)
	m := srv.MCP()

	// 1. get_schema=true returns inputSchema for caller's org tool without calling upstream.
	schemaRec := serve(srv, http.MethodPost, "/v1/tools/execute", `{"tool":"github__search","get_schema":true}`, "Bearer key-org-a")
	if schemaRec.Code != http.StatusOK {
		t.Fatalf("get_schema status=%d body=%s", schemaRec.Code, schemaRec.Body.String())
	}
	var schemaResp map[string]any
	if err := json.Unmarshal(schemaRec.Body.Bytes(), &schemaResp); err != nil {
		t.Fatal(err)
	}
	if schemaResp["ok"] != true || schemaResp["source"] != "mcp" || schemaResp["server_id"] != "github" {
		t.Fatalf("unexpected get_schema payload: %+v", schemaResp)
	}

	// 2. get_schema=true falls back to catalog for catalog-only tools.
	catSchemaRec := serve(srv, http.MethodPost, "/v1/tools/execute", `{"tool":"gmail__get_message","get_schema":true}`, "Bearer key-org-a")
	if catSchemaRec.Code != http.StatusOK || !strings.Contains(catSchemaRec.Body.String(), `"source":"catalog"`) || !strings.Contains(catSchemaRec.Body.String(), `"input_schema"`) {
		t.Fatalf("catalog get_schema got %d %s", catSchemaRec.Code, catSchemaRec.Body.String())
	}

	// 3. dry_run=true validates org MCP tool without executing upstream.
	dryRec := serve(srv, http.MethodPost, "/v1/tools/execute", `{"tool":"github__search","arguments":{},"dry_run":true}`, "Bearer key-org-a")
	if dryRec.Code != http.StatusOK {
		t.Fatalf("dry_run status=%d body=%s", dryRec.Code, dryRec.Body.String())
	}
	var dryResp map[string]any
	if err := json.Unmarshal(dryRec.Body.Bytes(), &dryResp); err != nil {
		t.Fatal(err)
	}
	if dryResp["ok"] != true || dryResp["dry_run"] != true || dryResp["validated"] != true || dryResp["source"] != "mcp" {
		t.Fatalf("unexpected dry_run payload: %+v", dryResp)
	}

	// 4. Cross-org isolation: org-b key MUST NOT see or execute org-a's github__search.
	crossRec := serve(srv, http.MethodPost, "/v1/tools/execute", `{"tool":"github__search","arguments":{}}`, "Bearer key-org-b")
	if crossRec.Code != http.StatusNotFound {
		t.Fatalf("cross-org execute status=%d want 404 body=%s", crossRec.Code, crossRec.Body.String())
	}

	// 5. Catalog tool not connected in org with dry_run=false returns structured 403 auth_required.
	catUnlinked := serve(srv, http.MethodPost, "/v1/tools/execute", `{"tool":"gmail__get_message","arguments":{"id":"m1"},"dry_run":false}`, "Bearer key-org-a")
	if catUnlinked.Code != http.StatusForbidden {
		t.Fatalf("unlinked catalog live execute status=%d want 403 body=%s", catUnlinked.Code, catUnlinked.Body.String())
	}
	var unlinkedResp map[string]any
	if err := json.Unmarshal(catUnlinked.Body.Bytes(), &unlinkedResp); err != nil {
		t.Fatal(err)
	}
	if unlinkedResp["code"] != "auth_required" || unlinkedResp["app_id"] != "gmail" || unlinkedResp["next_command"] != "fagi link gmail" {
		t.Fatalf("unexpected unlinked auth_required payload: %+v", unlinkedResp)
	}

	// 6. Upstream per-user/shared OAuth auth_required denial returns 401 structured auth_required with connect_url & next_command.
	origDeps := *m.Deps()
	deps := origDeps
	deps.CredentialResolver = stubCredResolver{
		resolve: func(cc *mcp.CallContext) (*mcp.AuthOverride, *mcp.Denial) {
			return nil, mcp.AuthRequired(cc.Upstream.ServerID, mcp.AuthReasonNoToken, "https://app.futureagi.com/agentcc/mcp/connect/github/start/?binding=tok")
		},
	}
	m.SetDeps(deps)
	authReqRec := serve(srv, http.MethodPost, "/v1/tools/execute", `{"tool":"github__search","arguments":{},"dry_run":false}`, "Bearer key-org-a")
	if authReqRec.Code != http.StatusUnauthorized {
		t.Fatalf("auth_required status=%d want 401 body=%s", authReqRec.Code, authReqRec.Body.String())
	}
	var arResp map[string]any
	if err := json.Unmarshal(authReqRec.Body.Bytes(), &arResp); err != nil {
		t.Fatal(err)
	}
	if arResp["code"] != "auth_required" || arResp["app_id"] != "github" ||
		arResp["connect_url"] != "https://app.futureagi.com/agentcc/mcp/connect/github/start/?binding=tok" ||
		arResp["next_command"] != "fagi link github" {
		t.Fatalf("unexpected auth_required payload: %+v", arResp)
	}

	// 7. no_user_identity auth_required returns 403.
	deps.CredentialResolver = stubCredResolver{
		resolve: func(cc *mcp.CallContext) (*mcp.AuthOverride, *mcp.Denial) {
			return nil, mcp.AuthRequired(cc.Upstream.ServerID, mcp.AuthReasonNoUserIdentity, "")
		},
	}
	m.SetDeps(deps)
	noUserRec := serve(srv, http.MethodPost, "/v1/tools/execute", `{"tool":"github__search","arguments":{},"dry_run":false}`, "Bearer key-org-a")
	if noUserRec.Code != http.StatusForbidden || !strings.Contains(noUserRec.Body.String(), `"code":"auth_required"`) {
		t.Fatalf("no_user_identity status=%d body=%s", noUserRec.Code, noUserRec.Body.String())
	}
	m.SetDeps(origDeps)

	// 8. Guardrail block stops live execution through the MCP chain with 403.
	m.SetGuard(stubToolGuard{blockInput: true})
	guardRec := serve(srv, http.MethodPost, "/v1/tools/execute", `{"tool":"github__search","arguments":{"q":"drop"},"dry_run":false}`, "Bearer key-org-a")
	if guardRec.Code != http.StatusForbidden {
		t.Fatalf("guardrail block status=%d want 403 body=%s", guardRec.Code, guardRec.Body.String())
	}
	m.SetGuard(nil)

	// 9. P1-6: Omitted dry_run defaults to dry_run=true with ZERO upstream calls!
	var credCalled bool
	deps.CredentialResolver = stubCredResolver{
		resolve: func(cc *mcp.CallContext) (*mcp.AuthOverride, *mcp.Denial) {
			credCalled = true
			return nil, nil
		},
	}
	m.SetDeps(deps)
	omittedDryRec := serve(srv, http.MethodPost, "/v1/tools/execute", `{"tool":"github__search","arguments":{}}`, "Bearer key-org-a")
	if omittedDryRec.Code != http.StatusOK || !strings.Contains(omittedDryRec.Body.String(), `"dry_run":true`) || !strings.Contains(omittedDryRec.Body.String(), `"validated":true`) {
		t.Fatalf("omitted dry_run must default to dry_run=true, got %d %s", omittedDryRec.Code, omittedDryRec.Body.String())
	}
	if credCalled {
		t.Fatalf("omitted dry_run must NOT invoke credential resolver / upstream")
	}
	m.SetDeps(origDeps)

	// 10. P1-8: Duplicate JSON keys (both nested arguments and case-variant top-level) are rejected 400 fail-closed!
	dupNested := serve(srv, http.MethodPost, "/v1/tools/execute", `{"tool":"github__search","arguments":{"q":"blocked","q":"safe"},"dry_run":false}`, "Bearer key-org-a")
	if dupNested.Code != http.StatusBadRequest || !strings.Contains(dupNested.Body.String(), `"duplicate_json_key"`) {
		t.Fatalf("nested duplicate JSON key must fail 400 duplicate_json_key, got %d %s", dupNested.Code, dupNested.Body.String())
	}
	dupTop := serve(srv, http.MethodPost, "/v1/tools/execute", `{"tool":"github__search","Tool":"other","dry_run":false}`, "Bearer key-org-a")
	if dupTop.Code != http.StatusBadRequest || !strings.Contains(dupTop.Body.String(), `"duplicate_json_key"`) {
		t.Fatalf("case-variant duplicate top key must fail 400 duplicate_json_key, got %d %s", dupTop.Code, dupTop.Body.String())
	}

	// 11. P2-9: Rate-limit denial preserves Retry-After HTTP header and metadata.retry_after_s from d.Object()!
	deps.CredentialResolver = stubCredResolver{
		resolve: func(cc *mcp.CallContext) (*mcp.AuthOverride, *mcp.Denial) {
			return nil, &mcp.Denial{
				Type:          models.ErrTypeRateLimit,
				Code:          "tool_rate_limited",
				Message:       "too many tool calls",
				RetryAfterSec: 42,
			}
		},
	}
	m.SetDeps(deps)
	rlRec := serve(srv, http.MethodPost, "/v1/tools/execute", `{"tool":"github__search","arguments":{},"dry_run":false}`, "Bearer key-org-a")
	if rlRec.Code != http.StatusTooManyRequests || rlRec.Header().Get("Retry-After") != "42" || !strings.Contains(rlRec.Body.String(), `"retry_after_s":42`) {
		t.Fatalf("rate-limited refusal must set Retry-After:42 and metadata.retry_after_s=42, got status=%d hdr=%q body=%s",
			rlRec.Code, rlRec.Header().Get("Retry-After"), rlRec.Body.String())
	}
	m.SetDeps(origDeps)
}

func TestToolsExecuteP1_7ConnectedCatalogAppInNamedVSReturns404AndP2_10ServerIDConnectURL(t *testing.T) {
	srv, _, tuiSecret, _, _ := newTUIMCPBridgeTestServer(t)
	now := time.Now().UTC()
	aliceJWT := signTestTUIJWT(t, tuiSecret, map[string]any{
		"sub": "usr-alice", "org_id": "org-a", "user_id": "usr-alice",
		"bundle_tier": "tier_b", "fam": "fam-p17-1", "groups": []string{"ws-eng"},
		"iat": now.Unix(), "exp": now.Add(time.Hour).Unix(),
	})

	// Configure org-a with:
	// - work-github (catalog_ref: github/...) on default VS (to test P2-10 real server_id in connect_url)
	// - gmail server ONLY inside named virtual server "mail" (NOT on default VS, to test P1-7)
	putOrg(t, srv, "org-a", `{
		"mcp":{
			"enabled":true,
			"access":{"default":"allow"},
			"servers":{
				"work-github":{"url":"http://github.example","catalog_ref":"github/vendor-mcp@1.0.0"},
				"gmail":{"url":"http://github.example","catalog_ref":"gmail/vendor-mcp@1.0.0"}
			},
			"virtual_servers":{
				"default":{"id":"vs_01DEFAULTP17","members":["work-github"],"access":{"default_for_org":true}},
				"mail":{"id":"vs_01MAILP17","members":["gmail"],"access":{"users":["group:ws-eng"]}}
			}
		}
	}`)

	deadline := time.Now().Add(3 * time.Second)
	for {
		w := serve(srv, http.MethodGet, "/-/mcp/tools?org_id=org-a", "", "Bearer mcp-admin")
		if strings.Contains(w.Body.String(), "work-github") {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("org-a pool not ready: %s", w.Body.String())
		}
		time.Sleep(10 * time.Millisecond)
	}

	// P1-7: gmail IS already enabled in org-a (inside named VS "mail"), so calling
	// gmail__get_message on the default endpoint with dry_run=false MUST return 404
	// naming virtual_servers: ["mail"] — NEVER 403 auth_required!
	req := httptest.NewRequest(http.MethodPost, "/v1/tools/execute", strings.NewReader(`{"tool":"gmail__get_message","arguments":{"id":"m1"},"dry_run":false}`))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+aliceJWT)
	rec := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(rec, req)
	if rec.Code != http.StatusNotFound {
		t.Fatalf("P1-7: connected catalog app in named VS must return 404, got %d %s", rec.Code, rec.Body.String())
	}
	if strings.Contains(rec.Body.String(), `"auth_required"`) || !strings.Contains(rec.Body.String(), `"mail"`) {
		t.Fatalf("P1-7: expected 404 naming VS mail (not auth_required), got %s", rec.Body.String())
	}

	// P2-10: auth_required with empty connect_url on server "work-github" (catalog_ref github/...)
	// MUST build fallback connect_url using real server_id ("work-github"), NOT catalog app_id ("github")!
	m := srv.MCP()
	origDeps := *m.Deps()
	deps := origDeps
	deps.CredentialResolver = stubCredResolver{
		resolve: func(cc *mcp.CallContext) (*mcp.AuthOverride, *mcp.Denial) {
			return nil, mcp.AuthRequired(cc.Upstream.ServerID, mcp.AuthReasonNoToken, "")
		},
	}
	m.SetDeps(deps)
	defer m.SetDeps(origDeps)

	req2 := httptest.NewRequest(http.MethodPost, "/v1/tools/execute", strings.NewReader(`{"tool":"work-github__list_issues","arguments":{},"dry_run":false}`))
	req2.Header.Set("Content-Type", "application/json")
	req2.Header.Set("Authorization", "Bearer "+aliceJWT)
	rec2 := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(rec2, req2)
	if rec2.Code != http.StatusUnauthorized {
		t.Fatalf("P2-10: expected 401 auth_required, got %d %s", rec2.Code, rec2.Body.String())
	}
	var ar map[string]any
	if err := json.Unmarshal(rec2.Body.Bytes(), &ar); err != nil {
		t.Fatal(err)
	}
	if ar["server_id"] != "work-github" || ar["app_id"] != "github" ||
		!strings.Contains(fmt.Sprint(ar["connect_url"]), "/agentcc/mcp/connect/work-github/start/") {
		t.Fatalf("P2-10: fallback connect_url must use real server_id work-github, got %+v", ar)
	}
}
