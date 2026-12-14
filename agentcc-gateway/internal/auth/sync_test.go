package auth

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	gatewayadmin "github.com/futureagi/agentcc-gateway/internal/contracts/generated"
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

// seededKeyStore holds one config.yaml key and two keys an earlier sync loaded
// (key_a, key_b).
func seededKeyStore(t *testing.T) *KeyStore {
	t.Helper()
	ks := NewKeyStore(authCfg(config.AuthKeyConfig{Name: "config-key", Key: "sk-agentcc-config"}))
	if n := ks.SyncFromHashes([]SyncedKey{
		{ID: "key_a", Name: "synced-a", KeyHash: HashKey("sk-agentcc-synced-a")},
		{ID: "key_b", Name: "synced-b", KeyHash: HashKey("sk-agentcc-synced-b")},
	}); n != 2 {
		t.Fatalf("seed: loaded %d synced keys, want 2", n)
	}
	return ks
}

// assertConfigKeyKept checks the seeded config.yaml key is in both indexes.
// It is found by hash, not by an assumed ID.
func assertConfigKeyKept(t *testing.T, ks *KeyStore) {
	t.Helper()
	k := ks.Authenticate("sk-agentcc-config")
	if k == nil || k.Source != "config" || k.Name != "config-key" {
		t.Fatalf("config key = %+v, want it untouched", k)
	}
	if got := ks.Get(k.ID); got != k {
		t.Errorf("Get(%q) = %+v, want the config key", k.ID, got)
	}
}

// assertSeededKeysKept checks both indexes still hold every seeded key.
func assertSeededKeysKept(t *testing.T, ks *KeyStore) {
	t.Helper()
	assertConfigKeyKept(t, ks)
	for raw, id := range map[string]string{
		"sk-agentcc-synced-a": "key_a",
		"sk-agentcc-synced-b": "key_b",
	} {
		if k := ks.Authenticate(raw); k == nil || k.ID != id {
			t.Errorf("Authenticate for %s = %+v, want the key kept", id, k)
		}
		if k := ks.Get(id); k == nil {
			t.Errorf("Get(%q) = nil, want the key kept", id)
		}
	}
	if n := ks.Count(); n != 3 {
		t.Errorf("Count() = %d, want 3", n)
	}
}

// keySyncServer answers the bulk key endpoint with a fixed status and body.
func keySyncServer(t *testing.T, code int, body string) *httptest.Server {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/agentcc/api-keys/bulk/" {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(code)
		io.WriteString(w, body)
	}))
	t.Cleanup(srv.Close)
	return srv
}

// A complete, empty key set means the control plane holds no keys: every
// synced key goes from both indexes and the config.yaml key stays.
func TestSyncKeysFromControlPlane_CompleteEmptySetRemovesSyncedKeys(t *testing.T) {
	ks := seededKeyStore(t)
	srv := keySyncServer(t, http.StatusOK, `{"status":true,"result":[],"complete":true}`)

	if err := SyncKeysFromControlPlane(context.Background(), srv.URL, "", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane: %v", err)
	}

	for raw, id := range map[string]string{"sk-agentcc-synced-a": "key_a", "sk-agentcc-synced-b": "key_b"} {
		if k := ks.Authenticate(raw); k != nil {
			t.Errorf("synced key %s still authenticates after a complete empty set", id)
		}
		if k := ks.Lookup(raw); k != nil {
			t.Errorf("synced key %s still in the hash index", id)
		}
		if k := ks.Get(id); k != nil {
			t.Errorf("synced key %s still in the ID index", id)
		}
	}
	assertConfigKeyKept(t, ks)
	if n := ks.Count(); n != 1 {
		t.Errorf("Count() = %d, want only the config key", n)
	}
}

