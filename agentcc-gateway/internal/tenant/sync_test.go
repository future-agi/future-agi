package tenant

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
)

func TestSyncFromControlPlane_Success(t *testing.T) {
	// Mock Django bulk endpoint.
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/agentcc/org-configs/bulk/" {
			t.Errorf("unexpected path: %s", r.URL.Path)
		}
		if r.Header.Get("Authorization") != "Bearer test-token" {
			t.Errorf("unexpected auth: %s", r.Header.Get("Authorization"))
		}

		resp := map[string]interface{}{
			"status": true,
			"result": map[string]interface{}{
				"org-1": map[string]interface{}{
					"providers": map[string]interface{}{
						"openai": map[string]interface{}{
							"api_key": "sk-org1",
							"enabled": true,
						},
					},
				},
				"org-2": map[string]interface{}{
					"routing": map[string]interface{}{
						"strategy":      "least_latency",
						"default_model": "gpt-4o",
					},
				},
			},
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(resp)
	}))
	defer ts.Close()

	store := NewStore()
	err := SyncFromControlPlane(context.Background(), ts.URL, "test-token", store)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	if store.Count() != 2 {
		t.Fatalf("expected 2 orgs, got %d", store.Count())
	}

	cfg1 := store.Get("org-1")
	if cfg1 == nil {
		t.Fatal("org-1 config not found")
	}
	if cfg1.Providers == nil || cfg1.Providers["openai"] == nil {
		t.Fatal("org-1 should have openai provider")
	}
	if cfg1.Providers["openai"].APIKey != "sk-org1" {
		t.Errorf("org-1 openai key = %q, want sk-org1", cfg1.Providers["openai"].APIKey)
	}

	cfg2 := store.Get("org-2")
	if cfg2 == nil {
		t.Fatal("org-2 config not found")
	}
	if cfg2.Routing == nil {
		t.Fatal("org-2 should have routing config")
	}
	if cfg2.Routing.Strategy != "least_latency" {
		t.Errorf("org-2 strategy = %q, want least_latency", cfg2.Routing.Strategy)
	}
}

func TestSyncFromControlPlane_EmptyURL(t *testing.T) {
	store := NewStore()
	err := SyncFromControlPlane(context.Background(), "", "token", store)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if store.Count() != 0 {
		t.Errorf("expected empty store, got %d", store.Count())
	}
}

func TestSyncFromControlPlane_ServerDown(t *testing.T) {
	store := NewStore()
	// Use a URL that will fail to connect.
	err := SyncFromControlPlane(context.Background(), "http://127.0.0.1:1", "token", store)
	if err == nil || !strings.Contains(err.Error(), "control plane unreachable") {
		t.Fatalf("expected control plane unreachable error, got: %v", err)
	}
	if store.Count() != 0 {
		t.Errorf("expected empty store, got %d", store.Count())
	}
}

func TestSyncFromControlPlane_Non200(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusInternalServerError)
		w.Write([]byte(`{"error":"server error"}`))
	}))
	defer ts.Close()

	store := NewStore()
	err := SyncFromControlPlane(context.Background(), ts.URL, "token", store)
	if err == nil || !strings.Contains(err.Error(), "control plane returned status 500") {
		t.Fatalf("expected non-200 error, got: %v", err)
	}
	if store.Count() != 0 {
		t.Errorf("expected empty store, got %d", store.Count())
	}
}

func TestSyncFromControlPlane_StatusFalse(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		json.NewEncoder(w).Encode(map[string]interface{}{
			"status": false,
			"result": nil,
		})
	}))
	defer ts.Close()

	store := NewStore()
	err := SyncFromControlPlane(context.Background(), ts.URL, "token", store)
	if err == nil || !strings.Contains(err.Error(), "status=false") {
		t.Fatalf("expected status=false error, got: %v", err)
	}
	if store.Count() != 0 {
		t.Errorf("expected empty store, got %d", store.Count())
	}
}

