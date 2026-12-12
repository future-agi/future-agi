package main

import (
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/restmcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp/tenancy"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const fix5VerifyTool = "get_current_user"
const fix5VendorHost = "clockify.example.test"

// Use the complete app and real runtime compiler, but an explicitly enabled
// fixture record and a mock vendor origin. Leave the embedded records alone.
func fix5Catalog(t *testing.T) *manifest.Catalog {
	t.Helper()
	original := connectors.Embedded
	loaded, err := original()
	if err != nil {
		t.Fatal(err)
	}
	app := *loaded.Records.App(rtProbeApp)
	app.Vendor.Domains = []string{fix5VendorHost}
	p := *app.Provider("futureagi-rest")
	p.XGateway = &manifest.ProviderXGateway{ConnectionEnablement: &manifest.ConnectionEnablementDeclaration{
		SchemaVersion: 1, Enabled: true, Operations: []string{"connect", "list_tools", "invoke"},
	}}
	p.Tools.Items, p.GeneratedTools = p.AllTools(), nil
	for i := range p.Tools.Items {
		var schema map[string]json.RawMessage
		if err := json.Unmarshal(p.Tools.Items[i].InputSchema, &schema); err != nil {
			t.Fatal(err)
		}
		schema["x-origin"], _ = json.Marshal("https://" + fix5VendorHost)
		p.Tools.Items[i].InputSchema, _ = json.Marshal(schema)
	}
	app.Providers = []*manifest.Provider{&p}
	cat := &manifest.Catalog{Apps: []*manifest.App{&app}}
	connectors.Embedded = func() (*connectors.Catalog, error) {
		return &connectors.Catalog{Records: cat, Source: "fix5 fixture"}, nil
	}
	t.Cleanup(func() { connectors.Embedded = original })
	return cat
}

func fix5Runtime(t *testing.T, cat *manifest.Catalog, vendorURL string) *restmcp.Server {
	t.Helper()
	apps, err := restmcp.Compile(cat)
	if err != nil {
		t.Fatal(err)
	}
	runtime, err := restmcp.New(apps, restmcp.Options{
		Replay: map[string]string{"https://" + fix5VendorHost: vendorURL}, Logger: slog.New(slog.NewTextHandler(io.Discard, nil)),
	})
	if err != nil {
		t.Fatal(err)
	}
	return runtime
}

func fix5Wire(t *testing.T, cfg *config.Config) (*tenant.Store, *k2ConstructionFixture) {
	t.Helper()
	store := tenant.NewStore()
	srv, err := rtProbeWireWithConfig(t, cfg, store)
	if err != nil {
		t.Fatal(err)
	}
	mgr := srv.Tenancy().(*tenancy.Manager)
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), time.Second)
		defer cancel()
		_ = mgr.Close(ctx)
	})
	deps := *srv.Deps()
	deps.BearerVerifier = k2BoundaryCaller{}
	srv.SetDeps(deps)
	return store, &k2ConstructionFixture{srv: srv}
}

type fix5Add struct {
	*testing.T
	*manifest.Catalog
	*tenant.Store
	*k2ConstructionFixture
	runtime *atomic.Pointer[restmcp.Server]
	vendor  *httptest.Server
	url     string
	pins    map[string]string
}

func fix5ProbeAdd(t *testing.T, admissionRuntime bool) *fix5Add {
	t.Helper()
	cat := fix5Catalog(t)
	vendor := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/v1/user" || r.Header.Get(rtProbeHeader) != rtProbeGoodKey {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"id":"fix5-user"}`)
	}))
	t.Cleanup(vendor.Close)
	var handler atomic.Pointer[restmcp.Server]
	handler.Store(fix5Runtime(t, cat, vendor.URL))
	runtime := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		handler.Load().ServeHTTP(w, r)
	}))
	t.Cleanup(runtime.Close)
	cfg := config.DefaultConfig()
	cfg.MCP.Egress.ConnectorsRuntime = runtime.Listener.Addr().String()
	if admissionRuntime {
		cfg.MCP.Vendors.K2RuntimeURL = runtime.URL
		cfg.MCP.Django.BaseURL, cfg.MCP.Django.InternalTokenSecret = vendor.URL, k2ChannelSecret
	}
	store, gw := fix5Wire(t, cfg)
	endpoint := runtime.URL + "/" + rtProbeApp + "/mcp"
	status, listing := rtProbe(t, gw.srv, endpoint, rtProbeRef, rtProbeGoodKey)
	if status != http.StatusOK || !listing.OK || len(listing.Tools) != len(cat.App(rtProbeApp).Provider("futureagi-rest").AllTools()) {
		t.Fatalf("probe did not return the complete listing: HTTP %d, OK %v, count %d", status, listing.OK, len(listing.Tools))
	}
	pins := map[string]string{}
	for _, tool := range listing.Tools {
		if len(tool.Revision) != 64 {
			t.Fatalf("%s has no valid probe revision", tool.Name)
		}
		pins[rtProbeApp+"/"+tool.Name] = tool.Revision
	}
	return &fix5Add{T: t, Catalog: cat, Store: store, k2ConstructionFixture: gw, runtime: &handler, vendor: vendor, url: endpoint, pins: pins}
}

