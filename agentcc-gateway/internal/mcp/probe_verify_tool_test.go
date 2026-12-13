package mcp

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
)

// A REST connector lists its tools from its own table, so a listing says
// nothing about the key. When the provider declares a verify tool, the probe
// runs it once, after the listing, and an upstream that answered it 401 or 403
// is an auth_required, as a hosted server's listing would have been.

const (
	verifyGoodKey = "verify-probe-good-key-31ac"
	verifyBadKey  = "verify-probe-bad-key-77e0"
)

// verifyCatalog is a catalog whose providers declare a verify tool.
type verifyCatalog struct {
	probeConstCatalog
	verify map[string]string
}

func (c verifyCatalog) VerifyTool(app, provider string) string { return c.verify[app+"/"+provider] }

// verifyUpstream is a legacy-era MCP server of the REST kind: it lists its
// tools without looking at the key and refuses a tools/call whose key is not
// the good one, as the connectors runtime reports a vendor's 401.
type verifyUpstream struct {
	mu        sync.Mutex
	calls     []string // the tool of each tools/call
	callKeys  []string
	vendorErr int  // the status a call with the good key answers; 0 is a 200
	era2026   bool // serves server/discover, and refuses a tools/call without Mcp-Name as the connectors runtime does
}

func (u *verifyUpstream) tools() []map[string]any {
	object := func(required ...string) map[string]any {
		s := map[string]any{"type": "object", "properties": map[string]any{"id": map[string]any{"type": "string"}}}
		if len(required) > 0 {
			s["required"] = required
		}
		return s
	}
	return []map[string]any{
		{"name": "list_domains", "annotations": map[string]any{"readOnlyHint": true}, "inputSchema": object()},
		{"name": "get_domain", "annotations": map[string]any{"readOnlyHint": true}, "inputSchema": object("id")},
		{"name": "send_message", "annotations": map[string]any{"readOnlyHint": false}, "inputSchema": object()},
	}
}

func (u *verifyUpstream) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	raw, _ := io.ReadAll(r.Body)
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
	switch req.Method {
	case "server/discover":
		if !u.era2026 {
			w.WriteHeader(http.StatusAccepted)
			return
		}
		reply(map[string]any{"supportedVersions": []string{probeEra2026}, "capabilities": map[string]any{"tools": map[string]any{}},
			"serverInfo": map[string]any{"name": "verify-upstream", "version": "1"}})
	case "initialize":
		reply(map[string]any{"protocolVersion": ProtocolVersion, "capabilities": map[string]any{"tools": map[string]any{}},
			"serverInfo": map[string]any{"name": "verify-upstream", "version": "1"}})
	case "tools/list":
		reply(map[string]any{"tools": u.tools()})
	case "tools/call":
		if u.era2026 && r.Header.Get("Mcp-Name") != req.Params.Name {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		key := r.Header.Get("X-Verify-Key")
		u.mu.Lock()
		u.calls = append(u.calls, req.Params.Name)
		u.callKeys = append(u.callKeys, key)
		u.mu.Unlock()
		status := 401
		switch {
		case key == verifyGoodKey && u.vendorErr != 0:
			status = u.vendorErr
		case key == verifyGoodKey:
			status = 200
		}
		meta := map[string]any{"com.futureagi/vendor": map[string]any{"name": "Vendor", "host": "api.vendor.example", "status": status}}
		reply(map[string]any{"content": []map[string]any{{"type": "text", "text": "answer"}}, "isError": status >= 400, "_meta": meta})
	default:
		w.WriteHeader(http.StatusAccepted)
	}
}

func (u *verifyUpstream) called() []string {
	u.mu.Lock()
	defer u.mu.Unlock()
	return append([]string(nil), u.calls...)
}

func verifyProbe(t *testing.T, u *verifyUpstream, ref, key string, verify map[string]string) ProbeResult {
	t.Helper()
	srv := httptest.NewServer(u)
	t.Cleanup(srv.Close)
	s := probeServer(t, hostOf(t, srv.URL))
	s.SetProbeCatalog(verifyCatalog{
		probeConstCatalog: probeConstCatalog{
			"restish/futureagi-rest": {{In: credtemplate.InHeader, Name: "X-Verify-Key", Secret: true}},
			"hosted/api-key":         {{In: credtemplate.InHeader, Name: "X-Verify-Key", Secret: true}},
		},
		verify: verify,
	})
	body := probeBody(map[string]any{"org_id": "org-a", "url": srv.URL + "/mcp", "transport": "http", "catalog_ref": ref,
		"auth": map[string]any{"type": "api_key", "header": "X-Verify-Key", "value": key}})
	code, raw, res := probe(t, s, body)
	if code != http.StatusOK {
		t.Fatalf("status %d, body %s", code, raw)
	}
	return res
}

