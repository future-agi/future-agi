package main

import (
	"bytes"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/server"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The add-time probe of a catalog REST connector whose upstream is the
// configured connectors runtime dials it exactly as the connector's calls
// do: the shipped futureagi-rest provider at exactly
// http://<mcp.egress.connectors_runtime>/<app>/mcp reaches the runtime, so a
// wrong key is reported as the key's rejection and a right one lists the
// tools. Every other URL, ref, redirect and address stays refused by the
// ordinary egress guard, and the runtime is never reached for it.

const (
	rtProbeRef      = "clockify/futureagi-rest@1.0.0"
	rtProbeApp      = "clockify"
	rtProbeHeader   = "X-Api-Key"
	rtProbeGoodKey  = "canary-runtime-key-good"
	rtProbeWrongKey = "canary-runtime-key-wrong"
)

// rtProbeRuntime stands in for the connectors runtime on loopback: a legacy-era
// MCP server of the REST kind that lists its tools without looking at the key
// and answers the verify tool with the vendor's 401 unless the key is the good
// one, as the runtime reports a vendor's refusal. With redirect set, it
// answers every request 307 to that location instead.
type rtProbeRuntime struct {
	srv      *httptest.Server
	mu       sync.Mutex
	paths    []string
	keys     []string
	calls    []string
	redirect string
}

func newRTProbeRuntime(t *testing.T) *rtProbeRuntime {
	t.Helper()
	rt := &rtProbeRuntime{}
	rt.srv = httptest.NewServer(rt)
	t.Cleanup(rt.srv.Close)
	return rt
}

func (rt *rtProbeRuntime) addr() string     { return rt.srv.Listener.Addr().String() }
func (rt *rtProbeRuntime) endpoint() string { return "http://" + rt.addr() + "/" + rtProbeApp + "/mcp" }

func (rt *rtProbeRuntime) hits() int {
	rt.mu.Lock()
	defer rt.mu.Unlock()
	return len(rt.paths)
}

func (rt *rtProbeRuntime) seen() (paths, keys, calls []string) {
	rt.mu.Lock()
	defer rt.mu.Unlock()
	return append([]string(nil), rt.paths...), append([]string(nil), rt.keys...), append([]string(nil), rt.calls...)
}

func (rt *rtProbeRuntime) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	raw, _ := io.ReadAll(r.Body)
	key := r.Header.Get(rtProbeHeader)
	rt.mu.Lock()
	rt.paths = append(rt.paths, r.URL.RequestURI())
	rt.keys = append(rt.keys, key)
	redirect := rt.redirect
	rt.mu.Unlock()
	if redirect != "" {
		http.Redirect(w, r, redirect, http.StatusTemporaryRedirect)
		return
	}
	if r.URL.Path != "/"+rtProbeApp+"/mcp" {
		http.NotFound(w, r)
		return
	}
	var req struct {
		ID     json.RawMessage `json:"id"`
		Method string          `json:"method"`
		Params struct {
			Name string `json:"name"`
		} `json:"params"`
	}
	_ = json.Unmarshal(raw, &req)
	reply := func(result any) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{"jsonrpc": "2.0", "id": req.ID, "result": result})
	}
	readOnly := map[string]any{"readOnlyHint": true}
	switch req.Method {
	case "initialize":
		reply(map[string]any{"protocolVersion": mcp.ProtocolVersion, "capabilities": map[string]any{"tools": map[string]any{}},
			"serverInfo": map[string]any{"name": "connectors-runtime", "version": "1"}})
	case "tools/list":
		reply(map[string]any{"tools": []map[string]any{
			{"name": "get_current_user", "annotations": readOnly, "inputSchema": map[string]any{"type": "object"}},
			{"name": "list_projects", "annotations": readOnly, "inputSchema": map[string]any{"type": "object"}},
		}})
	case "tools/call":
		rt.mu.Lock()
		rt.calls = append(rt.calls, req.Params.Name)
		rt.mu.Unlock()
		status := http.StatusUnauthorized
		if key == rtProbeGoodKey {
			status = http.StatusOK
		}
		meta := map[string]any{"com.futureagi/vendor": map[string]any{"name": "Clockify", "host": "api.clockify.me", "status": status}}
		reply(map[string]any{"content": []map[string]any{{"type": "text", "text": "answer"}}, "isError": status >= 400, "_meta": meta})
	default: // server/discover (legacy era), notifications
		w.WriteHeader(http.StatusAccepted)
	}
}