func TestSyncFromControlPlane_UnbuiltOrgKeepsSettingsWithoutProviders(t *testing.T) {
	// org-1 is named as unbuilt: the control plane could not build its config,
	// so the gateway keeps its other settings but not its providers, whose
	// keys may since have been deleted or rotated. org-3 is absent from both
	// result and unbuilt_org_ids, so it was removed and must be dropped.
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		json.NewEncoder(w).Encode(map[string]interface{}{
			"status": true,
			"result": map[string]interface{}{
				"org-2": map[string]interface{}{
					"routing": map[string]interface{}{"strategy": "least_latency"},
				},
			},
			"unbuilt_org_ids": []string{"org-1", "org-new"},
		})
	}))
	defer ts.Close()

	store := NewStore()
	old := &OrgConfig{
		Providers: map[string]*ProviderConfig{
			"openai": {APIKey: "synthetic-old-org-key", Enabled: true, Models: []string{"gpt-4o"}},
		},
		Routing: &RoutingConfig{Strategy: "round_robin"},
	}
	store.Set("org-1", old)
	store.Set("org-3", &OrgConfig{Routing: &RoutingConfig{Strategy: "round_robin"}})

	if err := SyncFromControlPlane(context.Background(), ts.URL, "token", store); err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	cfg1 := store.Get("org-1")
	if cfg1 == nil || cfg1.Routing == nil || cfg1.Routing.Strategy != "round_robin" {
		t.Fatalf("org-1 should keep its other settings, got %+v", cfg1)
	}
	if len(cfg1.Providers) != 0 || len(cfg1.ProviderSecrets()) != 0 || store.GetProviderConfig("org-1", "openai") != nil {
		t.Fatalf("org-1 kept the providers of its last config: %+v", cfg1.Providers)
	}
	if !cfg1.Unbuilt() {
		t.Error("org-1 should be marked as unbuilt")
	}
	if old.Unbuilt() || old.Providers["openai"] == nil || old.Providers["openai"].APIKey != "synthetic-old-org-key" {
		t.Error("the replaced entry was modified, though a request may still be reading it")
	}
	if cfg2 := store.Get("org-2"); cfg2 == nil || cfg2.Unbuilt() {
		t.Errorf("org-2 should be loaded as it was sent, got %+v", cfg2)
	}
	if store.Get("org-3") != nil {
		t.Error("org-3 is absent from the response and should be removed")
	}
	if store.Get("org-new") != nil {
		t.Error("an unbuilt org with no stored config should not get an entry")
	}
	if store.Count() != 2 {
		t.Errorf("expected 2 orgs, got %d", store.Count())
	}
}

func TestSyncFromControlPlane_DropsOmittedOrgWithoutUnbuiltList(t *testing.T) {
	// A control plane that predates unbuilt_org_ids omits the field: an org
	// absent from result is treated as removed, as before.
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		json.NewEncoder(w).Encode(map[string]interface{}{
			"status": true,
			"result": map[string]interface{}{"org-2": map[string]interface{}{}},
		})
	}))
	defer ts.Close()

	store := NewStore()
	store.Set("org-1", &OrgConfig{})

	if err := SyncFromControlPlane(context.Background(), ts.URL, "token", store); err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if store.Get("org-1") != nil {
		t.Error("org-1 is absent from the response and should be removed")
	}
	if store.Get("org-2") == nil {
		t.Error("org-2 should be loaded")
	}
}

