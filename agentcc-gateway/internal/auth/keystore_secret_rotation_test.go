package auth

import (
	"context"
	"encoding/json"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	gatewayadmin "github.com/futureagi/agentcc-gateway/internal/contracts/generated"
)

// TH-14033: a key's secret is rotated in place. These tests drive the store
// the way Django does: an additive push (POST /-/keys/sync → LoadFromHashes)
// right after the rotation, and the periodic key list every replica pulls.

func secretRotationStore() (*KeyStore, *fakeClock) {
	ks := NewKeyStore(config.AuthConfig{Enabled: true}, true)
	clock := &fakeClock{t: time.Date(2026, 12, 17, 12, 0, 0, 0, time.UTC)}
	// SetClock also moves the store's creation time onto the fake clock, so the
	// startup key-sync window is measured on the same clock as the grace
	// period. Setting ks.now alone leaves createdAt on the wall clock, and
	// KeySyncPending then depends on today's date.
	ks.SetClock(clock.Now)
	return ks, clock
}

func secretRotationKey(raw string) SyncedKey {
	return SyncedKey{
		ID: "key_rotating", Name: "billing-service", KeyHash: HashKey(raw),
		Models: []string{"gpt-4o"}, Providers: []string{"openai"},
		Metadata: map[string]string{"org_id": "synthetic-org", "user_id": "4f0c8f8e-7d43-4a4b-9a55-1d1b6a4b9c11", "rate_limit_rpm": "60"},
	}
}

// rotated is key after a rotation to newRaw whose previous secret, prevRaw,
// works until expires. An empty prevRaw is a rotation with no grace period.
func rotated(key SyncedKey, newRaw, prevRaw string, expires time.Time) SyncedKey {
	key.KeyHash = HashKey(newRaw)
	key.PrevKeyHash = ""
	if prevRaw != "" {
		key.PrevKeyHash = HashKey(prevRaw)
	}
	key.PrevExpiresAt = &expires
	return key
}

func mustAuth(t *testing.T, ks *KeyStore, raw, what string) *APIKey {
	t.Helper()
	key := ks.Authenticate(raw)
	if key == nil {
		t.Fatalf("%s: got 401, want the key to authenticate", what)
	}
	return key
}

func mustReject(t *testing.T, ks *KeyStore, raw, what string) {
	t.Helper()
	if key := ks.Authenticate(raw); key != nil {
		t.Fatalf("%s: authenticated key %s, want 401", what, key.ID)
	}
}

func TestSecretRotation_BothSecretsAuthenticateTheSameKey(t *testing.T) {
	ks, clock := secretRotationStore()
	original := secretRotationKey("sk-agentcc-old")
	if ks.LoadFromHashes([]SyncedKey{original}) != 1 {
		t.Fatal("initial key not loaded")
	}
	before := mustAuth(t, ks, "sk-agentcc-old", "before rotation")
	before.SetBalanceMicros(4_200_000)
	createdAt := before.CreatedAt

	push := rotated(original, "sk-agentcc-new", "sk-agentcc-old", clock.Now().Add(24*time.Hour))
	if loaded := ks.LoadFromHashes([]SyncedKey{push}); loaded != 1 {
		t.Fatalf("rotation push loaded %d, want 1", loaded)
	}

	cur := mustAuth(t, ks, "sk-agentcc-new", "new secret")
	prev := mustAuth(t, ks, "sk-agentcc-old", "previous secret during grace")
	if cur != prev {
		t.Fatal("the two secrets resolve to different key objects; spend and limits would split")
	}
	if cur.ID != "key_rotating" || cur.Name != "billing-service" ||
		len(cur.AllowedModels) != 1 || cur.AllowedModels[0] != "gpt-4o" ||
		len(cur.AllowedProviders) != 1 || cur.AllowedProviders[0] != "openai" ||
		cur.Metadata["rate_limit_rpm"] != "60" {
		t.Fatalf("rotation changed the key's identity or settings: %+v", cur)
	}
	if cur.BalanceMicros() != 4_200_000 {
		t.Fatalf("credit balance after rotation = %d, want it carried over", cur.BalanceMicros())
	}
	if !cur.CreatedAt.Equal(createdAt) {
		t.Fatalf("created_at reset by rotation: %v, want %v", cur.CreatedAt, createdAt)
	}
	if ks.Count() != 1 {
		t.Fatalf("store holds %d keys after rotation, want 1", ks.Count())
	}
	if got := ks.SecretSlot(cur, "sk-agentcc-new"); got != SecretSlotCurrent {
		t.Fatalf("slot of the new secret = %q, want current", got)
	}
	if got := ks.SecretSlot(cur, "sk-agentcc-old"); got != SecretSlotPrevious {
		t.Fatalf("slot of the old secret = %q, want previous", got)
	}
	payload, err := json.Marshal(cur)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(payload), HashKey("sk-agentcc-old")) || strings.Contains(string(payload), HashKey("sk-agentcc-new")) {
		t.Fatal("a secret's hash is serialized with the key")
	}
}