// rtProbeSink is another loopback listener that counts every request and
// keeps the key header each one carried.
type rtProbeSink struct {
	srv  *httptest.Server
	n    atomic.Int64
	mu   sync.Mutex
	keys []string
}

func newRTProbeSink(t *testing.T) *rtProbeSink {
	t.Helper()
	s := &rtProbeSink{}
	s.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		s.n.Add(1)
		s.mu.Lock()
		s.keys = append(s.keys, r.Header.Get(rtProbeHeader))
		s.mu.Unlock()
		w.WriteHeader(http.StatusAccepted)
	}))
	t.Cleanup(s.srv.Close)
	return s
}

// rtProbeGateway runs the real connectors step and the whole MCP wiring with
// mcp.egress.connectors_runtime set to runtime, and returns the wired MCP
// server whose HandleProbe serves POST /-/mcp/probe after the admin check.
func rtProbeGateway(t *testing.T, runtime string, privateAllow ...string) *mcp.Server {
	t.Helper()
	m, err := rtProbeWire(t, runtime, privateAllow...)
	if err != nil {
		t.Fatalf("wiring with mcp.egress.connectors_runtime %q: %v", runtime, err)
	}
	return m
}

func rtProbeWire(t *testing.T, runtime string, privateAllow ...string) (*mcp.Server, error) {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.MCP.Egress.ConnectorsRuntime = runtime
	cfg.MCP.Egress.PrivateAllow = privateAllow
	return rtProbeWireWithConfig(t, cfg, tenant.NewStore())
}

func rtProbeWireWithConfig(t *testing.T, cfg *config.Config, store *tenant.Store) (*mcp.Server, error) {
	t.Helper()
	t.Setenv("AGENTCC_MCP_STATE_KEYS", mcpTestStateKey)
	cfg.MCP.Enabled, cfg.MCP.K2AppsEnabled, cfg.MCP.UpstreamOAuthEnabled = true, true, true
	cfg.MCP.StateKeys = []string{mcpTestStateKey}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	var mdb atomic.Pointer[modeldb.ModelDB]
	mdb.Store(modeldb.New(modeldb.BundledModels, nil))
	srv := server.New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, &mdb, store, nil)
	t.Cleanup(func() { srv.MCP().Close() })
	d := &wiringDeps{cfg: cfg, server: srv}
	if err := initConnectors(d); err != nil {
		t.Fatal(err)
	}
	if err := runMCPWiring(d, mcpWiringOrder); err != nil {
		return nil, err
	}
	if err := d.startServerWiring(); err != nil {
		return nil, err
	}
	return srv.MCP(), nil
}

// rtProbe posts one probe body to the wired server's probe handler and
// returns the HTTP status and, for a 200, the result.
func rtProbe(t *testing.T, m *mcp.Server, url, ref, key string) (int, mcp.ProbeResult) {
	t.Helper()
	body := map[string]any{"org_id": "org-a", "url": url, "transport": "http"}
	if ref != "" {
		body["catalog_ref"] = ref
	}
	if key != "" {
		body["auth"] = map[string]any{"type": "api_key", "header": rtProbeHeader, "value": key}
	}
	raw, _ := json.Marshal(body)
	rec := httptest.NewRecorder()
	m.HandleProbe(rec, httptest.NewRequest(http.MethodPost, "/-/mcp/probe", bytes.NewReader(raw)))
	var res mcp.ProbeResult
	if rec.Code == http.StatusOK {
		if err := json.Unmarshal(rec.Body.Bytes(), &res); err != nil {
			t.Fatalf("probe reply %s: %v", rec.Body.String(), err)
		}
	}
	return rec.Code, res
}

