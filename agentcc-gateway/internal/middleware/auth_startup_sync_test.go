package middleware

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func assertGatewayStartingResponse(t *testing.T, w *httptest.ResponseRecorder, anthropicShape bool) {
	t.Helper()
	if w.Code != http.StatusServiceUnavailable {
		t.Fatalf("status = %d, want 503; body: %s", w.Code, w.Body.String())
	}
	retryAfter := w.Header().Get("Retry-After")
	secs, err := strconv.Atoi(retryAfter)
	if err != nil || secs <= 0 {
		t.Fatalf("Retry-After = %q, want positive integer seconds", retryAfter)
	}
	if challenge := w.Header().Get("WWW-Authenticate"); challenge != "" {
		t.Fatalf("WWW-Authenticate = %q, want empty on 503", challenge)
	}
	if anthropicShape {
		var resp struct {
			Type  string `json:"type"`
			Error struct {
				Type    string `json:"type"`
				Message string `json:"message"`
				Code    string `json:"code"`
			} `json:"error"`
		}
		if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
			t.Fatalf("unmarshal anthropic error body %q: %v", w.Body.String(), err)
		}
		if resp.Type != "error" || resp.Error.Code != "gateway_starting" || resp.Error.Message == "" {
			t.Fatalf("anthropic error = %+v, want code gateway_starting with message", resp)
		}
		return
	}
	var resp models.ErrorResponse
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("unmarshal error body %q: %v", w.Body.String(), err)
	}
	if resp.Error.Code != "gateway_starting" || resp.Error.Type != models.ErrTypeServer || resp.Error.Message == "" {
		t.Fatalf("error = %+v, want type %q code gateway_starting with message", resp.Error, models.ErrTypeServer)
	}
}

func assertUnauthorizedKeyResponse(t *testing.T, w *httptest.ResponseRecorder) {
	t.Helper()
	if w.Code != http.StatusUnauthorized {
		t.Fatalf("status = %d, want 401; body: %s", w.Code, w.Body.String())
	}
	if retryAfter := w.Header().Get("Retry-After"); retryAfter != "" {
		t.Fatalf("Retry-After = %q, want empty on 401", retryAfter)
	}
	var resp models.ErrorResponse
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("unmarshal error body %q: %v", w.Body.String(), err)
	}
	if resp.Error.Code != "invalid_api_key" {
		t.Fatalf("error.code = %q, want invalid_api_key", resp.Error.Code)
	}
}

func TestKeyAuthBeforeFirstSyncReturnsGatewayStarting(t *testing.T) {
	const validKey = "sk-agentcc-startup-valid-001"
	ks := auth.NewKeyStore(config.AuthConfig{Enabled: true}, true)
	calls := 0
	handler := KeyAuth(ks, true, nil, testGatedRoots()...)(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		calls++
		w.WriteHeader(http.StatusNoContent)
	}))

	cases := []struct {
		name           string
		method         string
		path           string
		headers        map[string]string
		anthropicShape bool
	}{
		{
			name:    "chat bearer",
			method:  http.MethodPost,
			path:    "/v1/chat/completions",
			headers: map[string]string{"Authorization": "Bearer " + validKey},
		},
		{
			name:    "chat x-api-key",
			method:  http.MethodPost,
			path:    "/v1/chat/completions",
			headers: map[string]string{"x-api-key": validKey},
		},
		{
			name:           "messages x-api-key",
			method:         http.MethodPost,
			path:           "/v1/messages",
			headers:        map[string]string{"x-api-key": validKey},
			anthropicShape: true,
		},
		{
			name:    "genai x-goog-api-key",
			method:  http.MethodPost,
			path:    "/v1beta/models/gemini-2.0-flash:generateContent",
			headers: map[string]string{"x-goog-api-key": validKey},
		},
		{
			name:    "mcp bearer",
			method:  http.MethodPost,
			path:    "/mcp",
			headers: map[string]string{"Authorization": "Bearer " + validKey},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			req := httptest.NewRequest(tc.method, tc.path, nil)
			for k, v := range tc.headers {
				req.Header.Set(k, v)
			}
			w := httptest.NewRecorder()
			handler.ServeHTTP(w, req)
			if isGenAIPath(tc.path) {
				body := w.Body.String()
				if w.Code != http.StatusServiceUnavailable || w.Header().Get("Retry-After") != strconv.Itoa(GatewayStartingRetryAfterSec) ||
					!strings.Contains(body, `"status":"UNAVAILABLE"`) || !strings.Contains(body, `"reason":"gateway_starting"`) {
					t.Fatalf("status %d, Retry-After %q, body %s; want Google's 503", w.Code, w.Header().Get("Retry-After"), body)
				}
				return
			}
			assertGatewayStartingResponse(t, w, tc.anthropicShape)
		})
	}
	if calls != 0 {
		t.Fatalf("next handler called %d times before first sync, want 0", calls)
	}
}

