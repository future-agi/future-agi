package mcp

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp/protocol"
)

// The typed decode of the envelope matches member names ignoring case, so
// HandlePost checks the reserved members on the raw body first. An alias
// ("Method") alone, or beside the exact name, never chooses the method that
// is dispatched.
func TestHandlePostRefusesEnvelopeAliases(t *testing.T) {
	s := newTestServer(t)
	defer s.Close()
	post := func(body string) *httptest.ResponseRecorder {
		t.Helper()
		req := httptest.NewRequest(http.MethodPost, "/mcp", strings.NewReader(body))
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		s.HandlePost(w, req)
		return w
	}

	if resp := decodeResponse(t, post(`{"jsonrpc":"2.0","id":1,"method":"ping"}`)); resp.Error != nil {
		t.Fatalf("exact envelope refused: %+v", resp.Error)
	}
	for name, body := range map[string]string{
		"method alias":              `{"jsonrpc":"2.0","id":1,"Method":"ping"}`,
		"method plus alias":         `{"jsonrpc":"2.0","id":1,"method":"ping","Method":"tools/list"}`,
		"alias before method":       `{"jsonrpc":"2.0","id":1,"METHOD":"tools/list","method":"ping"}`,
		"params alias":              `{"jsonrpc":"2.0","id":1,"method":"ping","Params":{}}`,
		"id alias":                  `{"jsonrpc":"2.0","ID":1,"method":"ping"}`,
		"jsonrpc alias":             `{"JSONRPC":"2.0","id":1,"method":"ping"}`,
		"long s folds to s (Go)":    `{"jsonrpc":"2.0","id":1,"method":"ping","paramſ":{}}`,
		"dotless i alias of id":     `{"jsonrpc":"2.0","ıd":1,"method":"ping"}`,
		"method alias, no id field": `{"jsonrpc":"2.0","Method":"tools/list"}`,
	} {
		w := post(body)
		resp := decodeResponse(t, w)
		if resp.Error == nil {
			t.Fatalf("%s: served %s, want a refusal", name, w.Body.String())
		}
		if resp.Error.Code != ErrCodeInvalidRequest && resp.Error.Code != ErrCodeParse {
			t.Fatalf("%s: JSON-RPC error %d, want %d", name, resp.Error.Code, ErrCodeInvalidRequest)
		}
	}
}

// A 2026-07-28 request whose envelope carries an alias is refused with HTTP
// 400 and -32020 before routing, policy and metering: no hook runs and the
// upstream receives nothing.
func TestHandlePostRefusesEnvelopeAliasesOnStatelessRequest(t *testing.T) {
	up := startM11Upstream(t, false)
	s, hooks := newM11Server(t, up)
	post := func(body string) *httptest.ResponseRecorder {
		t.Helper()
		req := httptest.NewRequest(http.MethodPost, "/mcp", strings.NewReader(body))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Accept", "application/json, text/event-stream")
		req.Header.Set("MCP-Protocol-Version", protocol.Version2026)
		req.Header.Set("Mcp-Method", MethodToolsList)
		return serveM11(s, req)
	}
	params := `{"_meta":` + m11MetaJSON + `}`

	for name, body := range map[string]string{
		"method alias":      `{"jsonrpc":"2.0","id":1,"Method":"tools/list","params":` + params + `}`,
		"method plus alias": `{"jsonrpc":"2.0","id":1,"method":"tools/list","Method":"ping","params":` + params + `}`,
		"params alias":      `{"jsonrpc":"2.0","id":1,"method":"tools/list","PARAMS":` + params + `}`,
	} {
		m11Refused(t, post(body), http.StatusBadRequest, protocol.CodeHeaderMismatch)
		if len(hooks.ran()) != 0 || up.received() != 0 {
			t.Fatalf("%s: the request reached hooks %v / upstream %d", name, hooks.ran(), up.received())
		}
	}
	// Control: the same request spelled exactly is served.
	if w := post(`{"jsonrpc":"2.0","id":1,"method":"tools/list","params":` + params + `}`); w.Code != http.StatusOK {
		t.Fatalf("exact envelope: HTTP %d %s", w.Code, w.Body.String())
	} else if resp := decodeResponse(t, w); resp.Error != nil {
		t.Fatalf("exact envelope refused: %+v", resp.Error)
	}
}