func rtProbeErr(res mcp.ProbeResult) string {
	if res.Error == nil {
		return ""
	}
	return *res.Error
}

// rtProbeRefused asserts the probe of url as ref was refused before the
// runtime was reached: a 200 with egress_refused, or, where allowed, another
// refusal the probe gives before dialling (a malformed URL, a ref the catalog
// does not have).
func rtProbeRefused(t *testing.T, m *mcp.Server, rt *rtProbeRuntime, url, ref string, also ...string) {
	t.Helper()
	code, res := rtProbe(t, m, url, ref, rtProbeGoodKey)
	got := rtProbeErr(res)
	if code != http.StatusOK {
		got = "http " + strconv.Itoa(code)
	}
	ok := got == mcp.ProbeErrEgressRefused
	for _, a := range also {
		ok = ok || got == a
	}
	if !ok || res.OK {
		t.Errorf("probe of %s as %q = ok %v, %q; want egress_refused (or %v)", url, ref, res.OK, got, also)
	}
	if n := rt.hits(); n != 0 {
		t.Errorf("probe of %s as %q reached the runtime %d times", url, ref, n)
	}
}

// R1: a wrong key reaches the runtime and is reported as the key's rejection,
// as the connector's calls would find it, not as an egress refusal.
func TestOME29Fix4_RuntimeScopedRESTAddWrongKeyReachesTheRuntime(t *testing.T) {
	rt := newRTProbeRuntime(t)
	m := rtProbeGateway(t, rt.addr())
	code, res := rtProbe(t, m, rt.endpoint(), rtProbeRef, rtProbeWrongKey)
	if code != http.StatusOK {
		t.Fatalf("probe status %d", code)
	}
	if res.OK || rtProbeErr(res) != mcp.ProbeErrAuthRequired {
		t.Fatalf("wrong key at the runtime: ok %v, error %q; want auth_required (the key's rejection)", res.OK, rtProbeErr(res))
	}
	paths, keys, calls := rt.seen()
	if len(paths) == 0 {
		t.Fatal("the runtime was never reached")
	}
	for i, p := range paths {
		if p != "/"+rtProbeApp+"/mcp" || keys[i] != rtProbeWrongKey {
			t.Errorf("runtime request %d: path %q, key %q", i, p, keys[i])
		}
	}
	if len(calls) != 1 || calls[0] != "get_current_user" {
		t.Errorf("verify calls %v, want one get_current_user", calls)
	}
}

// R2: the right key lists the runtime's tools.
func TestOME29Fix4_RuntimeScopedRESTAddRightKeyListsTools(t *testing.T) {
	rt := newRTProbeRuntime(t)
	m := rtProbeGateway(t, rt.addr())
	code, res := rtProbe(t, m, rt.endpoint(), rtProbeRef, rtProbeGoodKey)
	if code != http.StatusOK {
		t.Fatalf("probe status %d", code)
	}
	if !res.OK || rtProbeErr(res) != "" {
		t.Fatalf("right key at the runtime: ok %v, error %q; want the listing", res.OK, rtProbeErr(res))
	}
	if res.ToolCount == nil || *res.ToolCount != 2 || len(res.Tools) != 2 || res.Tools[0].Name != "get_current_user" {
		t.Fatalf("tools %+v (count %v), want the runtime's two", res.Tools, res.ToolCount)
	}
	_, keys, calls := rt.seen()
	for i, k := range keys {
		if k != rtProbeGoodKey {
			t.Errorf("runtime request %d carried key %q", i, k)
		}
	}
	if len(calls) != 1 || calls[0] != "get_current_user" {
		t.Errorf("verify calls %v, want one get_current_user", calls)
	}
}