func TestKeyAuthBeforeFirstSyncMissingAndKnownKeys(t *testing.T) {
	ks := auth.NewKeyStore(config.AuthConfig{Enabled: true}, true)
	const (
		pushedActive  = "sk-agentcc-pushed-active-001"
		pushedRevoked = "sk-agentcc-pushed-revoked-002"
	)
	meta := map[string]string{"org_id": "org-1", "user_id": "01234567-89ab-4cde-8fab-0123456789ab"}
	ks.LoadFromHashes([]auth.SyncedKey{
		{ID: "key_active", KeyHash: auth.HashKey(pushedActive), Metadata: meta},
		{ID: "key_revoked", KeyHash: auth.HashKey(pushedRevoked), Metadata: meta},
	})
	ks.Revoke("key_revoked")

	handler := KeyAuth(ks, true, nil, testGatedRoots()...)(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusNoContent)
	}))

	t.Run("missing key gets 401", func(t *testing.T) {
		w := httptest.NewRecorder()
		handler.ServeHTTP(w, httptest.NewRequest(http.MethodGet, "/v1/models", nil))
		assertUnauthorizedKeyResponse(t, w)
	})

	t.Run("blank bearer gets 401", func(t *testing.T) {
		req := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
		req.Header.Set("Authorization", "Bearer    ")
		w := httptest.NewRecorder()
		handler.ServeHTTP(w, req)
		assertUnauthorizedKeyResponse(t, w)
	})

	t.Run("pushed active key passes before first list", func(t *testing.T) {
		req := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
		req.Header.Set("Authorization", "Bearer "+pushedActive)
		w := httptest.NewRecorder()
		handler.ServeHTTP(w, req)
		if w.Code != http.StatusNoContent {
			t.Fatalf("status = %d, want 204; body: %s", w.Code, w.Body.String())
		}
	})

	t.Run("pushed revoked key gets 401 before first list", func(t *testing.T) {
		req := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
		req.Header.Set("Authorization", "Bearer "+pushedRevoked)
		w := httptest.NewRecorder()
		handler.ServeHTTP(w, req)
		assertUnauthorizedKeyResponse(t, w)
	})
}