// Anything that is not a complete key set leaves every key in place: no
// response, an error status, a body that does not decode, status false, a null
// or missing result, or a result whose every key is malformed.
func TestSyncKeysFromControlPlane_KeepsKeysWhenResponseIsNotAKeySet(t *testing.T) {
	malformedOnly := `[null,{"id":"key_raw","key_hash":"sk-agentcc-not-a-hash"},{"name":"no-id","key_hash":"` +
		HashKey("sk-agentcc-no-id") + `"}]`
	for name, tc := range map[string]struct {
		code    int
		body    string
		wantErr bool
	}{
		"server error":         {http.StatusInternalServerError, `{"status":false}`, true},
		"unavailable":          {http.StatusServiceUnavailable, ``, true},
		"ok with empty body":   {http.StatusOK, ``, true},
		"truncated body":       {http.StatusOK, `{"status":true,"result":[],"complete":tr`, true},
		"result not a list":    {http.StatusOK, `{"status":true,"result":{},"complete":true}`, true},
		"complete not a bool":  {http.StatusOK, `{"status":true,"result":[],"complete":"true"}`, true},
		"status false":         {http.StatusOK, `{"status":false,"result":[],"complete":true}`, true},
		"status missing":       {http.StatusOK, `{"result":[],"complete":true}`, true},
		"result null":          {http.StatusOK, `{"status":true,"result":null,"complete":true}`, false},
		"result missing":       {http.StatusOK, `{"status":true,"complete":true}`, false},
		"every key malformed":  {http.StatusOK, `{"status":true,"result":` + malformedOnly + `,"complete":true}`, false},
		"malformed, no marker": {http.StatusOK, `{"status":true,"result":` + malformedOnly + `}`, false},
	} {
		t.Run(name, func(t *testing.T) {
			ks := seededKeyStore(t)
			srv := keySyncServer(t, tc.code, tc.body)

			err := SyncKeysFromControlPlane(context.Background(), srv.URL, "", ks)
			if (err != nil) != tc.wantErr {
				t.Fatalf("SyncKeysFromControlPlane error = %v, want error: %v", err, tc.wantErr)
			}
			assertSeededKeysKept(t, ks)
		})
	}

	t.Run("unreachable", func(t *testing.T) {
		ks := seededKeyStore(t)
		srv := keySyncServer(t, http.StatusOK, `{"status":true,"result":[],"complete":true}`)
		url := srv.URL
		srv.Close()

		if err := SyncKeysFromControlPlane(context.Background(), url, "", ks); err == nil {
			t.Fatal("SyncKeysFromControlPlane: want an error for an unreachable control plane")
		}
		assertSeededKeysKept(t, ks)
	})
}

// A control plane that predates the complete marker, or one that does not set
// it to true, gets today's behaviour: an empty set keeps keys synced earlier.
func TestSyncKeysFromControlPlane_EmptySetWithoutCompleteKeepsSyncedKeys(t *testing.T) {
	for name, body := range map[string]string{
		"marker missing": `{"status":true,"result":[]}`,
		"marker false":   `{"status":true,"result":[],"complete":false}`,
		"marker null":    `{"status":true,"result":[],"complete":null}`,
	} {
		t.Run(name, func(t *testing.T) {
			ks := seededKeyStore(t)
			srv := keySyncServer(t, http.StatusOK, body)

			if err := SyncKeysFromControlPlane(context.Background(), srv.URL, "", ks); err != nil {
				t.Fatalf("SyncKeysFromControlPlane: %v", err)
			}
			assertSeededKeysKept(t, ks)
		})
	}
}

