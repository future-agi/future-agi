package server

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
)

// The virtual server org A owns, and an id no org has.
const (
	crossOrgVS      = "vs_01M4ZEB9E0J3AADR85Z4T44A0A"
	crossOrgUnknown = "vs_01M4ZEB9E0J3AADR85Z4T44Z0Z"
	crossOrgA       = "org-cross-a"
	crossOrgB       = "org-cross-b"
)

// crossOrgKeys are one key of org A and one of org B.
type crossOrgKeys struct{}

func (crossOrgKeys) AuthenticateKey(raw string) (mcp.KeyGrant, bool) {
	switch raw {
	case "key-org-a":
		return mcp.KeyGrant{KeyID: "ka", OrgID: crossOrgA}, true
	case "key-org-b":
		return mcp.KeyGrant{KeyID: "kb", OrgID: crossOrgB}, true
	}
	return mcp.KeyGrant{}, false
}

// crossOrgSignIn signs in a user of org A ("signed-in-a") or of org B
// ("signed-in-b"), each for the address it is presented at.
type crossOrgSignIn struct{}

func (crossOrgSignIn) Verify(_ context.Context, token, _ string) (*mcp.Principal, error) {
	switch token {
	case "signed-in-a":
		return &mcp.Principal{Kind: mcp.PrincipalOAuth, OrgID: crossOrgA, UserID: "user-a", ClientID: "client", Scopes: []string{"mcp:tools", "mcp:resources", "mcp:prompts"}}, nil
	case "signed-in-b":
		return &mcp.Principal{Kind: mcp.PrincipalOAuth, OrgID: crossOrgB, UserID: "user-b", ClientID: "client", Scopes: []string{"mcp:tools", "mcp:resources", "mcp:prompts"}}, nil
	case "key-org-a", "key-org-b":
		return nil, nil
	}
	return nil, errors.New("unknown token")
}

// newCrossOrgServer is a gateway serving two orgs: org A owns crossOrgVS,
// whose one member offers the tool search; org B has a server of its own
// and no virtual server.
func newCrossOrgServer(t *testing.T) *Server {
	t.Helper()
	a := &adminUpstream{tools: []string{"search"}}
	b := &adminUpstream{tools: []string{"lookup"}}
	srv := newTenancyServer(t, map[string]*adminUpstream{"http://a.example": a, "http://b.example": b})
	m := srv.MCP()
	m.Registry().SetOrgSource(func(orgID string) mcp.MemberSource {
		_, pool, err := m.Tenancy().Resolve(orgID)
		if err != nil {
			return nil
		}
		return mcp.PoolMembers(pool, m.Registry().Separator())
	})
	deps := *m.Deps()
	deps.BearerVerifier = crossOrgSignIn{}
	m.SetDeps(deps)
	m.SetKeyAuth(crossOrgKeys{})
	putOrg(t, srv, crossOrgA, `{"mcp":{"enabled":true,"access":{"default":"allow"},"servers":{"github":{"url":"http://a.example"}},`+
		`"virtual_servers":{"eng":{"id":"`+crossOrgVS+`","members":["github"],"access":{"default_for_org":true}}}}}`)
	putOrg(t, srv, crossOrgB, `{"mcp":{"enabled":true,"access":{"default":"allow"},"servers":{"docs":{"url":"http://b.example"}}}}`)
	deadline := time.Now().Add(3 * time.Second)
	for {
		w := serve(srv, "GET", "/-/mcp/tools?org_id="+crossOrgA, "", "Bearer mcp-admin")
		if strings.Contains(w.Body.String(), "search") {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("org A's pool is not ready: %s", w.Body.String())
		}
		time.Sleep(10 * time.Millisecond)
	}
	return srv
}

const crossOrgInit = `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"t","version":"1"}}}`

