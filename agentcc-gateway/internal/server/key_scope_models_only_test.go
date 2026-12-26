package server

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// FA-2 (one-key design): a per-deployment grant is a gateway key whose
// reserved metadata scopes = "models". Through the full middleware chain it
// reaches POST /v1/chat/completions, /v1/embeddings, /v1/responses,
// /v1/messages and /v1/messages/count_tokens (keyscope.modelRoutes), and
// every other mounted route (MCP and its virtual servers, GET /v1/models,
// admin, A2A, ...) answers 403 key_scope_denied. An unrestricted key on MCP
// is unchanged.

func TestModelsOnlyKeyIsRefusedOffTheModelRoutes(t *testing.T) {
	srv := newKeyScopeTestServer(t, "models")
	routes := registeredRoutes(t, srv, "/")
	requireExemplars(t, routes, "POST /mcp", "GET /mcp", "POST /mcp/v/{vs_id}", "GET /mcp/v/{vs_id}",
		"GET /v1/models", "GET /-/keys", "POST /-/keys", "POST /v1/a2a")
	for _, rt := range routes {
		name := rt.Method + " " + rt.Pattern
		if modelScopeRoutes[name] {
			continue
		}
		// Trigger ingress is authenticated by the vendor signature, not a gateway key.
		if name == "POST /v1/connectors/triggers/{endpointId}" {
			continue
		}
		// The key where the route reads one: a Bearer, and x-api-key, or
		// x-goog-api-key on the Gemini routes, which do not read x-api-key.
		alt := "x-api-key"
		if strings.HasPrefix(rt.Pattern, "/v1beta/") {
			alt = "x-goog-api-key"
		}
		for hdr, val := range map[string]string{"Authorization": "Bearer " + scopedKey, alt: scopedKey} {
			w := serveScopeHeader(t, srv, rt.Method, concretePath(rt.Pattern), hdr, val)
			if !scopeDenied(t, w.Code, w.Body.String()) {
				t.Errorf("%s with a models-only key in %s: status %d, want 403 %s. Body: %s",
					name, hdr, w.Code, codeScopeDeny, w.Body.String())
			}
		}
	}
	for _, target := range []string{"/mcp", "/mcp/", "//mcp", "/x/../mcp", "/mcp/v/vs-fa2", "/mcp/./v/vs-fa2"} {
		for _, method := range []string{http.MethodGet, http.MethodPost} {
			if w := serveCanonical(t, srv, method, target, "Bearer "+scopedKey); !scopeDenied(t, w.Code, w.Body.String()) {
				t.Errorf("%s %s with a models-only key: status %d, want 403 %s", method, target, w.Code, codeScopeDeny)
			}
		}
	}
}

func TestModelsOnlyKeyReachesTheModelRoutes(t *testing.T) {
	srv := newKeyScopeTestServer(t, "models")
	for path, body := range map[string]string{
		"/v1/chat/completions": `{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`,
		"/v1/embeddings":       `{"model":"gpt-4o","input":"hi"}`,
		"/v1/responses":        `{"model":"gpt-4o","input":"hi"}`,
	} {
		if w := serveScopePost(srv, path, body, scopedKey); w.Code != http.StatusOK {
			t.Errorf("POST %s with a models-only key: status %d, want 200 from the fake upstream. Body: %s", path, w.Code, w.Body.String())
		}
	}
}

func TestUnscopedKeyOnMCPIsUnchangedByScopes(t *testing.T) {
	srv := newKeyScopeTestServer(t, "models")
	for _, rt := range registeredRoutes(t, srv, scopeMCPPath) {
		w := serveCanonical(t, srv, rt.Method, concretePath(rt.Pattern), "Bearer "+unscopedKey)
		if scopeDenied(t, w.Code, w.Body.String()) || w.Code == http.StatusUnauthorized {
			t.Errorf("%s %s with an unrestricted key: status %d. Body: %s", rt.Method, rt.Pattern, w.Code, w.Body.String())
		}
	}
	w := serveScopePost(srv, scopeMCPPath, `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18",`+
		`"capabilities":{},"clientInfo":{"name":"fa2","version":"1"}}}`, unscopedKey)
	if w.Code != http.StatusOK {
		t.Fatalf("POST /mcp initialize with an unrestricted key: status %d, want 200. Body: %s", w.Code, w.Body.String())
	}
}

func serveScopePost(srv *Server, path, body, key string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json, text/event-stream")
	req.Header.Set("Authorization", "Bearer "+key)
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	return w
}