// A complete, non-empty key set replaces the synced keys as before: listed keys
// load, a synced key the set no longer lists goes, and the config key stays.
func TestSyncKeysFromControlPlane_CompleteNonEmptySetReplacesSyncedKeys(t *testing.T) {
	ks := seededKeyStore(t)
	body, err := json.Marshal(map[string]any{
		"status":   true,
		"complete": true,
		"result": []map[string]any{
			{"id": "key_a", "name": "synced-a", "key_hash": HashKey("sk-agentcc-synced-a")},
			{"id": "key_c", "name": "synced-c", "key_hash": HashKey("sk-agentcc-synced-c")},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	srv := keySyncServer(t, http.StatusOK, string(body))

	if err := SyncKeysFromControlPlane(context.Background(), srv.URL, "", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane: %v", err)
	}

	if k := ks.Authenticate("sk-agentcc-synced-a"); k == nil || k.ID != "key_a" {
		t.Errorf("key_a = %+v, want it kept", k)
	}
	if k := ks.Authenticate("sk-agentcc-synced-c"); k == nil || k.ID != "key_c" {
		t.Errorf("key_c = %+v, want it loaded", k)
	}
	if ks.Authenticate("sk-agentcc-synced-b") != nil || ks.Get("key_b") != nil {
		t.Error("key_b is no longer listed but is still in the store")
	}
	assertConfigKeyKept(t, ks)
	if n := ks.Count(); n != 3 {
		t.Errorf("Count() = %d, want 3", n)
	}
}

// A gateway that predates the complete marker reads the bulk response with an
// envelope of status and result only. Its decoder ignores unknown fields, so
// the marker leaves what it loads unchanged.
func TestKeySyncResponse_OlderGatewayEnvelopeIgnoresComplete(t *testing.T) {
	body := `{"status":true,"result":[{"id":"key_a","key_hash":"` + HashKey("sk-agentcc-synced-a") +
		`"}],"complete":true}`

	var older struct {
		Status bool                      `json:"status"`
		Result []*gatewayadmin.SyncedKey `json:"result"`
	}
	if err := json.NewDecoder(strings.NewReader(body)).Decode(&older); err != nil {
		t.Fatalf("older envelope failed to decode a response with complete: %v", err)
	}
	if !older.Status || len(older.Result) != 1 || older.Result[0].ID != "key_a" {
		t.Fatalf("older envelope = %+v, want status true and key_a", older)
	}
}

func TestSyncKeysFromControlPlane_KeysetPagination(t *testing.T) {
	hash1 := HashKey("sk-agentcc-page-one-key")
	hash2 := HashKey("sk-agentcc-page-two-key")
	cursor1 := "00000000-0000-0000-0000-000000000001"
	var seenQueries []string

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seenQueries = append(seenQueries, r.URL.RawQuery)
		w.Header().Set("Content-Type", "application/json")
		afterID := r.URL.Query().Get("after_id")
		if afterID == "" {
			_ = json.NewEncoder(w).Encode(map[string]any{
				"status":        true,
				"complete":      true,
				"next_after_id": cursor1,
				"result": []map[string]any{
					{"id": "k1", "name": "k1", "key_hash": hash1, "key_prefix": "sk-1"},
				},
			})
			return
		}
		if afterID == cursor1 {
			_ = json.NewEncoder(w).Encode(map[string]any{
				"status":   true,
				"complete": true,
				"result": []map[string]any{
					{"id": "k2", "name": "k2", "key_hash": hash2, "key_prefix": "sk-2"},
				},
			})
			return
		}
		http.Error(w, "unexpected cursor", http.StatusBadRequest)
	}))
	defer srv.Close()

	ks := NewKeyStore(authCfg())
	if err := SyncKeysFromControlPlane(context.Background(), srv.URL, "adm", ks); err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(seenQueries) != 2 {
		t.Fatalf("expected 2 paginated requests, got %d (%v)", len(seenQueries), seenQueries)
	}
	if k := ks.Authenticate("sk-agentcc-page-one-key"); k == nil || k.ID != "k1" {
		t.Fatal("expected key from page 1 in KeyStore")
	}
	if k := ks.Authenticate("sk-agentcc-page-two-key"); k == nil || k.ID != "k2" {
		t.Fatal("expected key from page 2 in KeyStore")
	}
}

func TestSyncKeysFromControlPlane_NonAdvancingCursorFailsWithoutMutatingStore(t *testing.T) {
	existingHash := HashKey("sk-agentcc-existing-key")
	ks := NewKeyStore(authCfg())
	ks.LoadFromHashes([]SyncedKey{{ID: "existing", KeyHash: existingHash}})

	cursor := "00000000-0000-0000-0000-000000000001"
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"status":        true,
			"complete":      true,
			"next_after_id": cursor,
			"result":        []map[string]any{},
		})
	}))
	defer srv.Close()

	err := SyncKeysFromControlPlane(context.Background(), srv.URL, "adm", ks)
	if err == nil {
		t.Fatal("expected error for non-advancing cursor")
	}
	if k := ks.Authenticate("sk-agentcc-existing-key"); k == nil || k.ID != "existing" {
		t.Fatal("existing synced key must remain untouched when paginated pull fails")
	}
}