func TestSecretRotation_GracePeriodExpiresOnTheGatewayClockWithoutASync(t *testing.T) {
	ks, clock := secretRotationStore()
	original := secretRotationKey("sk-agentcc-old")
	ks.LoadFromHashes([]SyncedKey{original})
	ks.LoadFromHashes([]SyncedKey{rotated(original, "sk-agentcc-new", "sk-agentcc-old", clock.Now().Add(24*time.Hour))})

	clock.Advance(24*time.Hour - time.Second)
	mustAuth(t, ks, "sk-agentcc-old", "previous secret one second before expiry")

	// No sync, no push: only the clock moves.
	clock.Advance(2 * time.Second)
	mustReject(t, ks, "sk-agentcc-old", "previous secret after its grace period, sync paused")
	mustAuth(t, ks, "sk-agentcc-new", "new secret after the grace period")
	if ks.KeySyncPending("sk-agentcc-old") {
		t.Fatal("an expired previous secret is answered 503 instead of 401")
	}
}

func TestSecretRotation_NoGraceStopsTheOldSecretAtOnce(t *testing.T) {
	ks, clock := secretRotationStore()
	original := secretRotationKey("sk-agentcc-old")
	ks.LoadFromHashes([]SyncedKey{original})
	ks.LoadFromHashes([]SyncedKey{rotated(original, "sk-agentcc-new", "", clock.Now())})

	mustReject(t, ks, "sk-agentcc-old", "old secret after a rotation with no grace")
	mustAuth(t, ks, "sk-agentcc-new", "new secret")
}

func TestSecretRotation_EndGracePeriodNow(t *testing.T) {
	ks, clock := secretRotationStore()
	original := secretRotationKey("sk-agentcc-old")
	ks.LoadFromHashes([]SyncedKey{original})
	push := rotated(original, "sk-agentcc-new", "sk-agentcc-old", clock.Now().Add(7*24*time.Hour))
	ks.LoadFromHashes([]SyncedKey{push})
	mustAuth(t, ks, "sk-agentcc-old", "previous secret during grace")

	clock.Advance(time.Hour)
	ended := rotated(original, "sk-agentcc-new", "", clock.Now())
	if loaded := ks.LoadFromHashes([]SyncedKey{ended}); loaded != 0 {
		t.Fatalf("ending the grace period loaded %d new keys, want 0", loaded)
	}
	mustReject(t, ks, "sk-agentcc-old", "previous secret after End grace period now")
	mustAuth(t, ks, "sk-agentcc-new", "new secret after End grace period now")

	// A push may never bring a previous secret back or lengthen its life.
	ks.LoadFromHashes([]SyncedKey{push})
	mustReject(t, ks, "sk-agentcc-old", "a stale push replayed after the grace period ended")
}

func TestSecretRotation_RotatingTwiceKeepsOnlyTheTwoNewestSecrets(t *testing.T) {
	ks, clock := secretRotationStore()
	original := secretRotationKey("sk-agentcc-first")
	ks.LoadFromHashes([]SyncedKey{original})
	ks.LoadFromHashes([]SyncedKey{rotated(original, "sk-agentcc-second", "sk-agentcc-first", clock.Now().Add(24*time.Hour))})
	clock.Advance(time.Minute)
	ks.LoadFromHashes([]SyncedKey{rotated(original, "sk-agentcc-third", "sk-agentcc-second", clock.Now().Add(24*time.Hour))})

	mustReject(t, ks, "sk-agentcc-first", "the oldest secret after a second rotation")
	second := mustAuth(t, ks, "sk-agentcc-second", "the previous secret")
	third := mustAuth(t, ks, "sk-agentcc-third", "the current secret")
	if second != third {
		t.Fatal("the two valid secrets resolve to different key objects")
	}

	// The first rotation's push arriving late names a secret this key has
	// already rotated away from: it must not roll the key back.
	ks.LoadFromHashes([]SyncedKey{rotated(original, "sk-agentcc-second", "sk-agentcc-first", clock.Now().Add(24*time.Hour))})
	mustReject(t, ks, "sk-agentcc-first", "the oldest secret after a late first-rotation push")
	mustAuth(t, ks, "sk-agentcc-third", "the current secret after a late first-rotation push")
}