func fix5Push(t *testing.T, store *tenant.Store, servers map[string]*tenant.MCPServerOrgConfig, pinning *tenant.MCPPinningConfig) {
	t.Helper()
	if err := store.Set("org-a", &tenant.OrgConfig{MCP: &tenant.MCPOrgConfig{
		Enabled: true, Access: &tenant.MCPAccessConfig{Default: "allow"}, Servers: servers,
		VirtualServers: k2OrgDefaultVirtualServer(servers), Pinning: pinning,
	}}); err != nil {
		t.Fatal(err)
	}
}

func (f *fix5Add) push(mode string) {
	f.Helper()
	ttl := 1
	server := &tenant.MCPServerOrgConfig{
		URL: f.url, CatalogRef: rtProbeRef, ToolsCacheTTLSeconds: &ttl,
		Credential: &tenant.MCPServerCredential{Mode: "shared", CredentialID: "fixture-grant", State: "active",
			Secret: &tenant.MCPCredentialSecret{Type: "api_key", Header: rtProbeHeader, Value: rtProbeGoodKey}},
	}
	fix5Push(f.T, f.Store, map[string]*tenant.MCPServerOrgConfig{rtProbeApp: server}, &tenant.MCPPinningConfig{Mode: mode, Pins: f.pins})
}

func fix5Session(t *testing.T, gw *k2ConstructionFixture) string {
	t.Helper()
	w := gw.request(t, "", "initialize", map[string]any{"protocolVersion": mcp.ProtocolVersion, "capabilities": map[string]any{},
		"clientInfo": map[string]string{"name": "fix5", "version": "1"}})
	if id := w.Header().Get("MCP-Session-Id"); id != "" {
		return id
	}
	t.Fatalf("initialize failed: HTTP %d", w.Code)
	return ""
}

func fix5Result(t *testing.T, w *httptest.ResponseRecorder, out any) {
	t.Helper()
	var body struct {
		Result json.RawMessage
		Error  json.RawMessage
	}
	if w.Code != http.StatusOK || json.Unmarshal(w.Body.Bytes(), &body) != nil || len(body.Error) != 0 || len(body.Result) == 0 {
		t.Fatalf("virtual server RPC failed: HTTP %d", w.Code)
	}
	if err := json.Unmarshal(body.Result, out); err != nil {
		t.Fatal(err)
	}
}

func fix5List(t *testing.T, gw *k2ConstructionFixture, session string) map[string]map[string]json.RawMessage {
	t.Helper()
	var result struct {
		Tools []struct {
			Name string
			Meta map[string]json.RawMessage `json:"_meta"`
		}
		NextCursor string `json:"nextCursor"`
	}
	fix5Result(t, gw.request(t, session, "tools/list", nil), &result)
	if result.NextCursor != "" {
		t.Fatal("test requires a single virtual listing page")
	}
	tools := map[string]map[string]json.RawMessage{}
	for _, tool := range result.Tools {
		tools[tool.Name] = tool.Meta
	}
	return tools
}

func fix5Call(t *testing.T, gw *k2ConstructionFixture, session, name string) (bool, string) {
	t.Helper()
	var answer k2BoundaryAnswer
	fix5Result(t, gw.request(t, session, "tools/call", map[string]any{"name": name, "arguments": map[string]any{}}), &answer)
	if raw := answer.Meta[mcp.MetaKeyError]; len(raw) > 0 {
		if err := json.Unmarshal(raw, &answer.Denial); err != nil {
			t.Fatal(err)
		}
	}
	return answer.IsError, answer.Denial.Code
}

// A cold org pool can serve its inventory before the separate live discovery
// succeeds. Keep that boundary deterministic; still build the real client on
// release, without supplying or rewriting any definitions in the test.
func (f *fix5Add) blockDiscovery() (<-chan struct{}, func()) {
	started, release := make(chan struct{}), make(chan struct{})
	var start, stop sync.Once
	unblock := func() { stop.Do(func() { close(release) }) }
	f.Cleanup(unblock)
	deps := *f.srv.Deps()
	factory := deps.ClientFactory
	deps.ClientFactory = func(cfg mcp.ClientConfig) (mcp.UpstreamClient, error) {
		start.Do(func() { close(started) })
		select {
		case <-release:
			return factory(cfg)
		case <-cfg.Lifetime.Done():
			return nil, cfg.Lifetime.Err()
		}
	}
	f.srv.SetDeps(deps)
	return started, unblock
}