func TestKeyAuthAfterFirstSyncReturnsUnauthorizedOrPasses(t *testing.T) {
	const (
		validKey   = "sk-agentcc-synced-valid-001"
		unknownKey = "sk-agentcc-truly-unknown-999"
	)

	t.Run("non-empty first sync", func(t *testing.T) {
		ks := auth.NewKeyStore(config.AuthConfig{Enabled: true}, true)
		handler := KeyAuth(ks, true, nil, testGatedRoots()...)(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusNoContent)
		}))

		// Before first sync, the valid key is not loaded yet and gets 503.
		before := httptest.NewRecorder()
		reqBefore := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
		reqBefore.Header.Set("Authorization", "Bearer "+validKey)
		handler.ServeHTTP(before, reqBefore)
		assertGatewayStartingResponse(t, before, false)

		// Apply first key sync.
		ks.SyncFromHashes([]auth.SyncedKey{{
			ID:       "key_synced_1",
			KeyHash:  auth.HashKey(validKey),
			Metadata: map[string]string{"org_id": "org-1", "user_id": "01234567-89ab-4cde-8fab-0123456789ab"},
		}})

		// After sync, the valid key passes.
		okRec := httptest.NewRecorder()
		reqValid := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
		reqValid.Header.Set("Authorization", "Bearer "+validKey)
		handler.ServeHTTP(okRec, reqValid)
		if okRec.Code != http.StatusNoContent {
			t.Fatalf("synced valid key status = %d, want 204; body: %s", okRec.Code, okRec.Body.String())
		}

		// After sync, a truly unknown key gets 401 invalid_api_key.
		badRec := httptest.NewRecorder()
		reqUnknown := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
		reqUnknown.Header.Set("Authorization", "Bearer "+unknownKey)
		handler.ServeHTTP(badRec, reqUnknown)
		assertUnauthorizedKeyResponse(t, badRec)
	})

	t.Run("empty first sync", func(t *testing.T) {
		ks := auth.NewKeyStore(config.AuthConfig{Enabled: true}, true)
		handler := KeyAuth(ks, true, nil, testGatedRoots()...)(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusNoContent)
		}))

		ks.SyncFromHashes(nil)

		w := httptest.NewRecorder()
		req := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
		req.Header.Set("Authorization", "Bearer "+unknownKey)
		handler.ServeHTTP(w, req)
		assertUnauthorizedKeyResponse(t, w)
	})
}

func TestKeyAuthStandaloneReturnsUnauthorizedWithoutSync(t *testing.T) {
	ks := auth.NewKeyStore(config.AuthConfig{Enabled: true})
	handler := KeyAuth(ks, true, nil, testGatedRoots()...)(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusNoContent)
	}))

	req := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
	req.Header.Set("Authorization", "Bearer sk-agentcc-standalone-unknown")
	w := httptest.NewRecorder()
	handler.ServeHTTP(w, req)
	assertUnauthorizedKeyResponse(t, w)
}

func TestKeyAuthMigrationsPendingBeforeFirstSync(t *testing.T) {
	var mode atomic.Value
	mode.Store("migrations_pending")
	app := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch mode.Load() {
		case "migrations_pending":
			w.WriteHeader(http.StatusServiceUnavailable)
			fmt.Fprint(w, `{"status":false,"code":"migrations_pending"}`)
		default:
			w.WriteHeader(http.StatusServiceUnavailable)
			fmt.Fprint(w, `{"status":false,"result":"starting"}`)
		}
	}))
	defer app.Close()

	ks := auth.NewKeyStore(config.AuthConfig{Enabled: true}, true)
	handler := KeyAuth(ks, true, nil, testGatedRoots()...)(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusNoContent)
	}))

	call := func() *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
		req.Header.Set("Authorization", "Bearer sk-agentcc-check-001")
		w := httptest.NewRecorder()
		handler.ServeHTTP(w, req)
		return w
	}

	// Before any sync answer: 503 gateway_starting.
	assertGatewayStartingResponse(t, call(), false)

	// Control plane says migrations_pending (no key table exists yet): 401.
	_ = auth.SyncKeysFromControlPlane(context.Background(), app.URL, "", ks)
	assertUnauthorizedKeyResponse(t, call())

	// Next sync fails without migrations_pending: back to 503 gateway_starting.
	mode.Store("down")
	_ = auth.SyncKeysFromControlPlane(context.Background(), app.URL, "", ks)
	assertGatewayStartingResponse(t, call(), false)
}