func TestSecretRotation_RevokeEndsBothSecrets(t *testing.T) {
	ks, clock := secretRotationStore()
	original := secretRotationKey("sk-agentcc-old")
	ks.LoadFromHashes([]SyncedKey{original})
	push := rotated(original, "sk-agentcc-new", "sk-agentcc-old", clock.Now().Add(24*time.Hour))
	ks.LoadFromHashes([]SyncedKey{push})

	if !ks.Revoke("key_rotating") {
		t.Fatal("revoke: key not found")
	}
	mustReject(t, ks, "sk-agentcc-new", "current secret after revoke")
	mustReject(t, ks, "sk-agentcc-old", "previous secret after revoke")

	// A list read before the revoke must not bring either secret back.
	ks.SyncFromHashes([]SyncedKey{push})
	mustReject(t, ks, "sk-agentcc-new", "current secret after a stale list")
	mustReject(t, ks, "sk-agentcc-old", "previous secret after a stale list")
	// Nor may a rotation push revive a revoked key.
	ks.LoadFromHashes([]SyncedKey{rotated(original, "sk-agentcc-newer", "sk-agentcc-new", clock.Now().Add(time.Hour))})
	mustReject(t, ks, "sk-agentcc-newer", "a rotation pushed after the revoke")
}

// Every replica pulls the key list: a replica the push never reached accepts
// the new secret, honours the grace period, and expires it on its own clock.
func TestSecretRotation_ReplicaLearnsTheRotationFromTheKeyList(t *testing.T) {
	ks, clock := secretRotationStore()
	original := secretRotationKey("sk-agentcc-old")
	ks.SyncFromHashes([]SyncedKey{original})
	mustAuth(t, ks, "sk-agentcc-old", "before rotation")

	listed := rotated(original, "sk-agentcc-new", "sk-agentcc-old", clock.Now().Add(time.Hour))
	clock.Advance(time.Second)
	ks.SyncFromHashes([]SyncedKey{listed})
	if mustAuth(t, ks, "sk-agentcc-new", "new secret on a replica") != mustAuth(t, ks, "sk-agentcc-old", "previous secret on a replica") {
		t.Fatal("a replica holds the two secrets as different keys")
	}
	clock.Advance(time.Hour)
	mustReject(t, ks, "sk-agentcc-old", "previous secret on a replica after expiry")
	mustAuth(t, ks, "sk-agentcc-new", "new secret on a replica after expiry")
}

func TestSecretRotation_ContractFields(t *testing.T) {
	hash := HashKey("sk-agentcc-new")
	prev := HashKey("sk-agentcc-old")
	expires := "2026-12-18T12:00:00.123456+00:00"
	sk, err := SyncedKeyFromContract(&gatewayadmin.SyncedKey{
		ID: "key_rotating", KeyHash: hash, PreviousKeyHash: &prev, PreviousKeyExpiresAt: &expires,
	})
	if err != nil {
		t.Fatalf("Django's rotation payload was refused: %v", err)
	}
	if sk.PrevKeyHash != prev || sk.PrevExpiresAt == nil || sk.PrevExpiresAt.Year() != 2026 {
		t.Fatalf("rotation fields not converted: %+v", sk)
	}

	bad := "not-a-hash"
	if _, err := SyncedKeyFromContract(&gatewayadmin.SyncedKey{
		ID: "key_rotating", KeyHash: hash, PreviousKeyHash: &bad, PreviousKeyExpiresAt: &expires,
	}); err == nil {
		t.Fatal("a previous_key_hash that is not a SHA-256 was accepted")
	}
	if _, err := SyncedKeyFromContract(&gatewayadmin.SyncedKey{
		ID: "key_rotating", KeyHash: hash, PreviousKeyHash: &prev,
	}); err == nil {
		t.Fatal("a previous secret with no expiry was accepted")
	}
}

