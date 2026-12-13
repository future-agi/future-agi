package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/batch"
	"github.com/futureagi/agentcc-gateway/internal/config"
)

func syncRetirement733(t *testing.T, ks *auth.KeyStore, hash string) {
	t.Helper()
	app := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		json.NewEncoder(w).Encode(map[string]interface{}{
			"status": true, "result": []interface{}{},
			"retired":          []map[string]string{{"id": "retired-person", "key_hash": hash}},
			"config_conflicts": []string{hash},
			"snapshot":         map[string]interface{}{"complete": true, "issued_ever": 1},
		})
	}))
	defer app.Close()
	if err := auth.SyncKeysFromControlPlane(context.Background(), app.URL, "", ks); err != nil {
		t.Fatal(err)
	}
}

func Test733RetiredHashRefusedAcrossRoutesEmptySyncAndRestart(t *testing.T) {
	// The same config and persistent negative response are reused on restart.
	const raw = "sk-retirement-fixture-not-a-deployment-credential"
	hash := auth.HashKey(raw)
	for boot := 0; boot < 2; boot++ {
		srv := newMCPTestServer(t, true, func(cfg *config.Config) {
			cfg.ControlPlane.URL = "http://127.0.0.1:9"
			cfg.Auth.Enabled = true
			cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "deployment", Key: raw, KeyType: "internal"}}
		})
		t.Cleanup(srv.batchProcessor.Stop)
		before := httptest.NewRecorder()
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{}`))
		req.Header.Set("Authorization", "Bearer "+raw)
		srv.httpServer.Handler.ServeHTTP(before, req)
		if before.Code != 503 || !strings.Contains(before.Body.String(), "key_list_not_loaded") {
			t.Fatalf("before first list: %d %s", before.Code, before.Body.String())
		}
		for _, phase := range []string{"retirement_sync", "empty_sync"} {
			syncRetirement733(t, srv.keyStore, hash)
			for _, path := range []string{"/v1/chat/completions", "/mcp", "/v1/realtime?model=test", "/-/batches"} {
				request := httptest.NewRequest(http.MethodPost, path, strings.NewReader(`{}`))
				if strings.HasPrefix(path, "/v1/realtime") {
					request.Method = http.MethodGet
				}
				request.Header.Set("Authorization", "Bearer "+raw)
				if path == "/-/batches" {
					request.Header.Set("Authorization", "Bearer "+srv.cfg.Admin.Token)
					request.Header.Set(batch.KeyHeader, raw)
				}
				response := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(response, request)
				if response.Code != 401 {
					t.Errorf("boot=%d phase=%s path=%s: %d %s", boot, phase, path, response.Code, response.Body.String())
				}
			}
			// Direct server.go MCP adapter and realtime handler cannot bypass the gate.
			if _, ok := (&mcpKeyAuth{keyStore: srv.keyStore}).AuthenticateKey(raw); ok {
				t.Error("MCP adapter admitted retired hash")
			}
			realtime := NewRealtimeHandler(nil, nil, srv.keyStore, realtimeHandlerConfig{})
			request := httptest.NewRequest(http.MethodGet, "/v1/realtime?model=test", nil)
			request.Header.Set("Authorization", "Bearer "+raw)
			response := httptest.NewRecorder()
			realtime.HandleRealtime(response, request)
			if response.Code != 401 {
				t.Fatalf("direct realtime: %d", response.Code)
			}
		}
	}
}

func Test733AdminRefusesUnownedCreateAndConfigRevoke(t *testing.T) {
	ks := auth.NewKeyStore(config.AuthConfig{Keys: []config.AuthKeyConfig{{Key: "operator-test-seed", KeyType: "internal"}}}, true)
	handlers := NewKeyHandlers(ks, "admin-test-only")
	for _, body := range []string{`{"name":"unowned"}`, `{"name":"unowned","metadata":{"org_id":"org"}}`} {
		r := httptest.NewRequest(http.MethodPost, "/-/keys", strings.NewReader(body))
		setAdminAuth(r, "admin-test-only")
		w := httptest.NewRecorder()
		handlers.CreateKey(w, r)
		if w.Code != 400 {
			t.Fatalf("unowned create: %d", w.Code)
		}
	}
	key := ks.List()[0]
	r := httptest.NewRequest(http.MethodDelete, "/-/keys?key_id="+key.ID, nil)
	setAdminAuth(r, "admin-test-only")
	w := httptest.NewRecorder()
	handlers.RevokeKey(w, r)
	if w.Code != 409 || !strings.Contains(w.Body.String(), "config_key_not_revocable") {
		t.Fatalf("config revoke: %d %s", w.Code, w.Body.String())
	}
}

func Test733AdminCreateKeyFollowsPre733ControlPlaneAndLatch(t *testing.T) {
	ks := auth.NewKeyStore(config.AuthConfig{Enabled: true}, true)
	handlers := NewKeyHandlers(ks, "admin-test-only")

	postCreate := func(body string) *httptest.ResponseRecorder {
		r := httptest.NewRequest(http.MethodPost, "/-/keys", strings.NewReader(body))
		setAdminAuth(r, "admin-test-only")
		w := httptest.NewRecorder()
		handlers.CreateKey(w, r)
		return w
	}

	syncAnswer := func(body map[string]interface{}) {
		app := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			json.NewEncoder(w).Encode(body)
		}))
		defer app.Close()
		if err := auth.SyncKeysFromControlPlane(context.Background(), app.URL, "", ks); err != nil {
			t.Fatal(err)
		}
	}

	const orgOnlyBody = `{"name":"org-key","owner":"owner","metadata":{"org_id":"org-1"}}`
	const playgroundBody = `{"name":"__playground_org1__","owner":"playground","metadata":{"org_id":"org-1","purpose":"playground-testing","allow_policy_override":"true"}}`
	const personBody = `{"name":"person-key","owner":"owner","metadata":{"org_id":"org-1","user_id":"user-1"}}`

	// 1. Before any key sync: fail closed on unowned creates.
	if w := postCreate(orgOnlyBody); w.Code != http.StatusBadRequest || errorCode(t, w) != "person_required" {
		t.Fatalf("pre-sync org-only create = %d %s, want 400 person_required", w.Code, w.Body.String())
	}

	// 2. Pre-733 control plane sync (no snapshot): org-only and playground creates succeed.
	syncAnswer(map[string]interface{}{"status": true, "result": []interface{}{}})
	wOrg := postCreate(orgOnlyBody)
	if wOrg.Code != http.StatusCreated {
		t.Fatalf("pre-733 org-only create = %d %s, want 201", wOrg.Code, wOrg.Body.String())
	}
	var createdOrg struct {
		Key string `json:"key"`
	}
	if err := json.Unmarshal(wOrg.Body.Bytes(), &createdOrg); err != nil || ks.Authenticate(createdOrg.Key) == nil {
		t.Fatalf("pre-733 org-only created key did not authenticate: err=%v", err)
	}

	wPg := postCreate(playgroundBody)
	if wPg.Code != http.StatusCreated {
		t.Fatalf("pre-733 playground create = %d %s, want 201", wPg.Code, wPg.Body.String())
	}
	var createdPg struct {
		Key string `json:"key"`
	}
	if err := json.Unmarshal(wPg.Body.Bytes(), &createdPg); err != nil || ks.Authenticate(createdPg.Key) == nil {
		t.Fatalf("pre-733 playground created key did not authenticate: err=%v", err)
	}

	// 3. First 733 sync latches semantics: drops pre-733 unowned keys and rejects new unowned creates.
	syncAnswer(map[string]interface{}{
		"status":           true,
		"result":           []interface{}{},
		"retired":          []interface{}{},
		"config_conflicts": []string{},
		"snapshot":         map[string]interface{}{"complete": true, "issued_ever": 1},
	})
	if ks.Authenticate(createdOrg.Key) != nil || ks.Authenticate(createdPg.Key) != nil {
		t.Fatal("733 latch did not drop unowned keys created in pre-733 mode")
	}
	for _, body := range []string{orgOnlyBody, playgroundBody} {
		if w := postCreate(body); w.Code != http.StatusBadRequest || errorCode(t, w) != "person_required" {
			t.Fatalf("post-733 unowned create = %d %s, want 400 person_required", w.Code, w.Body.String())
		}
	}
	wPerson := postCreate(personBody)
	if wPerson.Code != http.StatusCreated {
		t.Fatalf("post-733 person create = %d %s, want 201", wPerson.Code, wPerson.Body.String())
	}
	var createdPerson struct {
		Key string `json:"key"`
	}
	if err := json.Unmarshal(wPerson.Body.Bytes(), &createdPerson); err != nil || ks.Authenticate(createdPerson.Key) == nil {
		t.Fatalf("post-733 person created key did not authenticate: err=%v", err)
	}

	// 4. Subsequent pre-733 answer does not revert the latch.
	syncAnswer(map[string]interface{}{"status": true, "result": []interface{}{}})
	if w := postCreate(orgOnlyBody); w.Code != http.StatusBadRequest || errorCode(t, w) != "person_required" {
		t.Fatalf("post-latch stale pre-733 org-only create = %d %s, want 400 person_required", w.Code, w.Body.String())
	}
}