func TestKeyAuthMCPSignInBeforeFirstSyncHandsOffJWT(t *testing.T) {
	const jwtBearer = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ1c2VyIn0.signature"
	ks := auth.NewKeyStore(config.AuthConfig{Enabled: true}, true)

	for _, path := range []string{"/mcp", "/mcp/v/one"} {
		t.Run(path, func(t *testing.T) {
			calls := 0
			h := KeyAuthScoped(ks, true, nil, KeyScopes{MCPRoot: "/mcp", MCPSignIn: true}, "/mcp")(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls++
				if _, ok := OrgAddressCheck(r.Context()); !ok {
					t.Error("MCP sign-in handoff missing OrgAddressCheck")
				}
				w.WriteHeader(http.StatusOK)
			}))
			req := httptest.NewRequest(http.MethodPost, path, nil)
			req.Header.Set("Authorization", "Bearer "+jwtBearer)
			w := httptest.NewRecorder()
			h.ServeHTTP(w, req)
			if calls != 1 || w.Code != http.StatusOK {
				t.Fatalf("path %s: calls=%d status=%d body=%s; want handoff to MCP sign-in, never 503 gateway_starting",
					path, calls, w.Code, w.Body.String())
			}
		})
	}

	t.Run("non-MCP path still gets 503", func(t *testing.T) {
		calls := 0
		h := KeyAuthScoped(ks, true, nil, KeyScopes{MCPRoot: "/mcp", MCPSignIn: true}, "/mcp")(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			calls++
			w.WriteHeader(http.StatusOK)
		}))
		req := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
		req.Header.Set("Authorization", "Bearer "+jwtBearer)
		w := httptest.NewRecorder()
		h.ServeHTTP(w, req)
		assertGatewayStartingResponse(t, w, false)
		if calls != 0 {
			t.Fatalf("non-MCP path reached handler %d times, want 0", calls)
		}
	})

	t.Run("MCP with sign-in off still gets 503", func(t *testing.T) {
		calls := 0
		h := KeyAuthScoped(ks, true, nil, KeyScopes{MCPRoot: "/mcp", MCPSignIn: false}, "/mcp")(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			calls++
			w.WriteHeader(http.StatusOK)
		}))
		req := httptest.NewRequest(http.MethodPost, "/mcp", nil)
		req.Header.Set("Authorization", "Bearer "+jwtBearer)
		w := httptest.NewRecorder()
		h.ServeHTTP(w, req)
		assertGatewayStartingResponse(t, w, false)
		if calls != 0 {
			t.Fatalf("MCP with sign-in off reached handler %d times, want 0", calls)
		}
	})
}

type startupLogCapture struct {
	mu      sync.Mutex
	records []slog.Record
}

func (c *startupLogCapture) Enabled(context.Context, slog.Level) bool { return true }
func (c *startupLogCapture) Handle(_ context.Context, r slog.Record) error {
	c.mu.Lock()
	c.records = append(c.records, r.Clone())
	c.mu.Unlock()
	return nil
}
func (c *startupLogCapture) WithAttrs([]slog.Attr) slog.Handler { return c }
func (c *startupLogCapture) WithGroup(string) slog.Handler      { return c }

func (c *startupLogCapture) warnMessages() []string {
	c.mu.Lock()
	defer c.mu.Unlock()
	var msgs []string
	for _, r := range c.records {
		if r.Level == slog.LevelWarn {
			msgs = append(msgs, r.Message)
		}
	}
	return msgs
}

