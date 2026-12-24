package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/cmd/agentcc-mcpmock/mcpmock"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
	"github.com/futureagi/agentcc-gateway/internal/mcp/tenancy"
)

const addedConnectorPath = "/mcp/v/vs_01M4ZEB9E0J3AADR85Z4T4429X"

// addedConnectorGateway serves testdata/added_connector.json, the config the
// control plane pushes after a connector is added (its own tests hold it to
// that file), with the connector's URL moved to a mock provider that takes only
// the connector's own key.
func addedConnectorGateway(t *testing.T) *w5HTTPFixture {
	t.Helper()
	raw, err := os.ReadFile("testdata/added_connector.json")
	if err != nil {
		t.Fatal(err)
	}
	var pushed struct {
		MCP map[string]any `json:"mcp"`
	}
	if err := json.Unmarshal(raw, &pushed); err != nil {
		t.Fatal(err)
	}
	server := pushed.MCP["servers"].(map[string]any)["board"].(map[string]any)
	key := server["credential"].(map[string]any)["secret"].(map[string]any)["value"].(string)

	tools, err := mcpmock.ParseTools([]byte(`[
		{"name":"list_items","inputSchema":{"type":"object"},"annotations":{"readOnlyHint":true}},
		{"name":"create_item","inputSchema":{"type":"object"}},
		{"name":"drop_board","inputSchema":{"type":"object"}}]`))
	if err != nil {
		t.Fatal(err)
	}
	era, err := mcpmock.ParseEra("2025-06-18")
	if err != nil {
		t.Fatal(err)
	}
	provider, err := mcpmock.New(mcpmock.Config{Era: era}, &mcpmock.Fixtures{Tools: tools})
	if err != nil {
		t.Fatal(err)
	}
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+key {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		provider.Handler().ServeHTTP(w, r)
	}))
	t.Cleanup(up.Close)
	provider.SetPublicURL(up.URL)
	server["url"] = up.URL + "/mcp"

	f := w5Gateway(t)
	f.up, f.upURL = provider, up.URL+"/mcp"
	m := f.s.MCP()
	deps := *m.Deps()
	deps.ClientFactory = mcp.DefaultClientFactory
	m.SetDeps(deps)
	catalog := connectorTestCatalog{"board/board-key": {version: "1.0.0", parts: []credtemplate.Declared{
		{Name: "Authorization", In: "header", Prefix: "Bearer ", Secret: true},
	}}}
	f.s.OrgConfigHandlers().SetConnectorCatalog(catalog)
	cfg := f.s.cfg.MCP
	manager := tenancy.New(tenancy.Options{Store: f.s.TenantStore, MCP: cfg, Catalog: catalog, Deps: m.Deps,
		Adopt: m.StaticClients, Publish: m.SetStaticClient, RetryInitial: 10 * time.Millisecond})
	m.SetTenancy(manager)
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = manager.Close(ctx)
	})
	body, _ := json.Marshal(pushed)
	putOrg(t, f.s, f.org, string(body))
	deadline := time.Now().Add(5 * time.Second)
	for {
		w := serve(f.s, "GET", "/-/mcp/tools?org_id="+f.org, "", "Bearer mcp-admin")
		if strings.Contains(w.Body.String(), "create_item") {
			return f
		}
		if time.Now().After(deadline) {
			t.Fatalf("the connector is not ready: %s", w.Body.String())
		}
		time.Sleep(10 * time.Millisecond)
	}
}

func (f *w5HTTPFixture) callTool(path, session, name, approval string) string {
	params := map[string]any{"name": name, "arguments": map[string]any{}}
	if approval != "" {
		params["_meta"] = map[string]any{"io.futureagi/approval_id": approval}
	}
	body, _ := json.Marshal(map[string]any{"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": params})
	return w5Request(f.s, "POST", path, string(body), "w5-owner", session).Body.String()
}