// G1: the runtime's address for a server that is not the catalog's REST
// connector stays private: refused, never reached.
func TestOME29Fix4_RuntimeAddressForANonRuntimeConnectorIsRefused(t *testing.T) {
	rt := newRTProbeRuntime(t)
	m := rtProbeGateway(t, rt.addr())
	base := "http://" + rt.addr()
	rtProbeRefused(t, m, rt, rt.endpoint(), "")
	// Another publisher's, not REST, provider of another app.
	rtProbeRefused(t, m, rt, base+"/close/mcp", "close/api-key@1.0.0")
	rtProbeRefused(t, m, rt, rt.endpoint(), "close/api-key@1.0.0")
	rtProbeRefused(t, m, rt, base+"/linear/mcp", "linear/mcp@1.1.0")
}

// G2: a tenant's connector naming the runtime, or a near miss of the exact
// runtime URL, gets no allowance.
func TestOME29Fix4_TenantConnectorAtTheRuntimeIsRefused(t *testing.T) {
	rt := newRTProbeRuntime(t)
	other := newRTProbeSink(t)
	m := rtProbeGateway(t, rt.addr())
	addr := rt.addr()
	host, port, _ := net.SplitHostPort(addr)
	_, otherPort, _ := net.SplitHostPort(other.srv.Listener.Addr().String())
	cases := []struct{ name, url, ref string }{
		{"no catalog_ref", rt.endpoint(), ""},
		{"another app's path", "http://" + addr + "/otherapp/mcp", rtProbeRef},
		{"another app's runtime path under this ref", "http://" + addr + "/adyen/mcp", rtProbeRef},
		{"this app's path under another app's ref", rt.endpoint(), "adyen/futureagi-rest@1.0.1"},
		{"extra path", rt.endpoint() + "/x", rtProbeRef},
		{"query", rt.endpoint() + "?a=b", rtProbeRef},
		{"fragment", rt.endpoint() + "#f", rtProbeRef},
		{"https", "https://" + addr + "/" + rtProbeApp + "/mcp", rtProbeRef},
		{"trailing slash", rt.endpoint() + "/", rtProbeRef},
		{"case of the path", "http://" + addr + "/Clockify/mcp", rtProbeRef},
		{"escaped path", "http://" + addr + "/clock%69fy/mcp", rtProbeRef},
		{"different port", "http://" + net.JoinHostPort(host, otherPort) + "/" + rtProbeApp + "/mcp", rtProbeRef},
		{"default port", "http://" + host + "/" + rtProbeApp + "/mcp", rtProbeRef},
		{"port spelled with a zero", "http://" + host + ":0" + port + "/" + rtProbeApp + "/mcp", rtProbeRef},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			rtProbeRefused(t, m, rt, c.url, c.ref, mcp.ProbeErrInvalidURL, mcp.ProbeErrHTTPSRequired)
		})
	}
	t.Run("userinfo", func(t *testing.T) {
		rtProbeRefused(t, m, rt, "http://u:p@"+addr+"/"+rtProbeApp+"/mcp", rtProbeRef, mcp.ProbeErrInvalidURL)
	})
	t.Run("unknown catalog_ref", func(t *testing.T) {
		rtProbeRefused(t, m, rt, "http://"+addr+"/nosuchapp/mcp", "nosuchapp/futureagi-rest@1.0.0", "http 400")
	})
	if n := other.n.Load(); n != 0 {
		t.Errorf("the other loopback listener was reached %d times", n)
	}
}

