package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"time"
)

// A change of a key reaches a gateway that does not have the key yet whole, through the
// copy that the changed gateway leaves.
func TestAnEditedKeyReachesTheOtherGatewayWhole(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"c","object":"chat.completion","model":"gpt-4o-mini","choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`))
	}))
	t.Cleanup(upstream.Close)
	send := func(t *testing.T, srv *Server, method, path, bearer, body string) *httptest.ResponseRecorder {
		t.Helper()
		req := httptest.NewRequest(method, path, strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+bearer)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}
	const admin = "playground-admin-token"
	const chat = `{"model":"gpt-4o-mini","messages":[{"role":"user","content":"hello"}]}`
	past, later := time.Now().Add(-time.Second).Format(time.RFC3339), time.Now().Add(time.Hour).Format(time.RFC3339)
	for _, tc := range []struct {
		name, query, body string
		status            int // of the next call
	}{
		{"nothing", "", `{}`, http.StatusOK},
		{"an expiry that has passed", "&expires_at=" + url.QueryEscape(past), `{}`, http.StatusUnauthorized},
		{"a later expiry", "&expires_at=" + url.QueryEscape(later), `{}`, http.StatusOK},
		{"no expiry", "&expires_at=", `{}`, http.StatusOK},
		{"the model is taken away", "", `{"models":["gpt-4o"]}`, http.StatusForbidden},
		{"the provider is taken away", "", `{"providers":["anthropic"]}`, http.StatusForbidden},
		{"the address is taken away", "", `{"allowed_ips":["203.0.113.9"]}`, http.StatusForbidden},
	} {
		t.Run(tc.name, func(t *testing.T) {
			shared := newMemorySharedKeyStore()
			one, two := newPlaygroundReplica(t, upstream.URL, shared), newPlaygroundReplica(t, upstream.URL, shared)
			w := send(t, one, http.MethodPost, "/-/keys", admin, `{"name":"k","metadata":{"org_id":"org-playground"}}`)
			var key struct{ ID, Key string }
			if err := json.Unmarshal(w.Body.Bytes(), &key); err != nil || w.Code != http.StatusCreated {
				t.Fatalf("create -> %d %s", w.Code, w.Body)
			}
			if w := send(t, one, http.MethodPost, "/v1/chat/completions", key.Key, chat); w.Code != http.StatusOK {
				t.Fatalf("before the change -> %d %s", w.Code, w.Body)
			}
			if w := send(t, one, http.MethodPut, "/-/keys/"+key.ID+"?v=1"+tc.query, admin, tc.body); w.Code != http.StatusOK {
				t.Fatalf("the change -> %d %s", w.Code, w.Body)
			}
			for name, srv := range map[string]*Server{"the changed gateway": one, "the other gateway": two} {
				if w := send(t, srv, http.MethodPost, "/v1/chat/completions", key.Key, chat); w.Code != tc.status {
					t.Errorf("%s -> %d %s, want %d", name, w.Code, w.Body, tc.status)
				}
			}
		})
	}
	t.Run("an expiry that nobody can read", func(t *testing.T) {
		srv := newPlaygroundReplica(t, upstream.URL, newMemorySharedKeyStore())
		var key struct{ ID, Key string }
		_ = json.Unmarshal(send(t, srv, http.MethodPost, "/-/keys", admin, `{"name":"k","metadata":{"org_id":"org-playground"}}`).Body.Bytes(), &key)
		for _, query := range []string{"expires_at=soon", "expires_at=" + url.QueryEscape(later) + "&expires_at=" + url.QueryEscape(past)} {
			w := send(t, srv, http.MethodPut, "/-/keys/"+key.ID+"?"+query, admin, `{"name":"renamed"}`)
			if w.Code != http.StatusBadRequest || !strings.Contains(w.Body.String(), "invalid_expires_at") {
				t.Errorf("%s -> %d %s, want 400 invalid_expires_at", query, w.Code, w.Body)
			}
		}
	})
}