func TestSecretRotation_ConfigKeyIsNeverRotatedByAPush(t *testing.T) {
	raw := "sk-agentcc-config-key"
	ks := NewKeyStore(authCfg(config.AuthKeyConfig{Key: raw, Name: "ops"}))
	cfgKey := ks.Authenticate(raw)
	if cfgKey == nil {
		t.Fatal("config key did not load")
	}
	expires := time.Now().Add(time.Hour)
	push := SyncedKey{ID: cfgKey.ID, KeyHash: HashKey("sk-agentcc-hijack"), PrevKeyHash: HashKey(raw), PrevExpiresAt: &expires}
	if ks.LoadFromHashes([]SyncedKey{push}) != 0 {
		t.Fatal("a push replaced a config.yaml key's secret")
	}
	mustReject(t, ks, "sk-agentcc-hijack", "a pushed secret for a config.yaml key")
	mustAuth(t, ks, raw, "the config.yaml key after a refused push")
}

// A push names the secrets that stop with it, so that other replicas can hear of them.
func TestSecretRotation_APushNamesWhatItEnds(t *testing.T) {
	ks, clock := secretRotationStore()
	key := secretRotationKey("sk-1")
	later, now := clock.Now().Add(time.Hour), clock.Now()
	for i, step := range []struct {
		push  SyncedKey
		ended []string
	}{
		{key, nil},
		{rotated(key, "sk-2", "sk-1", later), nil},                // both work
		{rotated(key, "sk-2", "sk-1", later), nil},                // the same again
		{rotated(key, "sk-3", "sk-2", later), []string{"sk-1"}},   // only two at a time
		{rotated(key, "sk-3", "", now), []string{"sk-2"}},         // the grace period ends
		{rotated(key, "sk-3", "", now), nil},                      // the same again
		{rotated(key, "sk-4", "", now), []string{"sk-3"}},         // no grace
		{rotated(key, "sk-1", "", now), nil},                      // an older push
		{rotated(key, "sk-5", "sk-4", later), nil},                // both work
		{rotated(key, "sk-6", "", now), []string{"sk-5", "sk-4"}}, // both end
	} {
		_, ended := ks.LoadFromHashesEnding([]SyncedKey{step.push})
		var want []string
		for _, raw := range step.ended {
			want = append(want, HashKey(raw))
		}
		if !slices.Equal(ended, want) {
			t.Errorf("step %d ended %d secrets, want %q", i, len(ended), step.ended)
		}
	}
}

// A replica that still holds the secret before a rotation refuses it once another replica
// has told that it ended, and the key goes on with the next key list.
func TestSecretRotation_ASecretThatEndedElsewhereIsRefused(t *testing.T) {
	ended := map[string]bool{}
	check := func(_ context.Context, _, hash string) (bool, error) { return ended[hash], nil }
	ks, clock := secretRotationStore()
	key := secretRotationKey("sk-1")
	ks.LoadFromHashes([]SyncedKey{key})
	ks.SetRevocationIdentityCheck(check)
	mustAuth(t, ks, "sk-1", "before the rotation")
	ended[HashKey("sk-1")] = true
	mustReject(t, ks, "sk-1", "after it, without the new key list")
	ks.LoadFromHashes([]SyncedKey{rotated(key, "sk-2", "", clock.Now())})
	mustAuth(t, ks, "sk-2", "with the new key list")

	later := clock.Now().Add(time.Hour)
	ks.LoadFromHashes([]SyncedKey{rotated(key, "sk-3", "sk-2", later)})
	ctx := WithRequestRevocation(context.Background())
	if key, _, err := ks.activeWithRevocationCtx(ctx, HashKey("sk-3"), false); key == nil || err != nil {
		t.Fatal(err)
	}
	mustAuth(t, ks, "sk-2", "in its grace period")
	ended[HashKey("sk-2")] = true
	mustReject(t, ks, "sk-2", "when its grace period was ended elsewhere")
	if key, _, _ := ks.activeWithRevocationCtx(ctx, HashKey("sk-2"), false); key != nil {
		t.Error("the answer for the new secret served for the old one")
	}
	mustAuth(t, ks, "sk-3", "the new secret goes on")
}
