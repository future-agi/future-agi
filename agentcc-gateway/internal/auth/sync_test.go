package auth

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// A restarted gateway pointed at the control plane gets every active key back
// under the ID Django stores it by, next to its config.yaml keys.
func TestSyncKeysFromControlPlane_RestoresKeysAfterRestart(t *testing.T) {
	var gotAuth string
	controlPlane := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/agentcc/api-keys/bulk/" {
			http.NotFound(w, r)
			return
		}
		gotAuth = r.Header.Get("Authorization")
		json.NewEncoder(w).Encode(map[string]any{
			"status": true,
			"result": []map[string]any{
				{"id": "key_2", "name": "ui-key", "key_hash": HashKey("sk-agentcc-ui-key"), "key_prefix": "sk-agentcc-u...",
					"metadata": map[string]string{"org_id": "org-1"}},
				{"id": "key_5c0ffee", "name": "newer", "key_hash": HashKey("sk-agentcc-newer")},
			},
		})
	}))
	defer controlPlane.Close()

	// Fresh process: only the env-seeded internal key, which takes cfg_1.
	ks := NewKeyStore(authCfg(config.AuthKeyConfig{Name: "internal-backend", Key: "sk-agentcc-internal", KeyType: "internal"}))

	if err := SyncKeysFromControlPlane(context.Background(), controlPlane.URL, "shared-admin-token", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane: %v", err)
	}

	if gotAuth != "Bearer shared-admin-token" {
		t.Errorf("Authorization = %q, want the control-plane token", gotAuth)
	}
	if k := ks.Authenticate("sk-agentcc-ui-key"); k == nil || k.ID != "key_2" || k.Metadata["org_id"] != "org-1" {
		t.Fatalf("UI key after restart = %+v, want key_2 for org-1", k)
	}
	if k := ks.Authenticate("sk-agentcc-newer"); k == nil || k.ID != "key_5c0ffee" {
		t.Fatalf("second key after restart = %+v", k)
	}
	if k := ks.Authenticate("sk-agentcc-internal"); k == nil || k.ID != "cfg_1" {
		t.Fatalf("internal key after sync = %+v, want untouched cfg_1", k)
	}
}

// A pulled key goes through the checks a pushed one does: one without an ID, a
// hex SHA-256 key_hash or a readable expires_at is left out, and the rest of
// the set still loads. A field the gateway does not know is ignored, so a newer
// control plane cannot empty an older gateway's store.
func TestSyncKeysFromControlPlane_LeavesOutMalformedKeys(t *testing.T) {
	for name, malformed := range map[string]map[string]any{
		"missing id":     {"name": "no-id", "key_hash": HashKey("sk-agentcc-no-id")},
		"raw key":        {"id": "key_raw", "key_hash": "sk-agentcc-not-a-hash"},
		"bad expires_at": {"id": "key_expiry", "key_hash": HashKey("sk-agentcc-expiry"), "expires_at": "next week"},
	} {
		t.Run(name, func(t *testing.T) {
			controlPlane := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				json.NewEncoder(w).Encode(map[string]any{
					"status": true,
					"result": []map[string]any{
						{"id": "key_ok", "key_hash": HashKey("sk-agentcc-ok"), "added_later": "x"},
						malformed,
					},
				})
			}))
			defer controlPlane.Close()
			ks := NewKeyStore(authCfg())

			if err := SyncKeysFromControlPlane(context.Background(), controlPlane.URL, "", ks); err != nil {
				t.Fatalf("SyncKeysFromControlPlane: %v", err)
			}

			if k := ks.Authenticate("sk-agentcc-ok"); k == nil || k.ID != "key_ok" {
				t.Fatalf("well-formed key = %+v, want key_ok loaded", k)
			}
			if n := ks.Count(); n != 1 {
				t.Errorf("Count() = %d, want only the well-formed key", n)
			}
		})
	}
}

func TestSyncKeysFromControlPlane_AuthoritativeEmptyClearsSyncedPreservesConfig(t *testing.T) {
	ks := NewKeyStore(authCfg(config.AuthKeyConfig{Name: "config-key", Key: "sk-agentcc-config", KeyType: "internal"}))
	ks.SyncFromHashes([]SyncedKey{
		{ID: "key_synced", Name: "synced", KeyHash: HashKey("sk-agentcc-synced")},
	})
	if ks.Authenticate("sk-agentcc-synced") == nil {
		t.Fatal("precondition: synced key should authenticate")
	}

	controlPlane := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		json.NewEncoder(w).Encode(map[string]any{
			"status": true,
			"result": []map[string]any{},
		})
	}))
	defer controlPlane.Close()

	if err := SyncKeysFromControlPlane(context.Background(), controlPlane.URL, "", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane(authoritative empty): %v", err)
	}
	if ks.Authenticate("sk-agentcc-synced") != nil {
		t.Fatal("revoked synced key must be cleared by an authoritative empty snapshot")
	}
	if k := ks.Authenticate("sk-agentcc-config"); k == nil || k.ID != "cfg_1" {
		t.Fatalf("config key = %+v, want cfg_1 preserved", k)
	}
}