// crossOrgPost posts body to path with the credential and, when set, the
// session.
func crossOrgPost(srv *Server, path, body, credential, session string) *httptest.ResponseRecorder {
	r := httptest.NewRequest("POST", path, strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("Accept", "application/json, text/event-stream")
	r.Header.Set("MCP-Protocol-Version", "2025-06-18")
	r.Header.Set("Authorization", "Bearer "+credential)
	if session != "" {
		r.Header.Set("MCP-Session-Id", session)
	}
	return serveRequest(srv, r)
}

func crossOrgRequest(id int, method, params string) string {
	return `{"jsonrpc":"2.0","id":` + strconv.Itoa(id) + `,"method":"` + method + `","params":` + params + `}`
}

// sameAnswer fails unless got is exactly want: status, body and headers.
func sameAnswer(t *testing.T, label string, got, want *httptest.ResponseRecorder) {
	t.Helper()
	if got.Code != want.Code || got.Body.String() != want.Body.String() {
		t.Fatalf("%s = %d %s, want exactly the unknown virtual server's %d %s", label, got.Code, got.Body.String(), want.Code, want.Body.String())
	}
	// Only the ids every request is given may differ; every other header,
	// its name and its value, is the same.
	perRequest := map[string]bool{"Date": true, "X-Agentcc-Request-Id": true, "X-Agentcc-Trace-Id": true, "X-Agentcc-Latency-Ms": true}
	strip := func(h http.Header) string {
		out := map[string][]string{}
		for k, v := range h {
			if perRequest[k] {
				v = nil
			}
			out[k] = v
		}
		b, _ := json.Marshal(out)
		return string(b)
	}
	if g, w := strip(got.Header()), strip(want.Header()); g != w {
		t.Fatalf("%s headers = %s, want the unknown virtual server's %s", label, g, w)
	}
}

// notFoundAnswer fails unless w is the virtual server not found answer.
func notFoundAnswer(t *testing.T, label string, w *httptest.ResponseRecorder) {
	t.Helper()
	if w.Code != http.StatusNotFound || !strings.Contains(w.Body.String(), `"virtual server not found"`) {
		t.Fatalf("%s = %d %s, want 404 virtual server not found", label, w.Code, w.Body.String())
	}
	if w.Header().Get("MCP-Session-Id") != "" {
		t.Fatalf("%s opened a session", label)
	}
}

// Another organization's key gets 404 not found at initialize, exactly what
// an address no organization has gets, and no session.
func TestAnotherOrgsKeyGetsNotFoundAtInitialize(t *testing.T) {
	srv := newCrossOrgServer(t)
	unknown := crossOrgPost(srv, "/mcp/v/"+crossOrgUnknown, crossOrgInit, "key-org-b", "")
	notFoundAnswer(t, "initialize of an unknown virtual server", unknown)
	foreign := crossOrgPost(srv, "/mcp/v/"+crossOrgVS, crossOrgInit, "key-org-b", "")
	notFoundAnswer(t, "initialize of org A's virtual server with org B's key", foreign)
	sameAnswer(t, "initialize of org A's virtual server with org B's key", foreign, unknown)
	bySlug := crossOrgPost(srv, "/mcp/v/eng", crossOrgInit, "key-org-b", "")
	sameAnswer(t, "initialize of org A's virtual server by slug with org B's key", bySlug, unknown)
}

// Every other method another organization's key sends to the address gets
// the same 404, before any tool is listed.
func TestAnotherOrgsKeyGetsNotFoundOnEveryMethod(t *testing.T) {
	srv := newCrossOrgServer(t)
	own := crossOrgPost(srv, "/mcp", crossOrgInit, "key-org-b", "")
	session := own.Header().Get("MCP-Session-Id")
	if own.Code != http.StatusOK || session == "" {
		t.Fatalf("org B's own initialize = %d %s", own.Code, own.Body.String())
	}
	for _, m := range []struct{ method, params string }{
		{"tools/list", `{}`},
		{"tools/call", `{"name":"github__search","arguments":{}}`},
		{"resources/list", `{}`},
		{"prompts/list", `{}`},
		{"ping", `{}`},
		{"logging/setLevel", `{"level":"info"}`},
		{"completion/complete", `{"ref":{"type":"ref/prompt","name":"x"},"argument":{"name":"a","value":"b"}}`},
	} {
		for _, sess := range []string{"", session} {
			body := crossOrgRequest(7, m.method, m.params)
			unknown := crossOrgPost(srv, "/mcp/v/"+crossOrgUnknown, body, "key-org-b", sess)
			if sess == "" || !chainedMethod[m.method] {
				notFoundAnswer(t, m.method+" on an unknown virtual server", unknown)
			} else if unknown.Code != http.StatusNotFound {
				// A session opened on /mcp is not one of the virtual server's.
				t.Fatalf("%s on an unknown virtual server with another address's session = %d %s, want 404", m.method, unknown.Code, unknown.Body.String())
			}
			foreign := crossOrgPost(srv, "/mcp/v/"+crossOrgVS, body, "key-org-b", sess)
			sameAnswer(t, m.method+" on org A's virtual server with org B's key", foreign, unknown)
			if strings.Contains(foreign.Body.String(), "search") {
				t.Fatalf("%s with org B's key named org A's tool: %s", m.method, foreign.Body.String())
			}
		}
	}
}

// chainedMethod are the methods whose own chain answers on a session.
var chainedMethod = map[string]bool{"tools/list": true, "tools/call": true, "resources/list": true, "prompts/list": true}

// A request the gateway refuses before it resolves the virtual server (here
// conflicting agent headers) opens no session on another organization's
// address either, and gets the same answer as on an unknown one.
func TestAnotherOrgsRefusedInitializeOpensNoSession(t *testing.T) {
	srv := newCrossOrgServer(t)
	post := func(vs string) *httptest.ResponseRecorder {
		r := httptest.NewRequest("POST", "/mcp/v/"+vs, strings.NewReader(crossOrgInit))
		r.Header.Set("Content-Type", "application/json")
		r.Header.Set("Accept", "application/json, text/event-stream")
		r.Header.Set("MCP-Protocol-Version", "2025-06-18")
		r.Header.Set("Authorization", "Bearer key-org-b")
		r.Header.Set("X-Agentcc-Agent-Id", "a1")
		r.Header.Set("X-Omega-Agent-Id", "b2")
		return serveRequest(srv, r)
	}
	unknown, foreign := post(crossOrgUnknown), post(crossOrgVS)
	if unknown.Code == http.StatusOK || unknown.Header().Get("MCP-Session-Id") != "" {
		t.Fatalf("refused initialize of an unknown virtual server = %d %s, want a refusal and no session", unknown.Code, unknown.Body.String())
	}
	sameAnswer(t, "refused initialize of org A's virtual server with org B's key", foreign, unknown)
}

// The owning organization's key opens a session and lists its tools.
func TestOwningOrgsKeyIsServedItsVirtualServer(t *testing.T) {
	srv := newCrossOrgServer(t)
	for _, addr := range []string{crossOrgVS, "eng"} {
		w := crossOrgPost(srv, "/mcp/v/"+addr, crossOrgInit, "key-org-a", "")
		session := w.Header().Get("MCP-Session-Id")
		if w.Code != http.StatusOK || session == "" {
			t.Fatalf("org A's initialize of /mcp/v/%s = %d %s, want 200 with a session", addr, w.Code, w.Body.String())
		}
		list := crossOrgPost(srv, "/mcp/v/"+addr, crossOrgRequest(2, "tools/list", `{}`), "key-org-a", session)
		if list.Code != http.StatusOK || !strings.Contains(list.Body.String(), `"github__search"`) {
			t.Fatalf("org A's tools/list on /mcp/v/%s = %d %s, want github__search", addr, list.Code, list.Body.String())
		}
	}
}

// A signed-in client is served its own organization's virtual server as
// before, and another organization's like an unknown one.
func TestSignedInClientIsServedOnlyItsOwnOrgsVirtualServer(t *testing.T) {
	srv := newCrossOrgServer(t)
	w := crossOrgPost(srv, "/mcp/v/"+crossOrgVS, crossOrgInit, "signed-in-a", "")
	session := w.Header().Get("MCP-Session-Id")
	if w.Code != http.StatusOK || session == "" {
		t.Fatalf("signed-in org A initialize = %d %s, want 200 with a session", w.Code, w.Body.String())
	}
	list := crossOrgPost(srv, "/mcp/v/"+crossOrgVS, crossOrgRequest(2, "tools/list", `{}`), "signed-in-a", session)
	if list.Code != http.StatusOK || !strings.Contains(list.Body.String(), `"github__search"`) {
		t.Fatalf("signed-in org A tools/list = %d %s, want github__search", list.Code, list.Body.String())
	}
	unknown := crossOrgPost(srv, "/mcp/v/"+crossOrgUnknown, crossOrgInit, "signed-in-b", "")
	notFoundAnswer(t, "signed-in org B initialize of an unknown virtual server", unknown)
	foreign := crossOrgPost(srv, "/mcp/v/"+crossOrgVS, crossOrgInit, "signed-in-b", "")
	sameAnswer(t, "signed-in org B initialize of org A's virtual server", foreign, unknown)
}

// An address no organization has is 404 not found for the owning
// organization's key too, at initialize and after.
func TestUnknownVirtualServerIsNotFoundAtInitialize(t *testing.T) {
	srv := newCrossOrgServer(t)
	byB := crossOrgPost(srv, "/mcp/v/"+crossOrgUnknown, crossOrgInit, "key-org-b", "")
	byA := crossOrgPost(srv, "/mcp/v/"+crossOrgUnknown, crossOrgInit, "key-org-a", "")
	notFoundAnswer(t, "org A's initialize of an unknown virtual server", byA)
	sameAnswer(t, "org A's initialize of an unknown virtual server", byA, byB)
	list := crossOrgPost(srv, "/mcp/v/"+crossOrgUnknown, crossOrgRequest(1, "tools/list", `{}`), "key-org-a", "")
	notFoundAnswer(t, "org A's tools/list of an unknown virtual server", list)
}
