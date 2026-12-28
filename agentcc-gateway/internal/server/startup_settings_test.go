package server

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	ipaclplugin "github.com/futureagi/agentcc-gateway/internal/plugins/ipacl"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	newListedOrg = "5b0c3f0e-8d4a-4a56-9d0f-2f6f2a7f1c10"
	newPlainOrg  = "5b0c3f0e-8d4a-4a56-9d0f-2f6f2a7f1c11"
)

// keyRoutes are routes that take an organization's key. Some never run the
// pipeline and call no provider.
var keyRoutes = []struct{ method, path string }{
	{http.MethodGet, "/v1/models"},
	{http.MethodGet, "/v1/key"},
	{http.MethodGet, "/v1/files"},
	{http.MethodPost, "/v1/files"},
	{http.MethodGet, "/v1/files/file-1"},
	{http.MethodGet, "/v1/files/file-1/content"},
	{http.MethodDelete, "/v1/files/file-1"},
	{http.MethodGet, "/v1/batches"},
	{http.MethodPost, "/v1/batches"},
	{http.MethodGet, "/v1/responses/resp_1"},
	{http.MethodPost, "/v1/responses"},
	{http.MethodPost, "/v1/chat/completions"},
	{http.MethodPost, "/v1/messages"},
	{http.MethodPost, "/v1/embeddings"},
	{http.MethodGet, "/v1/realtime?model=m"},
	{http.MethodPost, "/v1beta/models/m:generateContent"},
}

// TestAKeyIsTakenOnlyWithItsOrganizationsSettings starts with the keys here and
// the settings not. The load brings one organization an address list, which holds
// on each of these routes, and says nothing of the other.
func TestAKeyIsTakenOnlyWithItsOrganizationsSettings(t *testing.T) {
	const listed = `{"ip_acl": {"enabled": true, "allow": ["203.0.113.7"]}}`
	app := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		result := `"org-listed": ` + listed
		if r.URL.Query().Get("limit") == "1" { // the question for one new organization
			result = ""
			if r.URL.Query().Get("after_id") < newListedOrg {
				result = `"` + newListedOrg + `": ` + listed
			}
		}
		_, _ = w.Write([]byte(`{"status": true, "result": {` + result + `}}`))
	}))
	defer app.Close()

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.ControlPlane = config.ControlPlaneConfig{URL: app.URL, SyncOnStartup: true}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	ks := auth.NewKeyStore(cfg.Auth, true)
	store := tenant.NewStore()
	store.AwaitSettings(app.URL, "")
	ks.SetOnNewOrg(store.MeetOrg)
	engine := pipeline.NewEngine(ipaclplugin.New(config.IPACLConfig{}, store), authplugin.New(ks, true))
	srv := New(cfg, "", registry, engine, ks, nil, nil, nil, testModelDBPtr(), store, nil)
	releaseTestServer(t, srv)
	readyEpoch733(srv)
	srv.ready.Store(true)

	keyOf := func(org string) string { return "sk-agentcc-settings-" + org }
	var keys []auth.SyncedKey
	for _, org := range []string{"org-listed", "org-plain"} {
		keys = append(keys, auth.SyncedKey{ID: "key-" + org, Name: org, KeyHash: auth.HashKey(keyOf(org)),
			Metadata: map[string]string{"org_id": org, "user_id": "user-1"}})
	}
	ks.SyncFromHashes(keys)

	do := func(method, path, key string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(method, path, strings.NewReader(`{}`))
		req.RemoteAddr = "198.51.100.9:4711"
		req.Header.Set("Authorization", "Bearer "+key)
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}
	for _, org := range []string{"org-listed", "org-plain"} {
		for _, route := range keyRoutes {
			w := do(route.method, route.path, keyOf(org))
			if w.Code != http.StatusServiceUnavailable || w.Header().Get("Retry-After") == "" ||
				!strings.Contains(w.Body.String(), middleware.CodeGatewayStarting) {
				t.Errorf("before the settings: %s %s of %s = %d, Retry-After %q, %s; want 503 %s",
					route.method, route.path, org, w.Code, w.Header().Get("Retry-After"), w.Body.String(), middleware.CodeGatewayStarting)
			}
		}
	}
	if w := do(http.MethodGet, "/readyz", ""); w.Code != http.StatusServiceUnavailable {
		t.Errorf("/readyz before the settings = %d, want 503", w.Code)
	}

	if err := tenant.SyncFromControlPlane(context.Background(), app.URL, "", store); err != nil {
		t.Fatal(err)
	}
	for _, route := range keyRoutes {
		if w := do(route.method, route.path, keyOf("org-listed")); w.Code != http.StatusForbidden {
			t.Errorf("with the settings: %s %s = %d %s, want the address list's 403", route.method, route.path, w.Code, w.Body.String())
		}
		// The load said nothing of this one: it has no settings, and is served.
		if w := do(route.method, route.path, keyOf("org-plain")); strings.Contains(w.Body.String(), middleware.CodeGatewayStarting) {
			t.Errorf("an organization without settings still waits: %s %s = %d %s", route.method, route.path, w.Code, w.Body.String())
		}
	}
	if w := do(http.MethodGet, "/v1/models", keyOf("org-plain")); w.Code != http.StatusOK {
		t.Errorf("/v1/models of an organization without settings = %d %s, want 200", w.Code, w.Body.String())
	}

	// Two organizations come to the running gateway, and no load runs. Their first
	// calls find the one's address list, and that the other has no settings.
	for org, want := range map[string]int{newListedOrg: http.StatusForbidden, newPlainOrg: http.StatusOK} {
		ks.LoadFromHashes([]auth.SyncedKey{{ID: "key-" + org, Name: org, KeyHash: auth.HashKey(keyOf(org)),
			Metadata: map[string]string{"org_id": org, "user_id": "user-1"}}})
		if w := do(http.MethodGet, "/v1/models", keyOf(org)); w.Code != want {
			t.Errorf("the first call of an organization new to the gateway (%s) = %d %s, want %d", org, w.Code, w.Body.String(), want)
		}
	}
}
