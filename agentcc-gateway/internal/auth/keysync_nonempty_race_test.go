package auth

import (
	"context"
	"encoding/json"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestApplyPulledKeys_PreservesKeyCreatedDuringNonEmptyPull(t *testing.T) {
	ks := seededKeyStore(t)
	withFakeClock(ks, time.Duration(config.DefaultKeySyncNewKeyGraceSeconds)*time.Second)

	pull := ks.BeginKeySyncPull()
	minted, raw := ks.Create("minted-during-pull", "", nil, nil, nil)

	n, ok := ks.ApplyPulledKeys(pull, []SyncedKey{
		{ID: "key_a", Name: "synced-a", KeyHash: HashKey("sk-agentcc-synced-a")},
	})
	if !ok || n != 1 {
		t.Fatalf("ApplyPulledKeys = %d, %v; want 1, true", n, ok)
	}
	assertLive(t, ks, raw, minted.ID, "key created during non-empty pull")
	assertGone(t, ks, "sk-agentcc-synced-b", "key_b", "removed older synced key")
	assertLive(t, ks, "sk-agentcc-synced-a", "key_a", "listed synced key")
	assertConfigKeyKept(t, ks)
}

func TestApplyPulledKeys_PreservesKeyWithinGraceBeforeNonEmptyPull(t *testing.T) {
	ks := seededKeyStore(t)
	grace := time.Duration(config.DefaultKeySyncNewKeyGraceSeconds) * time.Second
	clock := withFakeClock(ks, grace)

	minted, raw := ks.Create("minted-before-pull", "", nil, nil, nil)
	clock.advance(grace - time.Second)
	pull := ks.BeginKeySyncPull()

	n, ok := ks.ApplyPulledKeys(pull, []SyncedKey{
		{ID: "key_a", Name: "synced-a", KeyHash: HashKey("sk-agentcc-synced-a")},
	})
	if !ok || n != 1 {
		t.Fatalf("ApplyPulledKeys = %d, %v; want 1, true", n, ok)
	}
	assertLive(t, ks, raw, minted.ID, "key created within grace before pull")

	// Once grace expires and a later pull still omits the key, it is dropped.
	clock.advance(5 * time.Second)
	laterPull := ks.BeginKeySyncPull()
	n, ok = ks.ApplyPulledKeys(laterPull, []SyncedKey{
		{ID: "key_a", Name: "synced-a", KeyHash: HashKey("sk-agentcc-synced-a")},
	})
	if !ok || n != 1 {
		t.Fatalf("later ApplyPulledKeys = %d, %v; want 1, true", n, ok)
	}
	assertGone(t, ks, raw, minted.ID, "key past grace omitted by later pull")
}

func TestApplyPulledKeys_DropsRevokedNewKeyAndReplacesListedNewKeyCleanly(t *testing.T) {
	ks := seededKeyStore(t)
	withFakeClock(ks, time.Duration(config.DefaultKeySyncNewKeyGraceSeconds)*time.Second)

	pull := ks.BeginKeySyncPull()
	revokedKey, revokedRaw := ks.Create("minted-then-revoked", "", nil, nil, nil)
	if !ks.Revoke(revokedKey.ID) {
		t.Fatalf("Revoke(%s) = false", revokedKey.ID)
	}
	listedKey, listedRaw := ks.Create("minted-and-listed", "", nil, nil, nil)

	n, ok := ks.ApplyPulledKeys(pull, []SyncedKey{
		{ID: "key_a", Name: "synced-a", KeyHash: HashKey("sk-agentcc-synced-a")},
		{ID: "django-uuid-listed", Name: "synced-listed", KeyHash: listedKey.KeyHash},
	})
	if !ok || n != 2 {
		t.Fatalf("ApplyPulledKeys = %d, %v; want 2, true", n, ok)
	}
	assertGone(t, ks, revokedRaw, revokedKey.ID, "revoked newly created key")
	assertLive(t, ks, listedRaw, "django-uuid-listed", "listed key replaced with control-plane id")
	if ks.Get(listedKey.ID) != nil {
		t.Errorf("stale gateway-minted id %q still present in byID after replacement", listedKey.ID)
	}
}

func TestSyncKeysFromControlPlane_ConcurrentCreateSurvivesNonEmptyPull(t *testing.T) {
	ks := seededKeyStore(t)
	payload, err := json.Marshal(map[string]any{
		"status": true,
		"result": []map[string]any{
			{
				"id":         "key_a",
				"name":       "synced-a",
				"key_hash":   HashKey("sk-agentcc-synced-a"),
				"key_prefix": "sk-agentcc-...",
			},
		},
	})
	if err != nil {
		t.Fatalf("marshal payload: %v", err)
	}
	srv, arrived, release := blockingKeySyncServer(t, string(payload), string(payload))

	done := make(chan error, 1)
	go func() {
		done <- SyncKeysFromControlPlane(context.Background(), srv.URL, "", ks)
	}()

	<-arrived
	minted, raw := ks.Create("created-while-pull-in-flight", "", nil, nil, nil)
	release()

	if syncErr := <-done; syncErr != nil {
		t.Fatalf("SyncKeysFromControlPlane error: %v", syncErr)
	}
	assertLive(t, ks, raw, minted.ID, "key created while non-empty pull was in flight")
	assertGone(t, ks, "sk-agentcc-synced-b", "key_b", "removed older synced key")
	assertLive(t, ks, "sk-agentcc-synced-a", "key_a", "listed synced key")
}