func TestSyncKeysFromControlPlane_AllRejectedAndMissingResultPreserveLastGood(t *testing.T) {
	cases := []struct {
		name string
		body map[string]any
	}{
		{
			name: "all rejected by contract validation",
			body: map[string]any{
				"status": true,
				"result": []map[string]any{
					{"name": "missing-id", "key_hash": HashKey("sk-agentcc-bad1")},
					{"id": "key_bad_hash", "key_hash": "not-a-sha256"},
				},
			},
		},
		{
			name: "missing result field",
			body: map[string]any{
				"status": true,
			},
		},
		{
			name: "null result field",
			body: map[string]any{
				"status": true,
				"result": nil,
			},
		},
		{
			name: "status false",
			body: map[string]any{
				"status": false,
				"result": []map[string]any{},
			},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			ks := NewKeyStore(authCfg(config.AuthKeyConfig{Name: "config-key", Key: "sk-agentcc-config", KeyType: "internal"}))
			ks.SyncFromHashes([]SyncedKey{
				{ID: "key_good", Name: "good", KeyHash: HashKey("sk-agentcc-good")},
			})

			controlPlane := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				json.NewEncoder(w).Encode(tc.body)
			}))
			defer controlPlane.Close()

			if err := SyncKeysFromControlPlane(context.Background(), controlPlane.URL, "", ks); err == nil {
				t.Fatalf("SyncKeysFromControlPlane(%s) = nil, want error", tc.name)
			}
			if k := ks.Authenticate("sk-agentcc-good"); k == nil || k.ID != "key_good" {
				t.Fatalf("last-good synced key = %+v, want key_good preserved", k)
			}
			if k := ks.Authenticate("sk-agentcc-config"); k == nil || k.ID != "cfg_1" {
				t.Fatalf("config key = %+v, want cfg_1 preserved", k)
			}
		})
	}
}

func TestSyncKeysFromControlPlane_FailedFetchPreservesLastGood(t *testing.T) {
	ks := NewKeyStore(authCfg(config.AuthKeyConfig{Name: "config-key", Key: "sk-agentcc-config", KeyType: "internal"}))
	ks.SyncFromHashes([]SyncedKey{
		{ID: "key_good", Name: "good", KeyHash: HashKey("sk-agentcc-good")},
	})

	controlPlane := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Error(w, "upstream unavailable", http.StatusServiceUnavailable)
	}))
	defer controlPlane.Close()

	if err := SyncKeysFromControlPlane(context.Background(), controlPlane.URL, "", ks); err == nil {
		t.Fatal("SyncKeysFromControlPlane(503) = nil, want error")
	}
	if ks.Authenticate("sk-agentcc-good") == nil {
		t.Fatal("last-good synced key must remain after failed fetch")
	}
	if ks.Authenticate("sk-agentcc-config") == nil {
		t.Fatal("config key must remain after failed fetch")
	}
}

func TestSyncKeysFromControlPlane_StaleSnapshotDoesNotReactivateRevokedKey(t *testing.T) {
	ks := NewKeyStore(authCfg(config.AuthKeyConfig{Name: "config-key", Key: "sk-agentcc-config", KeyType: "internal"}))
	ks.SyncFromHashes([]SyncedKey{
		{ID: "key_victim", Name: "victim", KeyHash: HashKey("sk-agentcc-victim")},
		{ID: "key_keep", Name: "keep", KeyHash: HashKey("sk-agentcc-keep")},
	})

	// Simulate a revocation arriving while the control-plane full pull is in flight.
	controlPlane := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ks.Revoke("key_victim")
		json.NewEncoder(w).Encode(map[string]any{
			"status": true,
			"result": []map[string]any{
				{"id": "key_victim", "name": "victim", "key_hash": HashKey("sk-agentcc-victim")},
				{"id": "key_keep", "name": "keep", "key_hash": HashKey("sk-agentcc-keep")},
			},
		})
	}))
	defer controlPlane.Close()

	if err := SyncKeysFromControlPlane(context.Background(), controlPlane.URL, "", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane(stale snapshot): %v", err)
	}
	if ks.Authenticate("sk-agentcc-victim") != nil {
		t.Fatal("stale full-sync snapshot must not reactivate a key revoked while the pull was in flight")
	}
	if k := ks.Authenticate("sk-agentcc-keep"); k == nil || k.ID != "key_keep" {
		t.Fatalf("unrevoked key = %+v, want key_keep active", k)
	}
	if k := ks.Authenticate("sk-agentcc-config"); k == nil || k.ID != "cfg_1" {
		t.Fatalf("config key = %+v, want cfg_1 preserved", k)
	}
}