// G3: with the runtime configured, metadata and other private addresses are
// as refused as ever, under the REST ref too.
func TestOME29Fix4_MetadataAndPrivateAddressesStayRefused(t *testing.T) {
	rt := newRTProbeRuntime(t)
	m := rtProbeGateway(t, rt.addr())
	_, port, _ := net.SplitHostPort(rt.addr())
	path := "/" + rtProbeApp + "/mcp"
	for _, host := range []string{"169.254.169.254", "10.0.0.1", "172.16.0.1", "192.168.0.1", "127.0.0.2", "[::1]", "100.64.0.1", "0.0.0.0", "[fd12:3456::1]"} {
		for _, url := range []string{"http://" + host + path, "http://" + host + ":" + port + path} {
			for _, ref := range []string{rtProbeRef, ""} {
				rtProbeRefused(t, m, rt, url, ref)
			}
		}
	}
	// A metadata name is refused by name or by the address it resolves
	// to; where it does not resolve the probe reports it unreachable.
	for _, ref := range []string{rtProbeRef, ""} {
		rtProbeRefused(t, m, rt, "http://metadata.google.internal"+path, ref, mcp.ProbeErrUnreachable)
	}
	// The runtime itself may never be a metadata address or name.
	for _, bad := range []string{"169.254.169.254:80", "metadata.google.internal:80", "[fd00:ec2::254]:80"} {
		if _, err := rtProbeWire(t, bad); err == nil {
			t.Errorf("mcp.egress.connectors_runtime %q wired", bad)
		}
	}
}

// G4: the runtime is the configured host:port as dialled, never another name
// or address for the same listener.
func TestOME29Fix4_AnotherNameForTheRuntimeIsNotTheRuntime(t *testing.T) {
	rt := newRTProbeRuntime(t)
	_, port, _ := net.SplitHostPort(rt.addr())
	path := "/" + rtProbeApp + "/mcp"
	t.Run("runtime by address, probed by name", func(t *testing.T) {
		m := rtProbeGateway(t, rt.addr())
		rtProbeRefused(t, m, rt, "http://localhost:"+port+path, rtProbeRef)
		rtProbeRefused(t, m, rt, "http://localhost.:"+port+path, rtProbeRef)
		rtProbeRefused(t, m, rt, "http://[::ffff:127.0.0.1]:"+port+path, rtProbeRef)
	})
	t.Run("runtime on another loopback address than the listener", func(t *testing.T) {
		m := rtProbeGateway(t, "127.0.0.2:"+port)
		rtProbeRefused(t, m, rt, "http://localhost:"+port+path, rtProbeRef)
		rtProbeRefused(t, m, rt, rt.endpoint(), rtProbeRef)
		// The configured address itself is the runtime's, and no listener is
		// there: the dial fails, and the listener on 127.0.0.1 is not reached.
		_, res := rtProbe(t, m, "http://127.0.0.2:"+port+path, rtProbeRef, rtProbeGoodKey)
		if res.OK {
			t.Error("a probe of 127.0.0.2 listed tools")
		}
		if n := rt.hits(); n != 0 {
			t.Errorf("the 127.0.0.1 listener was reached %d times", n)
		}
	})
	t.Run("runtime by name, probed by address", func(t *testing.T) {
		m := rtProbeGateway(t, "localhost:"+port)
		rtProbeRefused(t, m, rt, rt.endpoint(), rtProbeRef)
		rtProbeRefused(t, m, rt, "http://[::1]:"+port+path, rtProbeRef)
	})
}

