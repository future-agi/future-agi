package mcp

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
)

func requireMCPStoreUnavailable(t *testing.T, w *httptest.ResponseRecorder, what string) {
	t.Helper()
	if w.Code != http.StatusServiceUnavailable {
		t.Fatalf("%s: status = %d, want 503 (never 401 for a key the store could not check); body: %s", what, w.Code, w.Body.String())
	}
	if w.Header().Get("Retry-After") == "" {
		t.Fatalf("%s: 503 without Retry-After", what)
	}
	var msg Message
	if err := json.Unmarshal(w.Body.Bytes(), &msg); err != nil || msg.Error == nil {
		t.Fatalf("%s: body is not a JSON-RPC error: %s", what, w.Body.String())
	}
	var data struct {
		Code string `json:"code"`
	}
	_ = json.Unmarshal(msg.Error.Data, &data)
	if data.Code != AuthStoreUnavailable {
		t.Fatalf("%s: data.code = %q, want %q", what, data.Code, AuthStoreUnavailable)
	}
}

func TestIdentityAuthStoreUnavailableIs503(t *testing.T) {
	s, ks := newIdentityServer(t, false)
	ks.SetRevocationChecker(func(context.Context, *auth.APIKey) (bool, error) {
		return false, errors.New("redis circuit breaker open")
	})
	requireMCPStoreUnavailable(t, postMCP(t, s, toolsListMsg(), bearer(m8KeyShared)), "identity tools/list")
	// An unknown key is still a 401.
	requireAuthError(t, postMCP(t, s, toolsListMsg(), bearer("not-a-key")), AuthInvalidAPIKey, "unknown key")
}

type storeDownKeyAuth struct{}

func (storeDownKeyAuth) AuthenticateKey(string) (KeyGrant, bool) { return KeyGrant{}, false }
func (storeDownKeyAuth) AuthenticateKeyContext(context.Context, string) (KeyGrant, bool, error) {
	return KeyGrant{}, false, fmt.Errorf("%w: breaker open", auth.ErrAuthStoreUnavailable)
}

func TestKeyAuthenticatorContextStoreUnavailableIs503(t *testing.T) {
	s := newTestServer(t)
	defer s.Close()
	s.SetKeyAuth(storeDownKeyAuth{})
	requireMCPStoreUnavailable(t, postMCP(t, s, toolsListMsg(), bearer("sk-any")), "key authenticator tools/list")
}
