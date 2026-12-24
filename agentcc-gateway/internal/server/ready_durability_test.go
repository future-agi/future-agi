package server

import (
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"regexp"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Anyone can read /readyz. In every state it answers what it answers without
// the start-up probe of Redis: no eviction, memory or persistence setting. Nor
// does it show the text of an account pool error. The admin's /-/health has both.
func TestReadyz_ShowsNoSettingsAndNoErrorText(t *testing.T) {
	// The count covers the whole process, so it can come from another test.
	saturated := regexp.MustCompile(`"saturated_provider_entries":\d+,`)
	report := &redisstate.DurabilityReport{
		Status:                  redisstate.DurabilitySnapshotOnly,
		Reason:                  "rdb_only_without_aof",
		Stores:                  redisstate.DependentStores(false),
		MaxMemory:               402653184,
		MaxMemoryPolicy:         "noeviction",
		RDBLastBGSaveStatus:     "ok",
		RDBChangesSinceLastSave: 3,
		RDBLastSaveTime:         1700000000,
		ProbeSource:             "info+config",
	}
	for _, tc := range []struct {
		name  string
		setUp func(*Server)
		code  int
		body  string
	}{
		{"starting", func(s *Server) { s.ready.Store(false) }, 503, `{"status":"not_ready"}`},
		{"no account pool vault", func(s *Server) { s.accountPoolInitErr = errors.New("no vault") }, 503,
			`{"reason":"account_pool_vault_unavailable","status":"not_ready"}`},
		{"hosted, no dependencies", func(s *Server) { s.hosted = true }, 503, `{"status":"not_ready","reason":"hosted_dependencies"}`},
		{"nonce epoch", func(s *Server) { s.delegated = auth.NewEnvelopeVerifier(s.cfg.Admin.Token, time.Now()) }, 503,
			`{"status":"not_ready","reason":"delegated nonce epoch warming"}`},
		{"no key list", func(s *Server) { s.waitForKeyList = true }, 503, `{"status":"not_ready","reason":"waiting for the first key sync from the control plane"}`},
		{"no org configs", func(s *Server) {
			s.waitForKeyList = true
			s.keyStore.SyncFromHashes(nil)
			s.TenantStore = tenant.NewStore()
		}, 503, `{"reason":"waiting for the first org config load from the control plane","status":"not_ready"}`},
		{"ready", func(*Server) {}, 200, `{"admission_cap_ledger":"absent","status":"ready"}`},
		{"ready, Redis down", func(s *Server) {
			client, _, err := redisstate.NewResilientClient(redisstate.Config{Address: "127.0.0.1:1", Timeout: 100 * time.Millisecond})
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { client.Close() })
			s.redisClient = client
		}, 200, `{"admission_cap_ledger":"absent","redis":"degraded","status":"ready"}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv := budgetHoldServer(t)
			tc.setUp(srv)
			for _, r := range []*redisstate.DurabilityReport{nil, report} {
				srv.SetStateStoreDurability(r)
				w := holdServe(srv, http.MethodGet, "/readyz", "")
				if got := saturated.ReplaceAllString(strings.TrimSpace(w.Body.String()), ""); w.Code != tc.code || got != tc.body {
					t.Errorf("/readyz (Redis probed: %v) = %d %s, want %d %s", r != nil, w.Code, got, tc.code, tc.body)
				}
			}
		})
	}
}

func TestHealthShowsTheRedisSettingsToAnAdmin(t *testing.T) {
	srv := budgetHoldServer(t)
	health := func() map[string]any {
		t.Helper()
		w := holdServe(srv, http.MethodGet, "/-/health", budgetHoldAdminToken)
		var body map[string]any
		if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil || w.Code != http.StatusOK {
			t.Fatalf("/-/health = %d %s", w.Code, w.Body)
		}
		return body
	}
	if got, shown := health()["state_store"]; shown {
		t.Errorf("state_store = %v without a probe, want none", got)
	}
	srv.SetStateStoreDurability(&redisstate.DurabilityReport{Status: redisstate.DurabilitySnapshotOnly, MaxMemoryPolicy: "noeviction"})
	got, _ := health()["state_store"].(map[string]any)
	if got["status"] != "snapshot_only" || got["maxmemory_policy"] != "noeviction" {
		t.Errorf("state_store = %v, want the probe's report", got)
	}
	if w := holdServe(srv, http.MethodGet, "/-/health", ""); w.Code != http.StatusUnauthorized || strings.Contains(w.Body.String(), "noeviction") {
		t.Errorf("/-/health without the admin token = %d %s, want 401 and no settings", w.Code, w.Body)
	}
}

func TestHealthShowsTheAccountPoolErrorToAnAdmin(t *testing.T) {
	srv := budgetHoldServer(t)
	if w := holdServe(srv, http.MethodGet, "/-/health", budgetHoldAdminToken); strings.Contains(w.Body.String(), "account_pool_error") {
		t.Errorf("/-/health = %s without an error, want no account_pool_error", w.Body)
	}
	srv.accountPoolInitErr = errors.New("no vault")
	w := holdServe(srv, http.MethodGet, "/-/health", budgetHoldAdminToken)
	var body map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil || w.Code != http.StatusOK || body["account_pool_error"] != "no vault" {
		t.Errorf("/-/health = %d %s, want the error's text", w.Code, w.Body)
	}
	if w := holdServe(srv, http.MethodGet, "/-/health", ""); w.Code != http.StatusUnauthorized || strings.Contains(w.Body.String(), "no vault") {
		t.Errorf("/-/health without the admin token = %d %s, want 401 and no error text", w.Code, w.Body)
	}
}

// The release note and the README name the port: with a listener of its own for
// the admin endpoints, /-/health stays on the serving port.
func TestHealthAnswersOnTheServingPort(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.Admin.Token = budgetHoldAdminToken
	cfg.Admin.ListenAddr = "127.0.0.1:0"
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), auth.NewKeyStore(cfg.Auth), nil, nil, nil, testModelDBPtr(), nil, nil)
	for name, tc := range map[string]struct {
		handler http.Handler
		code    int
	}{
		"serving port": {srv.httpServer.Handler, http.StatusOK},
		"admin port":   {srv.AdminHandler(), http.StatusNotFound},
	} {
		w, r := httptest.NewRecorder(), httptest.NewRequest(http.MethodGet, "/-/health", nil)
		r.Header.Set("Authorization", "Bearer "+budgetHoldAdminToken)
		tc.handler.ServeHTTP(w, r)
		if w.Code != tc.code {
			t.Errorf("/-/health on the %s = %d, want %d", name, w.Code, tc.code)
		}
	}
}