func (f *w5HTTPFixture) listTools(path, session string) string {
	return w5Request(f.s, "POST", path, `{"jsonrpc":"2.0","id":3,"method":"tools/list","params":{}}`, "w5-owner", session).Body.String()
}

func TestAddedConnectorToolsRunByTheirRules(t *testing.T) {
	f := addedConnectorGateway(t)
	session := f.session(t, addedConnectorPath, "w5-owner")

	listed := f.listTools(addedConnectorPath, session)
	if !strings.Contains(listed, "board__list_items") || !strings.Contains(listed, "board__create_item") || strings.Contains(listed, "drop_board") {
		t.Fatalf("tools of the connector's virtual server: %s", listed)
	}
	if got := f.callTool(addedConnectorPath, session, "board__list_items", ""); strings.Contains(got, `"error"`) || strings.Contains(got, `"isError":true`) || f.count() != 1 {
		t.Fatalf("a read-only tool did not run: calls=%d %s", f.count(), got)
	}
	if got := f.callTool(addedConnectorPath, session, "board__drop_board", ""); f.count() != 1 || !(strings.Contains(got, `"error"`) || strings.Contains(got, `"isError":true`)) {
		t.Fatalf("a denied tool: calls=%d %s", f.count(), got)
	}

	call := func(approval string) *httptest.ResponseRecorder {
		w := httptest.NewRecorder()
		w.Body.WriteString(f.callTool(addedConnectorPath, session, "board__create_item", approval))
		return w
	}
	id := w5ApprovalID(t, call(""))
	if f.count() != 1 {
		t.Fatal("a write tool ran before its approval")
	}
	decision, _ := json.Marshal(map[string]string{"org_id": f.org, "decision": "approve", "actor": "synthetic-admin", "args_hash": f.argsHash(t, id)})
	if w := serve(f.s, "POST", "/-/mcp/approvals/"+id+"/decision", string(decision), "Bearer mcp-admin"); w.Code != http.StatusOK {
		t.Fatalf("decision = %d %s", w.Code, w.Body.String())
	}
	if got := call(id).Body.String(); strings.Contains(got, `"isError":true`) || f.count() != 2 {
		t.Fatalf("the approved call did not run: calls=%d %s", f.count(), got)
	}
}

func TestAddedConnectorIsNotOnTheSharedEndpoint(t *testing.T) {
	f := addedConnectorGateway(t)
	session := f.session(t, "/mcp", "w5-owner")
	if listed := f.listTools("/mcp", session); strings.Contains(listed, "board__") {
		t.Fatalf("/mcp lists the connector's tools: %s", listed)
	}
	for _, tool := range []string{"board__list_items", "board__create_item"} {
		if got := f.callTool("/mcp", session, tool, ""); f.count() != 0 {
			t.Fatalf("/mcp ran %s: %s", tool, got)
		}
	}
}

// "Try a tool" names the connector's virtual server, so its rules apply.
func TestAddedConnectorToolTest(t *testing.T) {
	f := addedConnectorGateway(t)
	vs := strings.TrimPrefix(addedConnectorPath, "/mcp/v/")
	try := func(tool string) *httptest.ResponseRecorder {
		body, _ := json.Marshal(map[string]any{"org_id": f.org, "name": tool, "arguments": map[string]any{}, "vs": vs})
		return serve(f.s, "POST", "/-/mcp/test", string(body), "Bearer mcp-admin")
	}
	if w := try("board__list_items"); w.Code != http.StatusOK || f.count() != 1 {
		t.Fatalf("a read-only tool: %d calls=%d %s", w.Code, f.count(), w.Body.String())
	}
	if w := try("board__drop_board"); f.count() != 1 {
		t.Fatalf("a denied tool ran: %d %s", w.Code, w.Body.String())
	}
	if w := try("board__create_item"); f.count() != 1 {
		t.Fatalf("a write tool ran before its approval: %d %s", w.Code, w.Body.String())
	}
}