func TestOME29Fix5_RuntimeAddPinsListAndCall(t *testing.T) {
	f := fix5ProbeAdd(t, true)
	started, unblock := f.blockDiscovery()
	f.push("quarantine")
	session := fix5Session(t, f.k2ConstructionFixture)
	listed := fix5List(t, f.k2ConstructionFixture, session)
	select {
	case <-started:
	default:
		t.Fatal("shared runtime client did not begin live discovery")
	}
	if got := len(listed); got != len(f.pins) {
		t.Errorf("HELD: %d of %d pinned tools LISTED before live discovery", got, len(f.pins))
	}
	name := rtProbeApp + "__" + fix5VerifyTool
	if _, denial := fix5Call(t, f.k2ConstructionFixture, session, name); denial == "tool_quarantined" {
		t.Error("HELD: call to a pinned tool before live discovery")
	}
	unblock()
	_, pool, err := f.srv.Tenancy().Resolve("org-a")
	if err != nil {
		t.Fatal(err)
	}
	for deadline := time.Now().Add(5 * time.Second); ; {
		if current, ok := pool.Server(rtProbeApp); ok && current.Healthy {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("shared runtime client did not connect")
		}
		time.Sleep(10 * time.Millisecond)
	}
	if failed, denial := fix5Call(t, f.k2ConstructionFixture, session, name); failed {
		t.Errorf("HELD: pinned runtime call after discovery: %s", denial)
	}
}

func TestOME29Fix5_RuntimeProbeRevisionEqualsServeJudge(t *testing.T) {
	// Still show the inventory if credential admission is unavailable. Warn
	// mode exposes the actual serve-time judge's revision even on the red base.
	f := fix5ProbeAdd(t, false)
	f.push("warn")
	session := fix5Session(t, f.k2ConstructionFixture)
	tools := fix5List(t, f.k2ConstructionFixture, session)
	if len(tools) != len(f.pins) {
		t.Fatalf("%d of %d inventory tools LISTED", len(tools), len(f.pins))
	}
	for ref, pin := range f.pins {
		_, name, _ := strings.Cut(ref, "/")
		want, _ := json.Marshal(pin)
		if string(tools[rtProbeApp+"__"+name][mcp.MetaKeyRevision]) != string(want) {
			t.Errorf("%s HELD: probe pin and serve-time revision differ", name)
		}
	}
}

func TestOME29Fix5_RuntimeDefinitionChangeStaysHeld(t *testing.T) {
	f := fix5ProbeAdd(t, true)
	f.push("quarantine")
	session := fix5Session(t, f.k2ConstructionFixture)
	name := rtProbeApp + "__" + fix5VerifyTool
	if got := len(fix5List(t, f.k2ConstructionFixture, session)); got != len(f.pins) {
		t.Fatalf("%d of %d tools LISTED before changing the runtime", got, len(f.pins))
	}
	// Compile a newer runtime without changing the gateway's trusted record
	// or the revisions returned by the original add probe.
	app := *f.Catalog.App(rtProbeApp)
	provider := *app.Provider("futureagi-rest")
	provider.Tools.Items = provider.AllTools()
	for i := range provider.Tools.Items {
		if provider.Tools.Items[i].Name == fix5VerifyTool {
			provider.Tools.Items[i].Description += " A changed definition."
		}
	}
	app.Providers = []*manifest.Provider{&provider}
	newTool := provider.Tools.Items[0]
	newTool.Name = "new_unpinned_tool"
	provider.Tools.Items = append(provider.Tools.Items, newTool)
	f.runtime.Store(fix5Runtime(t, &manifest.Catalog{Apps: []*manifest.App{&app}}, f.vendor.URL))
	newName := rtProbeApp + "__" + newTool.Name
	for deadline := time.Now().Add(5 * time.Second); ; {
		if _, stillListed := fix5List(t, f.k2ConstructionFixture, session)[name]; !stillListed {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("LEAK: changed definition LISTED after refresh")
		}
		time.Sleep(25 * time.Millisecond)
	}
	listed := fix5List(t, f.k2ConstructionFixture, session)
	if len(listed) != len(f.pins)-1 {
		t.Errorf("%d tools LISTED; expected the changed and new tools HELD", len(listed))
	}
	for _, held := range []string{name, newName} {
		if _, found := listed[held]; found {
			t.Errorf("LEAK: %s LISTED", held)
		}
		if _, denial := fix5Call(t, f.k2ConstructionFixture, session, held); denial != "tool_quarantined" {
			t.Errorf("LEAK: %s not HELD: %s", held, denial)
		}
	}
}

