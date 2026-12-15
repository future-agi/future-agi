package auth

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestKeyStoreStartupWindowWithInjectedClock(t *testing.T) {
	const unknown = "sk-agentcc-clock-window-001"
	clock := &fakeClock{t: time.Date(2026, 12, 1, 10, 0, 0, 0, time.UTC)}
	ks := NewKeyStore(config.AuthConfig{Enabled: true}, true)
	ks.SetClock(clock.Now)

	if !ks.KeySyncPending(unknown) {
		t.Fatal("at t=0 before first sync: KeySyncPending = false, want true")
	}

	clock.Advance(StartupKeySyncWindow - time.Second)
	if !ks.KeySyncPending(unknown) {
		t.Fatal("just before window end: KeySyncPending = false, want true")
	}

	clock.Advance(time.Second)
	if ks.KeySyncPending(unknown) {
		t.Fatal("at StartupKeySyncWindow: KeySyncPending = true, want false")
	}

	clock.Advance(time.Minute)
	if ks.KeySyncPending(unknown) {
		t.Fatal("past StartupKeySyncWindow: KeySyncPending = true, want false")
	}
}

func TestKeyStoreSuccessfulSyncWithoutConfigConflictsEndsStartupWaitButKeepsReadiness(t *testing.T) {
	const (
		seed    = "sk-agentcc-seed-noconflicts-001"
		valid   = "sk-agentcc-valid-noconflicts-001"
		unknown = "sk-agentcc-unknown-noconflicts-001"
	)
	ks := NewKeyStore(config.AuthConfig{
		Enabled: true,
		Keys: []config.AuthKeyConfig{{
			Name:    "seed",
			Key:     seed,
			KeyType: "internal",
		}},
	}, true)

	if ks.KeyListLoaded() || !ks.ConfigKeyPending(seed) || !ks.KeySyncPending(unknown) {
		t.Fatalf("before sync: loaded=%v configPending=%v syncPending=%v",
			ks.KeyListLoaded(), ks.ConfigKeyPending(seed), ks.KeySyncPending(unknown))
	}

	app := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{
			"status": true,
			"result": []map[string]any{{
				"id":       "key_1",
				"name":     "valid",
				"key_hash": HashKey(valid),
				"metadata": map[string]string{
					"org_id":  "org-1",
					"user_id": "01234567-89ab-4cde-8fab-0123456789ab",
				},
			}},
			"snapshot": map[string]any{"complete": true, "issued_ever": 1},
		})
	}))
	defer app.Close()

	if err := SyncKeysFromControlPlane(context.Background(), app.URL, "", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane: %v", err)
	}

	// Readiness is unchanged: with config seeds, the list counts as loaded
	// only once config_conflicts is answered (readyz, hosted readiness and
	// key health read KeyListLoaded).
	if ks.KeyListLoaded() {
		t.Fatal("after successful sync without config_conflicts: KeyListLoaded = true, want false (seeds still pending)")
	}
	if !ks.ConfigKeyPending(seed) || ks.Authenticate(seed) != nil {
		t.Fatal("seed was released before config_conflicts was answered")
	}
	if ks.KeySyncPending(unknown) {
		t.Fatal("after successful sync without config_conflicts: KeySyncPending(unknown) = true, want false")
	}
	if ks.Authenticate(valid) == nil {
		t.Fatal("synced valid key failed to authenticate")
	}
}
