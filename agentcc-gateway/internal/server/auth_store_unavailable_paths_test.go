package server

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
)

const storeDownKey = "sk-agentcc-store-down-valid"

// storeDownKeys holds one valid key whose revocation state cannot be read,
// as when the Redis breaker is open under load.
func storeDownKeys(t *testing.T) *auth.KeyStore {
	t.Helper()
	ks := auth.NewKeyStore(config.AuthConfig{Enabled: true, Keys: []config.AuthKeyConfig{{Name: "valid", Key: storeDownKey}}})
	ks.SetRevocationChecker(func(context.Context, *auth.APIKey) (bool, error) {
		return false, errors.New("redis circuit breaker open")
	})
	return ks
}

func requireStoreUnavailable(t *testing.T, w *httptest.ResponseRecorder, what string) {
	t.Helper()
	if w.Code != http.StatusServiceUnavailable {
		t.Fatalf("%s: status = %d, want 503 (a valid key is never 401 on a store outage); body: %s", what, w.Code, w.Body.String())
	}
	if w.Header().Get("Retry-After") == "" {
		t.Fatalf("%s: 503 without Retry-After", what)
	}
	if !strings.Contains(w.Body.String(), "auth_store_unavailable") {
		t.Fatalf("%s: body %s missing auth_store_unavailable", what, w.Body.String())
	}
}

func TestRealtimeAuthStoreUnavailableIs503(t *testing.T) {
	rh := NewRealtimeHandler(nil, nil, storeDownKeys(t), realtimeHandlerConfig{})
	r := httptest.NewRequest(http.MethodGet, "/v1/realtime?model=test", nil)
	r.Header.Set("Authorization", "Bearer "+storeDownKey)
	w := httptest.NewRecorder()
	rh.HandleRealtime(w, r)
	requireStoreUnavailable(t, w, "realtime")
}

func TestInspectionAuthStoreUnavailableIs503(t *testing.T) {
	for _, mode := range []string{inspectionAuthStandard, inspectionAuthMiddleware, inspectionAuthCatalog} {
		t.Run(mode, func(t *testing.T) {
			rt := &Router{}
			rt.configureInspection(nil, storeDownKeys(t), config.IPACLConfig{}, nil, 0)
			r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
			r.Header.Set("Authorization", "Bearer "+storeDownKey)
			w := httptest.NewRecorder()
			called := false
			rt.dispatch(w, r, RouteInspection{Auth: mode}, func(http.ResponseWriter, *http.Request) { called = true })
			if called {
				t.Fatal("handler ran for a key that could not be checked")
			}
			requireStoreUnavailable(t, w, "inspection "+mode)
		})
	}
}

func TestMCPKeyAuthReportsStoreUnavailable(t *testing.T) {
	a := &mcpKeyAuth{keyStore: storeDownKeys(t)}
	if _, valid, err := a.AuthenticateKeyContext(context.Background(), storeDownKey); valid || !errors.Is(err, auth.ErrAuthStoreUnavailable) {
		t.Fatalf("valid=%v err=%v, want false and ErrAuthStoreUnavailable", valid, err)
	}
}

func TestScheduledCallerAuthStoreUnavailableIs503(t *testing.T) {
	h := &Handlers{keyStore: storeDownKeys(t)}
	r := httptest.NewRequest(http.MethodGet, "/v1/scheduled/jobs", nil)
	r.Header.Set("Authorization", "Bearer "+storeDownKey)
	w := httptest.NewRecorder()
	if _, ok := h.admitScheduledCaller(w, r); ok {
		t.Fatal("caller admitted while the key store is down")
	}
	requireStoreUnavailable(t, w, "scheduled")
}