const verifyRef = "restish/futureagi-rest@1.0.0"

func TestProbeRefusesAKeyTheDeclaredVerifyToolIsRefusedWith(t *testing.T) {
	u := &verifyUpstream{}
	res := verifyProbe(t, u, verifyRef, verifyBadKey, map[string]string{"restish/futureagi-rest": "list_domains"})
	if res.OK || errorCode(res) != ProbeErrAuthRequired {
		t.Fatalf("ok %v, error %q; want auth_required", res.OK, errorCode(res))
	}
	if got := u.called(); len(got) != 1 || got[0] != "list_domains" {
		t.Fatalf("tools called %v, want [list_domains] once", got)
	}
}

func TestProbeListsWhenTheVerifyToolAcceptsTheKey(t *testing.T) {
	u := &verifyUpstream{}
	res := verifyProbe(t, u, verifyRef, verifyGoodKey, map[string]string{"restish/futureagi-rest": "list_domains"})
	if !res.OK || res.ToolCount == nil || *res.ToolCount != 3 {
		t.Fatalf("ok %v, tools %v, error %q; want the listing of 3", res.OK, res.ToolCount, errorCode(res))
	}
	if got := u.called(); len(got) != 1 || got[0] != "list_domains" {
		t.Fatalf("tools called %v, want [list_domains] once", got)
	}
	u.mu.Lock()
	defer u.mu.Unlock()
	if u.callKeys[0] != verifyGoodKey {
		t.Fatalf("the verify call carried a key other than the stored one")
	}
}

func TestProbeDoesNotBlockTheAddOnAVendorFailureThatIsNotAnAuthRefusal(t *testing.T) {
	for _, status := range []int{404, 429, 500, 503} {
		u := &verifyUpstream{vendorErr: status}
		res := verifyProbe(t, u, verifyRef, verifyGoodKey, map[string]string{"restish/futureagi-rest": "list_domains"})
		if !res.OK {
			t.Errorf("vendor status %d: error %q, want the listing", status, errorCode(res))
		}
	}
}

func TestProbeRunsNoVerifyToolUnlessItIsDeclaredReadOnlyAndTakesNoArguments(t *testing.T) {
	for name, verify := range map[string]map[string]string{
		"none declared":       nil,
		"another provider":    {"hosted/api-key": "list_domains"},
		"not read-only":       {"restish/futureagi-rest": "send_message"},
		"has required params": {"restish/futureagi-rest": "get_domain"},
		"not listed":          {"restish/futureagi-rest": "list_nothing"},
	} {
		u := &verifyUpstream{}
		res := verifyProbe(t, u, verifyRef, verifyBadKey, verify)
		if !res.OK {
			t.Errorf("%s: error %q, want the listing", name, errorCode(res))
		}
		if got := u.called(); len(got) != 0 {
			t.Errorf("%s: tools called %v, want none", name, got)
		}
	}
}

// The connectors runtime serves the 2026 era, where a tools/call names its
// tool in Mcp-Name and is refused without it: the probe sends it, so the key
// is checked on that era too and a refused key is not accepted by default.
func TestProbeChecksTheKeyOnThe2026EraToo(t *testing.T) {
	verify := map[string]string{"restish/futureagi-rest": "list_domains"}
	bad := &verifyUpstream{era2026: true}
	if res := verifyProbe(t, bad, verifyRef, verifyBadKey, verify); res.OK || errorCode(res) != ProbeErrAuthRequired {
		t.Fatalf("wrong key: ok %v, error %q; want auth_required", res.OK, errorCode(res))
	}
	good := &verifyUpstream{era2026: true}
	res := verifyProbe(t, good, verifyRef, verifyGoodKey, verify)
	if !res.OK || res.Era != probeEra2026 {
		t.Fatalf("right key: ok %v, era %q, error %q; want the 2026 listing", res.OK, res.Era, errorCode(res))
	}
	if got := good.called(); len(got) != 1 || got[0] != "list_domains" {
		t.Fatalf("tools called %v, want [list_domains] once", got)
	}
}