// G5: a redirect from the runtime gets no allowance: a hop to metadata, to
// another private address or to another path on the runtime is refused
// before it is made, and the key never leaves the runtime's origin.
func TestOME29Fix4_NoRedirectOffTheRuntimeEndpoint(t *testing.T) {
	path := "/" + rtProbeApp + "/mcp"
	t.Run("refused hops", func(t *testing.T) {
		rt := newRTProbeRuntime(t)
		sink := newRTProbeSink(t)
		m := rtProbeGateway(t, rt.addr())
		for _, loc := range []string{
			"http://169.254.169.254/latest/meta-data/",
			"http://[fd00:ec2::254]/latest/meta-data/",
			sink.srv.URL + path,
			"http://10.0.0.1" + path,
			"http://" + rt.addr() + "/" + rtProbeApp + "/other",
			"http://" + rt.addr() + path + "?next=1",
			"http://" + rt.addr() + "/adyen/mcp",
			"/" + rtProbeApp + "/other",
			"http://localhost:" + strings.Split(rt.addr(), ":")[1] + path,
		} {
			rt.mu.Lock()
			rt.redirect, rt.paths, rt.keys = loc, nil, nil
			rt.mu.Unlock()
			code, res := rtProbe(t, m, rt.endpoint(), rtProbeRef, rtProbeGoodKey)
			if code != http.StatusOK || res.OK || rtProbeErr(res) != mcp.ProbeErrEgressRefused {
				t.Errorf("redirect to %s: status %d, ok %v, error %q; want egress_refused", loc, code, res.OK, rtProbeErr(res))
			}
			paths, _, _ := rt.seen()
			for _, p := range paths {
				if p != path {
					t.Errorf("redirect to %s: the runtime was asked for %q", loc, p)
				}
			}
		}
		if n := sink.n.Load(); n != 0 {
			t.Errorf("the other private listener was reached %d times", n)
		}
	})
	t.Run("public https hop", func(t *testing.T) {
		rt := newRTProbeRuntime(t)
		m := rtProbeGateway(t, rt.addr())
		rt.redirect = "https://connector-redirect-target.invalid" + path
		if _, res := rtProbe(t, m, rt.endpoint(), rtProbeRef, rtProbeGoodKey); res.OK {
			t.Error("a redirect to another origin listed tools")
		}
	})
	t.Run("operator-listed hop gets no key", func(t *testing.T) {
		rt := newRTProbeRuntime(t)
		sink := newRTProbeSink(t)
		// The operator lists the other listener, so the hop is made: what it
		// receives shows what leaves the runtime's origin. The runtime is
		// listed too, so the first hop is made whichever client the probe
		// is given.
		m := rtProbeGateway(t, rt.addr(), rt.addr(), sink.srv.Listener.Addr().String())
		rt.redirect = sink.srv.URL + path
		_, res := rtProbe(t, m, rt.endpoint(), rtProbeRef, rtProbeGoodKey)
		if res.OK {
			t.Error("a redirect to another origin listed tools")
		}
		if sink.n.Load() == 0 {
			t.Fatal("the operator-listed hop was not made")
		}
		sink.mu.Lock()
		defer sink.mu.Unlock()
		for i, k := range sink.keys {
			if k != "" {
				t.Errorf("hop %d off the runtime carried the key header %q", i, k)
			}
		}
	})
}

// A hop that names the runtime by another spelling of its port (leading
// zeros, which the dialer reads as the same port) or with an empty query is
// still a hop to the runtime: only the exact endpoint is allowed there.
func TestOME29Fix4_NoRedirectToTheRuntimeByAnotherSpelling(t *testing.T) {
	path := "/" + rtProbeApp + "/mcp"
	rt := newRTProbeRuntime(t)
	m := rtProbeGateway(t, rt.addr())
	host, port, _ := strings.Cut(rt.addr(), ":")
	padded := host + ":0" + port
	for _, loc := range []string{
		"http://" + padded + "/adyen/mcp",
		"http://" + padded + "/" + rtProbeApp + "/other",
		"http://" + padded + "/admin?x=1",
		"//" + padded + "/adyen/mcp",
		"http://" + host + ":00" + port + "/adyen/mcp",
		"http://" + rt.addr() + path + "?",
	} {
		rt.mu.Lock()
		rt.redirect, rt.paths, rt.keys = loc, nil, nil
		rt.mu.Unlock()
		code, res := rtProbe(t, m, rt.endpoint(), rtProbeRef, rtProbeGoodKey)
		if code != http.StatusOK || res.OK || rtProbeErr(res) != mcp.ProbeErrEgressRefused {
			t.Errorf("redirect to %s: status %d, ok %v, error %q; want egress_refused", loc, code, res.OK, rtProbeErr(res))
		}
		paths, _, _ := rt.seen()
		if len(paths) != 1 || paths[0] != path {
			t.Errorf("redirect to %s: the runtime was asked for %q, want only the first request to %q", loc, paths, path)
		}
	}
}