var fix5RemoteVectors = []struct{ definition, revision string }{
	{`{"name":"echo","title":"Echo","description":"Echo <text>","inputSchema":{"type":"object","x-origin":"https://remote.example.test","properties":{"message":{"type":"string","x-remote":true}}},"annotations":{"title":"Echo remotely","readOnlyHint":true},"_meta":{"runtime":true,"catalog_ref":"clockify/futureagi-rest@1.0.0","io.futureagi/revision":"not-a-pin"},"x-catalog-runtime":true,"icons":[{"src":"https://remote.example.test/echo.svg"}]}`, "628ce4fe99bf705286ad8cf3646f50f4891cc2c817810d7d6cfc00f9094d37d2"},
	{`{"name":"search","inputSchema":{"type":"object","properties":{"q":{"type":"string"}}},"outputSchema":{"type":"object","x-format":"remote"},"annotations":{"openWorldHint":true},"x-catalog-runtime":true}`, "d3b14d45cf828069537fd9c20d15f76bc1eb078278772db7a0d59d9c937d48de"},
	{`{"name":"status","inputSchema":{"type":"object","properties":{"rate":{"default":1.00}}},"_meta":{"io.futureagi/revision":"not-a-pin"},"icons":[{"src":"https://remote.example.test/status.svg"}]}`, "37863e48e936c46125dbe707947a8cef299536cf453450a535e137aef28a6898"},
}

func TestOME29Fix5_RemoteRevisionVectorsUnchanged(t *testing.T) {
	for i, v := range fix5RemoteVectors {
		if got, err := mcp.ToolRevision(json.RawMessage(v.definition)); err != nil || got != v.revision {
			t.Errorf("vector %d revision mismatch", i)
		}
	}
}

func TestOME29Fix5_RemoteListingCannotOptIntoRuntimeInventory(t *testing.T) {
	runtime := newRTProbeRuntime(t)
	vector := fix5RemoteVectors[0]
	remote := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var req struct {
			ID     json.RawMessage
			Method string
		}
		_ = json.NewDecoder(r.Body).Decode(&req)
		w.Header().Set("Content-Type", "application/json")
		var result any
		switch req.Method {
		case "initialize":
			result = map[string]any{"protocolVersion": mcp.ProtocolVersion, "capabilities": map[string]any{"tools": map[string]any{}},
				"serverInfo": map[string]string{"name": "fixture-remote", "version": "1"}}
		case "tools/list":
			result = map[string]any{"tools": []json.RawMessage{json.RawMessage(vector.definition)}}
		default:
			w.WriteHeader(http.StatusAccepted)
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"jsonrpc": "2.0", "id": req.ID, "result": result})
	}))
	t.Cleanup(remote.Close)
	cfg := config.DefaultConfig()
	cfg.MCP.Egress.ConnectorsRuntime = runtime.addr()
	cfg.MCP.Egress.PrivateAllow = []string{"127.0.0.1"}
	store, gw := fix5Wire(t, cfg)
	status, listing := rtProbe(t, gw.srv, remote.URL+"/mcp", "", "")
	if status != http.StatusOK || !listing.OK || len(listing.Tools) != 1 || listing.Tools[0].Revision != vector.revision {
		t.Fatalf("remote probe revision mismatch: HTTP %d, OK %v, count %d", status, listing.OK, len(listing.Tools))
	}
	autoBaseline := false
	fix5Push(t, store, map[string]*tenant.MCPServerOrgConfig{
		"remote": {URL: remote.URL + "/mcp"}, "unaccepted": {URL: remote.URL + "/mcp"},
	}, &tenant.MCPPinningConfig{Pins: map[string]string{"remote/echo": vector.revision}, AutoBaseline: &autoBaseline})
	session := fix5Session(t, gw)
	tools := fix5List(t, gw, session)
	want, _ := json.Marshal(vector.revision)
	if string(tools["remote__echo"][mcp.MetaKeyRevision]) != string(want) {
		t.Error("remote__echo: prior revision not LISTED")
	}
	if _, found := tools["unaccepted__echo"]; found {
		t.Error("LEAK: the same definition on another server was LISTED")
	}
	if _, denial := fix5Call(t, gw, session, "unaccepted__echo"); denial != "tool_quarantined" {
		t.Errorf("LEAK: the same definition on another server was not HELD: %s", denial)
	}
	if runtime.hits() != 0 {
		t.Error("LEAK: remote server reached the runtime")
	}
}