func TestKeyAuthStartupWindowExpiry(t *testing.T) {
	const unknownKey = "sk-agentcc-window-check-001"
	now := time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)
	ks := auth.NewKeyStore(config.AuthConfig{Enabled: true}, true)
	ks.SetClock(func() time.Time { return now })

	capture := &startupLogCapture{}
	prev := slog.Default()
	slog.SetDefault(slog.New(capture))
	t.Cleanup(func() { slog.SetDefault(prev) })

	handler := KeyAuth(ks, true, nil, testGatedRoots()...)(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusNoContent)
	}))

	call := func() *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
		req.Header.Set("Authorization", "Bearer "+unknownKey)
		w := httptest.NewRecorder()
		handler.ServeHTTP(w, req)
		return w
	}

	t.Run("within window gets 503", func(t *testing.T) {
		assertGatewayStartingResponse(t, call(), false)
		now = now.Add(auth.StartupKeySyncWindow - time.Second)
		assertGatewayStartingResponse(t, call(), false)
		if warns := capture.warnMessages(); len(warns) != 0 {
			t.Fatalf("unexpected warnings within startup window: %v", warns)
		}
	})

	t.Run("at window boundary gets 401 and logs warning", func(t *testing.T) {
		now = now.Add(time.Second) // elapsed == StartupKeySyncWindow
		assertUnauthorizedKeyResponse(t, call())
		now = now.Add(time.Minute)
		assertUnauthorizedKeyResponse(t, call())

		warns := capture.warnMessages()
		if len(warns) != 1 || !strings.Contains(warns[0], "startup window expired") {
			t.Fatalf("warnings = %v, want single startup window expired warning", warns)
		}
		if strings.Contains(warns[0], unknownKey) {
			t.Fatalf("warning leaked raw key: %q", warns[0])
		}
	})
}

func TestKeyAuthConfigSeedsSyncWithoutConfigConflictsEndsStartupWait(t *testing.T) {
	const (
		seedKey    = "sk-agentcc-config-seed-001"
		validKey   = "sk-agentcc-synced-person-001"
		unknownKey = "sk-agentcc-unknown-after-sync-001"
	)
	ks := auth.NewKeyStore(config.AuthConfig{
		Enabled: true,
		Keys: []config.AuthKeyConfig{{
			Name:    "deployment-seed",
			Key:     seedKey,
			KeyType: "internal",
		}},
	}, true)

	handler := KeyAuth(ks, true, nil, testGatedRoots()...)(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusNoContent)
	}))

	call := func(key string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
		req.Header.Set("Authorization", "Bearer "+key)
		w := httptest.NewRecorder()
		handler.ServeHTTP(w, req)
		return w
	}

	t.Run("before sync", func(t *testing.T) {
		wSeed := call(seedKey)
		if wSeed.Code != http.StatusServiceUnavailable || !strings.Contains(wSeed.Body.String(), `"code":"key_list_not_loaded"`) {
			t.Fatalf("seed before sync = %d %s, want 503 key_list_not_loaded", wSeed.Code, wSeed.Body.String())
		}
		assertGatewayStartingResponse(t, call(unknownKey), false)
	})

	// Control plane returns a successful 733 sync answer without config_conflicts.
	app := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"status": true,
			"result": []map[string]any{{
				"id":       "key_person_1",
				"name":     "person",
				"key_hash": auth.HashKey(validKey),
				"metadata": map[string]string{
					"org_id":  "org-1",
					"user_id": "01234567-89ab-4cde-8fab-0123456789ab",
				},
			}},
			"snapshot": map[string]any{"complete": true, "issued_ever": 1},
		})
	}))
	defer app.Close()

	if err := auth.SyncKeysFromControlPlane(context.Background(), app.URL, "", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane: %v", err)
	}

	t.Run("after sync without config_conflicts", func(t *testing.T) {
		// Readiness is unchanged: seeds are still pending, so the list is not
		// counted as loaded yet.
		if ks.KeyListLoaded() {
			t.Fatal("KeyListLoaded() = true before config_conflicts was answered")
		}
		// Config seed stays pending until config_conflicts is answered.
		wSeed := call(seedKey)
		if wSeed.Code != http.StatusServiceUnavailable || !strings.Contains(wSeed.Body.String(), `"code":"key_list_not_loaded"`) {
			t.Fatalf("seed after sync without config_conflicts = %d %s, want 503 key_list_not_loaded", wSeed.Code, wSeed.Body.String())
		}
		// Synced valid key passes.
		if wValid := call(validKey); wValid.Code != http.StatusNoContent {
			t.Fatalf("synced valid key = %d %s, want 204", wValid.Code, wValid.Body.String())
		}
		// Unknown key gets 401 invalid_api_key, not 503 gateway_starting.
		assertUnauthorizedKeyResponse(t, call(unknownKey))
	})
}