func TestSyncFromControlPlane_UnbuiltOrgChangesOnceAndRecovers(t *testing.T) {
	// Dropping the providers is a change, so downstream caches built with the
	// old keys are evicted. A repeated unbuilt sync changes nothing more, and
	// the first config that could be built replaces the unbuilt entry.
	var built atomic.Bool
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		resp := map[string]interface{}{
			"status":          true,
			"result":          map[string]interface{}{},
			"unbuilt_org_ids": []string{"org-1"},
		}
		if built.Load() {
			resp = map[string]interface{}{
				"status": true,
				"result": map[string]interface{}{
					"org-1": map[string]interface{}{
						"providers": map[string]interface{}{
							"openai": map[string]interface{}{"api_key": "synthetic-new-org-key", "enabled": true},
						},
					},
				},
				"unbuilt_org_ids": []string{},
			}
		}
		json.NewEncoder(w).Encode(resp)
	}))
	defer ts.Close()

	store := NewStore()
	store.Set("org-1", &OrgConfig{Providers: map[string]*ProviderConfig{
		"openai": {APIKey: "synthetic-old-org-key", Enabled: true},
	}})
	changed := map[string]int{}
	store.SetOnChange(func(orgID string) { changed[orgID]++ })
	runSync := func() {
		t.Helper()
		if err := SyncFromControlPlane(context.Background(), ts.URL, "token", store); err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
	}

	runSync()
	if changed["org-1"] != 1 {
		t.Fatalf("dropping the providers fired onChange %d times, want 1", changed["org-1"])
	}
	runSync()
	if changed["org-1"] != 1 {
		t.Fatalf("a repeated unbuilt sync fired onChange again (%d times)", changed["org-1"])
	}
	if cfg := store.Get("org-1"); !cfg.Unbuilt() || len(cfg.Providers) != 0 {
		t.Fatalf("org-1 should stay unbuilt without providers, got %+v", cfg)
	}

	built.Store(true)
	runSync()
	if changed["org-1"] != 2 {
		t.Fatalf("the built config fired onChange %d times in all, want 2", changed["org-1"])
	}
	cfg := store.Get("org-1")
	if cfg == nil || cfg.Unbuilt() || cfg.Providers["openai"] == nil || cfg.Providers["openai"].APIKey != "synthetic-new-org-key" {
		t.Fatalf("the built config should replace the unbuilt entry, got %+v", cfg)
	}
}

func TestMergeBulkUnbuiltOrgs(t *testing.T) {
	all := map[string]struct{}{"org": {}}

	t.Run("org without providers is marked without a change", func(t *testing.T) {
		s := NewStore()
		s.Set("org", &OrgConfig{Routing: &RoutingConfig{Strategy: "round_robin"}})
		fired := 0
		s.SetOnChange(func(string) { fired++ })

		s.mergeBulk(nil, all, []string{"org"})
		if cfg := s.Get("org"); !cfg.Unbuilt() || cfg.Routing == nil {
			t.Fatalf("org should be kept, marked as unbuilt, got %+v", cfg)
		}
		if fired != 0 {
			t.Fatalf("content did not change but onChange fired %d times", fired)
		}

		// The same content, now built, clears the mark.
		s.MergeBulk(map[string]*OrgConfig{"org": {Routing: &RoutingConfig{Strategy: "round_robin"}}}, all)
		if cfg := s.Get("org"); cfg == nil || cfg.Unbuilt() {
			t.Fatalf("a built config should clear the mark, got %+v", cfg)
		}
	})

	t.Run("a parsed config wins over the unbuilt list", func(t *testing.T) {
		s := NewStore()
		s.Set("org", &OrgConfig{})
		parsed := &OrgConfig{Providers: map[string]*ProviderConfig{"openai": {APIKey: "synthetic-key", Enabled: true}}}

		s.mergeBulk(map[string]*OrgConfig{"org": parsed}, all, []string{"org"})
		if cfg := s.Get("org"); cfg != parsed {
			t.Fatalf("store holds %+v, want the parsed config", cfg)
		}
	})

	t.Run("an admin write clears the mark", func(t *testing.T) {
		s := NewStore()
		s.Set("org", &OrgConfig{Providers: map[string]*ProviderConfig{"openai": {APIKey: "synthetic-key", Enabled: true}}})
		s.mergeBulk(nil, all, []string{"org"})
		if !s.Get("org").Unbuilt() {
			t.Fatal("org should be marked as unbuilt")
		}
		s.Set("org", &OrgConfig{Providers: map[string]*ProviderConfig{"openai": {APIKey: "synthetic-key-2", Enabled: true}}})
		if cfg := s.Get("org"); cfg == nil || cfg.Unbuilt() || cfg.Providers["openai"] == nil {
			t.Fatalf("an admin write should replace the unbuilt entry, got %+v", cfg)
		}
	})
}