// A key revoked on the gateway while a pull is out stays revoked: the pull's
// snapshot predates the revocation and must not load the key again.
func TestSyncKeysFromControlPlane_StaleSnapshotDoesNotReactivateRevokedKey(t *testing.T) {
	for name, complete := range map[string]string{"marker missing": "", "complete": `,"complete":true`} {
		t.Run(name, func(t *testing.T) {
			ks := NewKeyStore(authCfg(config.AuthKeyConfig{Name: "config-key", Key: "sk-agentcc-config", KeyType: "internal"}))
			ks.SyncFromHashes([]SyncedKey{
				{ID: "key_victim", Name: "victim", KeyHash: HashKey("sk-agentcc-victim")},
				{ID: "key_keep", Name: "keep", KeyHash: HashKey("sk-agentcc-keep")},
			})

			body := `{"status":true,"result":[` +
				`{"id":"key_victim","name":"victim","key_hash":"` + HashKey("sk-agentcc-victim") + `"},` +
				`{"id":"key_keep","name":"keep","key_hash":"` + HashKey("sk-agentcc-keep") + `"}]` + complete + `}`
			// The revocation lands while the control-plane pull is in flight.
			controlPlane := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				ks.Revoke("key_victim")
				io.WriteString(w, body)
			}))
			defer controlPlane.Close()

			if err := SyncKeysFromControlPlane(context.Background(), controlPlane.URL, "", ks); err != nil {
				t.Fatalf("SyncKeysFromControlPlane(stale snapshot): %v", err)
			}
			if ks.Authenticate("sk-agentcc-victim") != nil {
				t.Fatal("stale snapshot must not reactivate a key revoked while the pull was in flight")
			}
			if k := ks.Authenticate("sk-agentcc-keep"); k == nil || k.ID != "key_keep" {
				t.Fatalf("unrevoked key = %+v, want key_keep active", k)
			}
			if k := ks.Authenticate("sk-agentcc-config"); k == nil || k.ID != "cfg_1" {
				t.Fatalf("config key = %+v, want cfg_1 preserved", k)
			}
		})
	}
}

// A revocation only outranks snapshots taken before it. A pull that starts
// after the revocation and no longer lists the key drops its tombstone, so a
// key with that id created later loads normally.
func TestSyncKeysFromControlPlane_RevocationTombstoneIsPrunedByLaterSnapshot(t *testing.T) {
	ks := NewKeyStore(authCfg())
	ks.SyncFromHashes([]SyncedKey{{ID: "key_victim", Name: "victim", KeyHash: HashKey("sk-agentcc-victim")}})
	ks.Revoke("key_victim")

	srv := keySyncServer(t, http.StatusOK, `{"status":true,"result":[{"id":"key_other","name":"other","key_hash":"`+
		HashKey("sk-agentcc-other")+`"}],"complete":true}`)
	if err := SyncKeysFromControlPlane(context.Background(), srv.URL, "", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane: %v", err)
	}
	ks.mu.RLock()
	_, idKept := ks.revokedAtSeq["key_victim"]
	_, hashKept := ks.revokedHashes[HashKey("sk-agentcc-victim")]
	ks.mu.RUnlock()
	if idKept || hashKept {
		t.Fatalf("tombstones kept after a later snapshot that no longer lists the key (id=%v hash=%v)", idKept, hashKept)
	}

	ks.SyncFromHashes([]SyncedKey{{ID: "key_victim", Name: "victim", KeyHash: HashKey("sk-agentcc-victim")}})
	if ks.Authenticate("sk-agentcc-victim") == nil {
		t.Fatal("a key listed by a snapshot taken after its revocation must load")
	}
}
