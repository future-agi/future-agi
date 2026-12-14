package auth

import (
	"encoding/json"
	"fmt"
	"maps"
	"math"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	gatewayadmin "github.com/futureagi/agentcc-gateway/internal/contracts/generated"
)

// helper to build a minimal AuthConfig with the given key configs.
func authCfg(keys ...config.AuthKeyConfig) config.AuthConfig {
	return config.AuthConfig{Enabled: true, Keys: keys}
}

// ---------- NewKeyStore ----------

func TestNewKeyStore_LoadsFromConfig(t *testing.T) {
	cfg := authCfg(
		config.AuthKeyConfig{Name: "key-a", Key: "raw-key-a", Owner: "alice"},
		config.AuthKeyConfig{Name: "key-b", Key: "raw-key-b", Owner: "bob"},
	)
	ks := NewKeyStore(cfg)

	if ks.Count() != 2 {
		t.Fatalf("expected 2 keys, got %d", ks.Count())
	}

	// Both keys should be retrievable by their assigned IDs.
	a := ks.Get("cfg_1")
	b := ks.Get("cfg_2")
	if a == nil || b == nil {
		t.Fatal("expected both keys to be retrievable by ID")
	}
	if a.Name != "key-a" {
		t.Errorf("expected name key-a, got %s", a.Name)
	}
	if b.Owner != "bob" {
		t.Errorf("expected owner bob, got %s", b.Owner)
	}
}

func TestNewKeyStore_SkipsEmptyKey(t *testing.T) {
	cfg := authCfg(
		config.AuthKeyConfig{Name: "valid", Key: "some-key", Owner: "alice"},
		config.AuthKeyConfig{Name: "empty", Key: "", Owner: "bob"},
	)
	ks := NewKeyStore(cfg)

	if ks.Count() != 1 {
		t.Fatalf("expected 1 key (empty should be skipped), got %d", ks.Count())
	}
}

// ---------- Authenticate ----------

func TestAuthenticate_ValidKey(t *testing.T) {
	cfg := authCfg(config.AuthKeyConfig{Name: "test", Key: "my-secret", Owner: "alice"})
	ks := NewKeyStore(cfg)

	k := ks.Authenticate("my-secret")
	if k == nil {
		t.Fatal("expected valid key, got nil")
	}
	if k.Name != "test" {
		t.Errorf("expected name test, got %s", k.Name)
	}
	if k.Owner != "alice" {
		t.Errorf("expected owner alice, got %s", k.Owner)
	}
}

func TestAuthenticate_InvalidKey(t *testing.T) {
	cfg := authCfg(config.AuthKeyConfig{Name: "test", Key: "my-secret", Owner: "alice"})
	ks := NewKeyStore(cfg)

	if got := ks.Authenticate("wrong-key"); got != nil {
		t.Errorf("expected nil for invalid key, got %+v", got)
	}
}

func TestAuthenticate_SetsLastUsedAt(t *testing.T) {
	cfg := authCfg(config.AuthKeyConfig{Name: "test", Key: "my-secret", Owner: "alice"})
	ks := NewKeyStore(cfg)

	k := ks.Get("cfg_1")
	if k.GetLastUsedAt() != nil {
		t.Fatal("expected LastUsedAt to be nil before authentication")
	}

	before := time.Now()
	authed := ks.Authenticate("my-secret")
	after := time.Now()

	lastUsed := authed.GetLastUsedAt()
	if lastUsed == nil {
		t.Fatal("expected LastUsedAt to be set after authentication")
	}
	if lastUsed.Before(before) || lastUsed.After(after) {
		t.Errorf("LastUsedAt %v not in expected range [%v, %v]", lastUsed, before, after)
	}
}

func TestAuthenticate_RevokedKeyFails(t *testing.T) {
	ks := NewKeyStore(authCfg())

	key, rawKey := ks.Create("revoked", "alice", nil, nil, nil)

	if !ks.Revoke(key.ID) {
		t.Fatal("expected revoke to succeed")
	}

	if got := ks.Authenticate(rawKey); got != nil {
		t.Fatal("expected revoked key authentication to fail")
	}
}

func TestAuthenticate_ExpiredKeyFails(t *testing.T) {
	expires := time.Now().Add(-1 * time.Hour)

	cfg := authCfg(config.AuthKeyConfig{
		Name:      "expired",
		Key:       "expired-secret",
		Owner:     "alice",
		ExpiresAt: expires.Format(time.RFC3339),
	})

	ks := NewKeyStore(cfg)

	if got := ks.Authenticate("expired-secret"); got != nil {
		t.Fatal("expected expired key authentication to fail")
	}
}

// ---------- CanAccessModel ----------

func TestCanAccessModel_NoRestrictions(t *testing.T) {
	k := &APIKey{AllowedModels: nil}
	if !k.CanAccessModel("gpt-4") {
		t.Error("expected unrestricted key to allow any model")
	}

	k2 := &APIKey{AllowedModels: []string{}}
	if !k2.CanAccessModel("gpt-4") {
		t.Error("expected empty AllowedModels to allow any model")
	}
}

func TestCanAccessModel_Allowed(t *testing.T) {
	k := &APIKey{AllowedModels: []string{"gpt-4", "gpt-3.5-turbo"}}
	if !k.CanAccessModel("gpt-4") {
		t.Error("expected gpt-4 to be allowed")
	}
}

func TestCanAccessModel_Denied(t *testing.T) {
	k := &APIKey{AllowedModels: []string{"gpt-4"}}
	if k.CanAccessModel("claude-3") {
		t.Error("expected claude-3 to be denied")
	}
}

// ---------- CanAccessProvider ----------

func TestCanAccessProvider_NoRestrictions(t *testing.T) {
	k := &APIKey{AllowedProviders: nil}
	if !k.CanAccessProvider("openai") {
		t.Error("expected unrestricted key to allow any provider")
	}

	k2 := &APIKey{AllowedProviders: []string{}}
	if !k2.CanAccessProvider("openai") {
		t.Error("expected empty AllowedProviders to allow any provider")
	}
}

func TestCanAccessProvider_Allowed(t *testing.T) {
	k := &APIKey{AllowedProviders: []string{"openai", "anthropic"}}
	if !k.CanAccessProvider("anthropic") {
		t.Error("expected anthropic to be allowed")
	}
}

func TestCanAccessProvider_Denied(t *testing.T) {
	k := &APIKey{AllowedProviders: []string{"openai"}}
	if k.CanAccessProvider("anthropic") {
		t.Error("expected anthropic to be denied")
	}
}

// ---------- IsExpired ----------

func TestIsExpired_NoExpiry(t *testing.T) {
	k := &APIKey{ExpiresAt: nil}
	if k.IsExpired() {
		t.Error("expected nil ExpiresAt to mean not expired")
	}
}

func TestIsExpired_NotExpired(t *testing.T) {
	future := time.Now().Add(24 * time.Hour)
	k := &APIKey{ExpiresAt: &future}
	if k.IsExpired() {
		t.Error("expected future ExpiresAt to mean not expired")
	}
}

func TestIsExpired_Expired(t *testing.T) {
	past := time.Now().Add(-24 * time.Hour)
	k := &APIKey{ExpiresAt: &past}
	if !k.IsExpired() {
		t.Error("expected past ExpiresAt to mean expired")
	}
}

// ---------- IsActive ----------

func TestIsActive_Active(t *testing.T) {
	k := &APIKey{Status: "active", ExpiresAt: nil}
	if !k.IsActive() {
		t.Error("expected active key with no expiry to be active")
	}
}

func TestIsActive_Revoked(t *testing.T) {
	k := &APIKey{Status: "revoked", ExpiresAt: nil}
	if k.IsActive() {
		t.Error("expected revoked key to not be active")
	}
}

func TestIsActive_Expired(t *testing.T) {
	past := time.Now().Add(-24 * time.Hour)
	k := &APIKey{Status: "active", ExpiresAt: &past}
	if k.IsActive() {
		t.Error("expected active but expired key to not be active")
	}
}

// ---------- Create ----------

func TestCreate(t *testing.T) {
	ks := NewKeyStore(authCfg())

	key, rawKey := ks.Create("new-key", "owner1",
		[]string{"gpt-4"}, []string{"openai"},
		map[string]string{"env": "prod"})

	if !strings.HasPrefix(rawKey, "sk-agentcc-") {
		t.Errorf("expected raw key to start with sk-agentcc-, got %s", rawKey)
	}
	if key.Name != "new-key" {
		t.Errorf("expected name new-key, got %s", key.Name)
	}
	if key.Owner != "owner1" {
		t.Errorf("expected owner owner1, got %s", key.Owner)
	}
	if key.Status != "active" {
		t.Errorf("expected status active, got %s", key.Status)
	}
	if ks.Count() != 1 {
		t.Errorf("expected count 1, got %d", ks.Count())
	}

	// The returned raw key should authenticate successfully.
	authed := ks.Authenticate(rawKey)
	if authed == nil {
		t.Fatal("expected to authenticate with returned raw key")
	}
	if authed.ID != key.ID {
		t.Errorf("expected authenticated key ID %s, got %s", key.ID, authed.ID)
	}
}

// ---------- Revoke ----------

func TestRevoke(t *testing.T) {
	ks := NewKeyStore(authCfg())
	key, _ := ks.Create("revokeMe", "owner", nil, nil, nil)

	if !ks.Revoke(key.ID) {
		t.Fatal("expected Revoke to return true for existing key")
	}

	got := ks.Get(key.ID)
	if got.Status != "revoked" {
		t.Errorf("expected status revoked, got %s", got.Status)
	}
}

func TestRevoke_NotFound(t *testing.T) {
	ks := NewKeyStore(authCfg())
	if ks.Revoke("nonexistent") {
		t.Error("expected Revoke to return false for unknown ID")
	}
}

// ---------- Update ----------

func TestUpdate(t *testing.T) {
	ks := NewKeyStore(authCfg())
	key, _ := ks.Create("original", "alice", nil, nil, nil)

	newName := "updated"
	newOwner := "bob"
	newModels := []string{"gpt-4", "claude-3"}

	updated, ok := ks.Update(key.ID, &newName, &newOwner, newModels, nil, map[string]string{"team": "infra"})
	if !ok {
		t.Fatal("expected Update to return true")
	}
	if updated.Name != "updated" {
		t.Errorf("expected name updated, got %s", updated.Name)
	}
	if updated.Owner != "bob" {
		t.Errorf("expected owner bob, got %s", updated.Owner)
	}
	if len(updated.AllowedModels) != 2 {
		t.Errorf("expected 2 allowed models, got %d", len(updated.AllowedModels))
	}
	if updated.Metadata["team"] != "infra" {
		t.Errorf("expected metadata team=infra, got %s", updated.Metadata["team"])
	}
	if !updated.UpdatedAt.After(key.CreatedAt) || updated.UpdatedAt.Equal(key.CreatedAt) {
		// UpdatedAt should be at or after CreatedAt (they may be equal at nanosecond level)
	}
}

func TestUpdateMetadataDoesNotRaceWithAuthenticatedReaders(t *testing.T) {
	ks := NewKeyStore(authCfg())
	key, raw := ks.Create("reader", "", nil, nil, map[string]string{"org_id": "first"})
	var authenticated, readers sync.WaitGroup
	published := make(chan struct{})
	for range 4 {
		authenticated.Add(1)
		readers.Go(func() {
			snapshot := ks.Authenticate(raw)
			authenticated.Done()
			<-published
			if snapshot == nil || snapshot.Metadata["org_id"] != "first" {
				t.Error("authenticated reader lost its original org")
			}
		})
	}
	authenticated.Wait()
	for _, org := range []string{"second", "third"} {
		if _, ok := ks.Update(key.ID, nil, nil, nil, nil, map[string]string{"org_id": org}); !ok {
			t.Error("update failed")
		}
	}
	close(published)
	readers.Wait()
	if t.Failed() {
		return
	}

	// Exercise fresh lookups while publishing more snapshots. Each reader
	// may see either complete version, but never an absent or partial value.
	start := make(chan struct{})
	for range 4 {
		readers.Go(func() {
			<-start
			for range 64 {
				snapshot := ks.Authenticate(raw)
				if snapshot == nil || (snapshot.Metadata["org_id"] != "third" && snapshot.Metadata["org_id"] != "fourth") {
					t.Error("reader did not see a published org")
					return
				}
			}
		})
	}
	close(start)
	for range 64 {
		if _, ok := ks.Update(key.ID, nil, nil, nil, nil, map[string]string{"org_id": "fourth"}); !ok {
			t.Error("update failed")
		}
	}
	readers.Wait()
}

func TestKeyStoreUpdateKeepsSnapshotAndBalance(t *testing.T) {
	const raw = "fixture"
	ks := NewKeyStore(authCfg(config.AuthKeyConfig{Key: raw, KeyType: "managed", CreditBalance: 1,
		Metadata: map[string]string{"org_id": "first"}}))
	prior := ks.Authenticate(raw)
	updated, ok := ks.Update(prior.ID, nil, nil, nil, nil, map[string]string{"org_id": "second"})
	if !ok || ks.Get(prior.ID) != updated || ks.Authenticate(raw) != updated {
		t.Fatal("both indexes must return the updated snapshot")
	}
	if prior.Metadata["org_id"] != "first" || updated.Metadata["org_id"] != "second" {
		t.Error("old and new snapshots must retain their respective orgs")
	}
	prior.DeductMicros(1)
	if updated.BalanceMicros() != 999999 {
		t.Error("an in-flight deduction must reach the current balance")
	}
}

func TestKeyStoreRevokeKeepsPriorSnapshot(t *testing.T) {
	ks := NewKeyStore(authCfg())
	prior, raw := ks.Create("reader", "", nil, nil, nil)
	if !ks.Revoke(prior.ID) || ks.Authenticate(raw) != nil {
		t.Fatal("revoked key should not authenticate")
	}
	current := ks.Lookup(raw)
	if prior.Status != "active" || current == nil || current.Status != "revoked" || current != ks.Get(prior.ID) {
		t.Error("revoke must publish a new status without changing the prior snapshot")
	}
}

func TestUpdate_NotFound(t *testing.T) {
	ks := NewKeyStore(authCfg())
	name := "x"
	_, ok := ks.Update("nonexistent", &name, nil, nil, nil, nil)
	if ok {
		t.Error("expected Update to return false for unknown ID")
	}
}

// ---------- List ----------

func TestList(t *testing.T) {
	ks := NewKeyStore(authCfg())
	ks.Create("a", "o1", nil, nil, nil)
	ks.Create("b", "o2", nil, nil, nil)
	ks.Create("c", "o3", nil, nil, nil)

	keys := ks.List()
	if len(keys) != 3 {
		t.Fatalf("expected 3 keys, got %d", len(keys))
	}

	names := make(map[string]bool)
	for _, k := range keys {
		names[k.Name] = true
	}
	for _, n := range []string{"a", "b", "c"} {
		if !names[n] {
			t.Errorf("expected key %s in list", n)
		}
	}
}

// ---------- HashKey ----------

func TestHashKey(t *testing.T) {
	h1 := HashKey("test-key")
	h2 := HashKey("test-key")
	if h1 != h2 {
		t.Error("expected same input to produce same hash")
	}

	h3 := HashKey("different-key")
	if h1 == h3 {
		t.Error("expected different inputs to produce different hashes")
	}

	// Should be a valid hex string of SHA-256 length (64 hex chars).
	if len(h1) != 64 {
		t.Errorf("expected hash length 64, got %d", len(h1))
	}
}

// ---------- KeyPrefix ----------

func TestKeyPrefix(t *testing.T) {
	// Short key: len <= 12, prefix is first half + "..."
	short := keyPrefix("abcd")
	if short != "ab..." {
		t.Errorf("expected short key prefix 'ab...', got '%s'", short)
	}

	// Exactly 12 chars: len <= 12, prefix is first 6 + "..."
	exact12 := keyPrefix("123456789012")
	if exact12 != "123456..." {
		t.Errorf("expected exact12 prefix '123456...', got '%s'", exact12)
	}

	// Long key: len > 12, prefix is first 12 + "..."
	long := keyPrefix("sk-agentcc-abcdef1234567890")
	if long != "sk-agentcc-a..." {
		t.Errorf("expected long key prefix 'sk-agentcc-a...', got '%s'", long)
	}
}

// ---------- ExpiresAt from config ----------

func TestExpiresAt_FromConfig(t *testing.T) {
	expiresStr := "2030-06-15T12:00:00Z"
	cfg := authCfg(config.AuthKeyConfig{
		Name:      "expiring",
		Key:       "exp-key",
		Owner:     "alice",
		ExpiresAt: expiresStr,
	})
	ks := NewKeyStore(cfg)

	k := ks.Get("cfg_1")
	if k == nil {
		t.Fatal("expected key to exist")
	}
	if k.ExpiresAt == nil {
		t.Fatal("expected ExpiresAt to be set")
	}

	expected, _ := time.Parse(time.RFC3339, expiresStr)
	if !k.ExpiresAt.Equal(expected) {
		t.Errorf("expected ExpiresAt %v, got %v", expected, *k.ExpiresAt)
	}
}

// ---------- Synced-key expiry (control-plane path) ----------

func syncKeyStore() *KeyStore {
	return NewKeyStore(authCfg())
}

// fromWire decodes a key as the control plane sends it and converts it the way
// both sync paths do.
func fromWire(t *testing.T, payload string) SyncedKey {
	t.Helper()
	var wire gatewayadmin.SyncedKey
	if err := json.Unmarshal([]byte(payload), &wire); err != nil {
		t.Fatalf("unmarshal failed: %v", err)
	}
	sk, err := SyncedKeyFromContract(&wire)
	if err != nil {
		t.Fatalf("SyncedKeyFromContract: %v", err)
	}
	return sk
}

// Decoding the wire payload is where the original bug lived (the field was
// dropped); DRF emits RFC3339 with offset + fractional seconds.
func TestSyncedKey_DecodesExpiresAt(t *testing.T) {
	hash := HashKey("sk-agentcc-contractor")
	sk := fromWire(t, `{
		"id": "ck_1",
		"name": "contractor",
		"key_hash": "`+hash+`",
		"expires_at": "2030-06-15T12:30:45.123456Z"
	}`)
	if sk.ExpiresAt == nil {
		t.Fatal("expected ExpiresAt to decode from the wire, got nil")
	}
	want, _ := time.Parse(time.RFC3339, "2030-06-15T12:30:45.123456Z")
	if !sk.ExpiresAt.Equal(want) {
		t.Errorf("expected ExpiresAt %v, got %v", want, *sk.ExpiresAt)
	}

	// Null expiry must decode to nil (never-expiring keys).
	nullSk := fromWire(t, `{"id":"ck_2","key_hash":"`+hash+`","expires_at":null}`)
	if nullSk.ExpiresAt != nil {
		t.Errorf("expected nil ExpiresAt for null wire value, got %v", *nullSk.ExpiresAt)
	}
}

// Real wire payload with a past expiry, decoded then synced, must be rejected.
func TestSyncedExpiredKey_DecodeToReject(t *testing.T) {
	const rawKey = "sk-agentcc-synced-expired"
	sk := fromWire(t, `{"id":"ck_exp","name":"c","key_hash":"`+HashKey(rawKey)+
		`","expires_at":"2000-01-01T00:00:00Z"}`)

	ks := syncKeyStore()
	ks.SyncFromHashes([]SyncedKey{sk})

	if got := ks.Authenticate(rawKey); got != nil {
		t.Fatal("expected expired synced key (decoded from wire) to be rejected")
	}
}

func TestSyncFromHashes_ExpiredKeyRejected(t *testing.T) {
	const rawKey = "sk-agentcc-synced-expired-2"
	past := time.Now().Add(-1 * time.Hour)

	ks := syncKeyStore()
	ks.SyncFromHashes([]SyncedKey{{
		ID:        "ck_expired",
		Name:      "contractor",
		KeyHash:   HashKey(rawKey),
		ExpiresAt: &past,
	}})

	if k := ks.Get("ck_expired"); k == nil || k.ExpiresAt == nil {
		t.Fatal("expected synced key to carry ExpiresAt")
	}
	if got := ks.Authenticate(rawKey); got != nil {
		t.Fatal("expected expired synced key to be rejected")
	}
}

func TestSyncFromHashes_FutureExpiryAccepted(t *testing.T) {
	const rawKey = "sk-agentcc-synced-future"
	future := time.Now().Add(1 * time.Hour)

	ks := syncKeyStore()
	ks.SyncFromHashes([]SyncedKey{{
		ID:        "ck_future",
		Name:      "valid",
		KeyHash:   HashKey(rawKey),
		ExpiresAt: &future,
	}})

	if got := ks.Authenticate(rawKey); got == nil {
		t.Fatal("expected synced key with future expiry to authenticate")
	}
}

func TestSyncFromHashes_NilExpiryNeverExpires(t *testing.T) {
	const rawKey = "sk-agentcc-synced-noexpiry"

	ks := syncKeyStore()
	ks.SyncFromHashes([]SyncedKey{{
		ID:      "ck_noexpiry",
		Name:    "perpetual",
		KeyHash: HashKey(rawKey),
		// ExpiresAt nil — must remain non-expiring.
	}})

	k := ks.Get("ck_noexpiry")
	if k == nil || k.ExpiresAt != nil {
		t.Fatal("expected nil ExpiresAt on synced key")
	}
	if got := ks.Authenticate(rawKey); got == nil {
		t.Fatal("expected non-expiring synced key to authenticate")
	}
}

func TestLoadFromHashes_PropagatesExpiry(t *testing.T) {
	const rawKey = "sk-agentcc-loaded-expired"
	past := time.Now().Add(-1 * time.Hour)

	ks := syncKeyStore()
	ks.LoadFromHashes([]SyncedKey{{
		ID:        "ck_loaded",
		Name:      "loaded",
		KeyHash:   HashKey(rawKey),
		ExpiresAt: &past,
	}})

	if got := ks.Authenticate(rawKey); got != nil {
		t.Fatal("expected expired key loaded via LoadFromHashes to be rejected")
	}
}

// ---------- Key IDs across restarts ----------

// A restarted gateway must not reissue an ID the control plane already stores
// for another key: Django keys its rows by this ID.
func TestCreate_IDsDoNotRepeatAcrossRestarts(t *testing.T) {
	cfg := authCfg(config.AuthKeyConfig{Name: "internal", Key: "sk-agentcc-internal", KeyType: "internal"})

	seen := make(map[string]bool)
	for restart := 0; restart < 3; restart++ {
		ks := NewKeyStore(cfg)
		for i := 0; i < 50; i++ {
			key, _ := ks.Create("k", "", nil, nil, nil)
			if seen[key.ID] {
				t.Fatalf("restart %d: ID %s issued twice", restart, key.ID)
			}
			if key.ID == "key_1" || key.ID == "key_2" {
				t.Fatalf("restart %d: minted key got counter ID %s", restart, key.ID)
			}
			seen[key.ID] = true
		}
	}
}

// Keys synced back after a restart keep their IDs, so the control plane can
// still revoke and update them, and a key minted afterwards gets a fresh ID.
func TestSyncFromHashes_RestoresIDsAndCreateAvoidsThem(t *testing.T) {
	ks := syncKeyStore()
	ks.SyncFromHashes([]SyncedKey{
		{ID: "key_2", Name: "old-a", KeyHash: HashKey("sk-agentcc-old-a"), KeyPrefix: "sk-agentcc-o..."},
		{ID: "key_3", Name: "old-b", KeyHash: HashKey("sk-agentcc-old-b")},
	})

	if k := ks.Authenticate("sk-agentcc-old-a"); k == nil || k.ID != "key_2" {
		t.Fatalf("synced key authenticated as %+v, want ID key_2", k)
	}
	if got := ks.Get("key_2").KeyPrefix; got != "sk-agentcc-o..." {
		t.Errorf("KeyPrefix = %q, want the synced prefix", got)
	}

	created, raw := ks.Create("new", "", nil, nil, nil)
	if created.ID == "key_2" || created.ID == "key_3" {
		t.Fatalf("Create reused synced ID %s", created.ID)
	}
	if k := ks.Authenticate("sk-agentcc-old-a"); k == nil || k.ID != "key_2" {
		t.Fatal("creating a key displaced a synced one")
	}
	if k := ks.Authenticate(raw); k == nil || k.ID != created.ID {
		t.Fatal("new key does not authenticate under its own ID")
	}
}

// A synced key whose ID belongs to a different key is skipped, not loaded over
// it: the displaced key would vanish from the admin API, and revoking the
// synced ID would revoke the wrong key.
func TestSync_SkipsKeyWhoseIDBelongsToAnotherKey(t *testing.T) {
	cfg := authCfg(config.AuthKeyConfig{Name: "config-key", Key: "sk-agentcc-config-key"})

	for name, load := range map[string]func(*KeyStore, []SyncedKey) int{
		"SyncFromHashes": (*KeyStore).SyncFromHashes,
		"LoadFromHashes": (*KeyStore).LoadFromHashes,
	} {
		t.Run(name, func(t *testing.T) {
			ks := NewKeyStore(cfg) // the config key is cfg_1
			loaded := load(ks, []SyncedKey{
				{ID: "cfg_1", Name: "clashing", KeyHash: HashKey("sk-agentcc-clashing")},
				{ID: "key_9", Name: "fine", KeyHash: HashKey("sk-agentcc-fine")},
				{ID: "key_9", Name: "dup-in-set", KeyHash: HashKey("sk-agentcc-dup")},
			})

			if loaded != 1 {
				t.Errorf("loaded = %d, want 1", loaded)
			}
			if k := ks.Get("cfg_1"); k == nil || k.Name != "config-key" {
				t.Errorf("cfg_1 = %+v, want the config key untouched", k)
			}
			if ks.Authenticate("sk-agentcc-clashing") != nil || ks.Authenticate("sk-agentcc-dup") != nil {
				t.Error("a key with a clashing ID was loaded")
			}
			if k := ks.Authenticate("sk-agentcc-fine"); k == nil || k.ID != "key_9" {
				t.Error("the non-clashing key was not loaded")
			}
			if ks.Count() != 2 {
				t.Errorf("Count() = %d, want 2", ks.Count())
			}
		})
	}
}

// ---------- Control-plane versions ----------

// loadVersioned loads rows as a versioned walk that begins as it loads, as
// SyncKeysFromControlPlane loads a walk whose every page says it is
// versioned. SyncFromHashes is the legacy entry, whatever the rows carry.
func loadVersioned(ks *KeyStore, rows ...SyncedKey) int {
	return ks.loadWalk(rows, ks.beginWalk(), true)
}

// versionedRow is a synced key row at version v, allowing models.
func versionedRow(id, raw string, v int64, models ...string) SyncedKey {
	return SyncedKey{ID: id, KeyHash: HashKey(raw), Version: v, Models: models}
}

// otherRow is a second key in a set, so a set that leaves key_k out is not
// empty (an empty set drops no key).
var otherRow = SyncedKey{ID: "key_other", KeyHash: HashKey("sk-agentcc-other"), Version: 1}

// legacyOtherRow is otherRow as a control plane that predates versions serves
// it.
var legacyOtherRow = SyncedKey{ID: "key_other", KeyHash: HashKey("sk-agentcc-other")}

// keyState is the five update-contract fields of key_k, as a versioned update
// notice carries them.
type keyState struct {
	name      string
	models    []string
	providers []string
	metadata  map[string]string
}

// notify applies s to key_k as an update notice at version v.
func (s keyState) notify(ks *KeyStore, v int64) {
	owner := ""
	ks.UpdateVersioned("key_k", v, &s.name, &owner, s.models, s.providers, s.metadata)
}

// row is key_k's walk row at version v: in the control plane, equal versions
// mean equal content, so it carries s's fields.
func (s keyState) row(raw string, v int64) SyncedKey {
	return SyncedKey{ID: "key_k", Name: s.name, KeyHash: HashKey(raw), Version: v,
		Models: s.models, Providers: s.providers, Metadata: s.metadata}
}

// matches reports whether k is active with s's fields, metadata whole.
func (s keyState) matches(k *APIKey) bool {
	return k != nil && k.IsActive() && k.Name == s.name &&
		slices.Equal(k.AllowedModels, s.models) &&
		slices.Equal(k.AllowedProviders, s.providers) &&
		maps.Equal(k.Metadata, s.metadata)
}

// record returns a copy of the version record of id, and whether there is
// one.
func record(ks *KeyStore, id string) (keyVersion, bool) {
	ks.mu.RLock()
	defer ks.mu.RUnlock()
	kv := ks.versions[id]
	if kv == nil {
		return keyVersion{}, false
	}
	return *kv, true
}

// A walk row older than the version the store keeps is ignored. One at that
// version loads, since it carries the fields a notice does not (here a new
// expires_at), and a newer one replaces the key whole.
func TestVersions_WalkRowLoadsAtOrAboveTheVersionKept(t *testing.T) {
	const raw = "sk-agentcc-versioned"
	ks := syncKeyStore()
	loadVersioned(ks, versionedRow("key_k", raw, 3, "gpt-4o-mini"))

	if n := loadVersioned(ks, versionedRow("key_k", raw, 2, "gpt-4o", "o1")); n != 0 {
		t.Errorf("an older row loaded %d keys, want none", n)
	}
	if k := ks.Authenticate(raw); k == nil || !slices.Equal(k.AllowedModels, []string{"gpt-4o-mini"}) {
		t.Fatalf("key after an older row = %+v, want version 3's [gpt-4o-mini]", k)
	}

	expires := time.Now().Add(time.Hour).Truncate(time.Second)
	equal := versionedRow("key_k", raw, 3, "gpt-4o-mini")
	equal.ExpiresAt = &expires
	if n := loadVersioned(ks, equal); n != 1 {
		t.Errorf("a row at the version kept loaded %d keys, want 1", n)
	}
	if k := ks.Authenticate(raw); k == nil || k.ExpiresAt == nil || !k.ExpiresAt.Equal(expires) {
		t.Errorf("key after a row at the version kept = %+v, want its expires_at %v", k, expires)
	}

	loadVersioned(ks, versionedRow("key_k", raw, 4, "gpt-4o"))
	if k := ks.Authenticate(raw); k == nil || !slices.Equal(k.AllowedModels, []string{"gpt-4o"}) {
		t.Errorf("key after a newer row = %+v, want version 4's [gpt-4o]", k)
	}
}

// An update notice at the version the store keeps changes nothing, and an
// older one is ignored; a newer one applies.
func TestVersions_UpdateNoticeAppliesOnlyWhenNewer(t *testing.T) {
	const raw = "sk-agentcc-notice"
	ks := syncKeyStore()
	loadVersioned(ks, versionedRow("key_k", raw, 1, "gpt-4o"))
	third := keyState{name: "third", models: []string{"o1"}, providers: []string{}, metadata: map[string]string{"org_id": "org-1"}}
	third.notify(ks, 3)
	kept := ks.Get("key_k")

	keyState{name: "again", models: []string{"gpt-4o"}, providers: []string{}, metadata: map[string]string{}}.notify(ks, 3)
	keyState{name: "older", models: []string{"gpt-4o"}, providers: []string{}, metadata: map[string]string{}}.notify(ks, 2)

	if k := ks.Get("key_k"); k != kept || !third.matches(k) {
		t.Errorf("key = %+v after an equal and an older notice, want version 3 as it was", k)
	}
	fourth := keyState{name: "fourth", models: []string{"gpt-4o-mini"}, providers: []string{"openai"}, metadata: map[string]string{"org_id": "org-1"}}
	fourth.notify(ks, 4)
	if k := ks.Authenticate(raw); !fourth.matches(k) {
		t.Errorf("key = %+v after a newer notice, want version 4", k)
	}
}

// Notices keep the strict rule where walk rows do not: an update or a revoke
// at the version the store keeps changes nothing.
func TestEqualVersionNoticeChangesNothing(t *testing.T) {
	const raw = "sk-agentcc-equal-notice"
	ks := syncKeyStore()
	loadVersioned(ks, versionedRow("key_k", raw, 1, "gpt-4o"))
	second := keyState{name: "second", models: []string{"o1"}, providers: []string{}, metadata: map[string]string{"org_id": "org-1"}}
	second.notify(ks, 2)
	kept := ks.Get("key_k")

	keyState{name: "other", models: []string{"gpt-4o"}, providers: []string{}, metadata: map[string]string{}}.notify(ks, 2)
	if !ks.RevokeVersioned("key_k", 2) {
		t.Fatal("RevokeVersioned(key_k, 2) = false, want the notice counted as delivered")
	}
	if k := ks.Get("key_k"); k != kept || !second.matches(k) {
		t.Errorf("key_k = %+v after equal notices, want version 2 as it was", k)
	}
}

// A key disabled at a version stays disabled against any row at that version
// or below, kept or dropped, from a walk or an import: such a row was read
// before the disable. A newer row loads it, as every newer row does: the
// control plane serves a key only while it is active, so that row is a later
// state of the key.
func TestVersions_DisableSurvivesStaleActiveRows(t *testing.T) {
	const raw = "sk-agentcc-disabled"
	ks := syncKeyStore()
	loadVersioned(ks, versionedRow("key_k", raw, 1), otherRow)
	if !ks.RevokeVersioned("key_k", 2) {
		t.Fatal("RevokeVersioned(key_k, 2) = false, want the revoke taken")
	}

	for _, v := range []int64{1, 2} {
		loadVersioned(ks, versionedRow("key_k", raw, v), otherRow)
		if k := ks.Authenticate(raw); k != nil {
			t.Fatalf("key disabled at 2 authenticated as %+v after a row at %d", k, v)
		}
		if k := ks.Get("key_k"); k == nil || k.Status != "revoked" {
			t.Errorf("key_k = %+v after a row at %d, want it kept, revoked", k, v)
		}
	}

	// A walk that leaves the key out drops it; its disable stays.
	loadVersioned(ks, otherRow)
	if k := ks.Get("key_k"); k != nil {
		t.Fatalf("key_k = %+v after a walk that left it out, want it dropped", k)
	}
	loadVersioned(ks, versionedRow("key_k", raw, 2), otherRow)
	if n := ks.LoadFromHashes([]SyncedKey{{ID: "key_k", KeyHash: HashKey(raw)}}); n != 0 {
		t.Errorf("an import of the disabled key loaded %d keys, want none", n)
	}
	if k := ks.Lookup(raw); k != nil {
		t.Fatalf("dropped key disabled at 2 loaded again as %+v", k)
	}

	loadVersioned(ks, versionedRow("key_k", raw, 3), otherRow)
	if ks.Authenticate(raw) == nil {
		t.Error("a row at 3, newer than the disable, did not load the key")
	}
}

// A versioned revoke for a key the store does not have yet, as on a replica
// still loading its first key set, is taken, and keeps the key out of a set
// read before it, and of a later walk that serves the older row.
func TestVersions_RevokeBeforeTheKeyLoadsKeepsItOut(t *testing.T) {
	const raw = "sk-agentcc-revoked-first"
	ks := syncKeyStore()
	start := ks.beginWalk()

	if !ks.RevokeVersioned("key_k", 2) {
		t.Fatal("RevokeVersioned(key_k, 2) = false, want the revoke taken though the key is not held")
	}
	ks.loadWalk([]SyncedKey{versionedRow("key_k", raw, 1), otherRow}, start, true)
	if k := ks.Lookup(raw); k != nil {
		t.Errorf("key revoked before it loaded = %+v, want it left out", k)
	}
	if ks.Authenticate("sk-agentcc-other") == nil {
		t.Error("the other key in the set did not load")
	}

	loadVersioned(ks, versionedRow("key_k", raw, 1), otherRow)
	if k := ks.Lookup(raw); k != nil {
		t.Errorf("key revoked at 2 = %+v after a later walk serving version 1, want it left out", k)
	}
}

// B1: an update is in flight (it will commit at version 2) when a revoke
// lands; the revoke waits for the update and commits at version 3. A walk
// reads the key active at version 1 or 2. In whatever order the walk and the
// two notices reach the store, and with the update's notice lost, the key ends
// revoked.
func TestVersions_B1_RevokeDuringAnUpdateEndsRevoked(t *testing.T) {
	const raw = "sk-agentcc-b1"
	update := func(ks *KeyStore, _ walkStart) {
		keyState{name: "k", models: []string{"gpt-4o"}, providers: []string{}, metadata: map[string]string{}}.notify(ks, 2)
	}
	revoke := func(ks *KeyStore, _ walkStart) { ks.RevokeVersioned("key_k", 3) }
	for _, read := range []int64{1, 2} {
		walk := func(ks *KeyStore, start walkStart) {
			ks.loadWalk([]SyncedKey{versionedRow("key_k", raw, read, "gpt-4o"), otherRow}, start, true)
		}
		for name, order := range map[string][]func(*KeyStore, walkStart){
			"walk, update, revoke":      {walk, update, revoke},
			"walk, revoke, update":      {walk, revoke, update},
			"update, walk, revoke":      {update, walk, revoke},
			"update, revoke, walk":      {update, revoke, walk},
			"revoke, walk, update":      {revoke, walk, update},
			"revoke, update, walk":      {revoke, update, walk},
			"update lost: walk, revoke": {walk, revoke},
			"update lost: revoke, walk": {revoke, walk},
		} {
			t.Run(fmt.Sprintf("walk read version %d, %s", read, name), func(t *testing.T) {
				ks := syncKeyStore()
				loadVersioned(ks, versionedRow("key_k", raw, 1, "gpt-4o", "o1"), otherRow)
				start := ks.beginWalk()
				for _, step := range order {
					step(ks, start)
				}
				if k := ks.Authenticate(raw); k != nil {
					t.Fatalf("key authenticated as %+v, want it revoked", k)
				}
				if k := ks.Get("key_k"); k == nil || k.Status != "revoked" {
					t.Errorf("key_k = %+v, want it kept, revoked", k)
				}
			})
		}
	}
}

// B2: two updates, T1 at version 2 then T2 at version 3. With T1's notice
// lost, late or on time, the key ends at T2's fields: a metadata entry only
// T1 set is gone, since a versioned notice replaces the metadata. The walk row
// at T2's version carries T2's fields, as equal versions mean equal content,
// and loads in their place.
func TestVersions_B2_TwoUpdatesEndAtTheLater(t *testing.T) {
	const raw = "sk-agentcc-b2"
	t1 := keyState{name: "t1", models: []string{"gpt-4o"}, providers: []string{"openai"},
		metadata: map[string]string{"org_id": "org-1", "team": "search"}}
	t2 := keyState{name: "t2", models: []string{"gpt-4o-mini"}, providers: []string{},
		metadata: map[string]string{"org_id": "org-1", "env": "prod"}}
	for name, order := range map[string][]int64{
		"T1 lost":    {3},
		"T1 late":    {3, 2},
		"T1 on time": {2, 3},
	} {
		t.Run(name, func(t *testing.T) {
			ks := syncKeyStore()
			loadVersioned(ks, versionedRow("key_k", raw, 1, "gpt-4o", "o1"))
			for _, v := range order {
				if v == 2 {
					t1.notify(ks, v)
				} else {
					t2.notify(ks, v)
				}
			}
			if k := ks.Authenticate(raw); !t2.matches(k) {
				t.Fatalf("key = %+v, want T2's fields %+v", k, t2)
			}

			if n := loadVersioned(ks, t2.row(raw, 3)); n != 1 {
				t.Errorf("the row at T2's version loaded %d keys, want 1", n)
			}
			if k := ks.Authenticate(raw); !t2.matches(k) {
				t.Errorf("key_k = %+v after the row at T2's version, want T2's fields", k)
			}
		})
	}
}

// R3: a notice applied after a walk began, which read the key's older row,
// stands once the walk loads. So does one applied just before the walk
// began, when the walk reads an older row still, as from a replica behind the
// writer.
func TestVersions_R3_NoticeOutlastsAnOlderWalkRow(t *testing.T) {
	const raw = "sk-agentcc-r3"
	narrowed := keyState{name: "k", models: []string{"gpt-4o-mini"}, providers: []string{},
		metadata: map[string]string{"org_id": "org-1"}}
	for name, noticeFirst := range map[string]bool{
		"notice during the walk":      false,
		"notice just before the walk": true,
	} {
		t.Run(name, func(t *testing.T) {
			ks := syncKeyStore()
			loadVersioned(ks, versionedRow("key_k", raw, 1, "gpt-4o", "gpt-4o-mini"))
			if noticeFirst {
				narrowed.notify(ks, 2)
			}
			start := ks.beginWalk()
			if !noticeFirst {
				narrowed.notify(ks, 2)
			}
			ks.loadWalk([]SyncedKey{versionedRow("key_k", raw, 1, "gpt-4o", "gpt-4o-mini")}, start, true)

			if k := ks.Authenticate(raw); !narrowed.matches(k) {
				t.Errorf("key = %+v, want the notice's version 2, not the walk's version 1", k)
			}
		})
	}
}

// Two updates of one key, with notices at versions 2 and 3, leave the key at
// version 3's fields whichever order they are applied in, and when they are
// applied at once.
func TestVersions_ConcurrentUpdatesEndAtTheHigherVersion(t *testing.T) {
	const raw = "sk-agentcc-concurrent"
	states := map[int64]keyState{
		2: {name: "two", models: []string{"gpt-4o"}, providers: []string{}, metadata: map[string]string{"org_id": "org-1"}},
		3: {name: "three", models: []string{"o1"}, providers: []string{}, metadata: map[string]string{"org_id": "org-1"}},
	}
	fresh := func() *KeyStore {
		ks := syncKeyStore()
		loadVersioned(ks, versionedRow("key_k", raw, 1, "gpt-4o-mini"))
		return ks
	}
	for name, order := range map[string][]int64{"2 then 3": {2, 3}, "3 then 2": {3, 2}} {
		t.Run(name, func(t *testing.T) {
			ks := fresh()
			for _, v := range order {
				states[v].notify(ks, v)
			}
			if k := ks.Authenticate(raw); !states[3].matches(k) {
				t.Errorf("key = %+v, want version 3's fields", k)
			}
		})
	}
	t.Run("at once", func(t *testing.T) {
		for range 50 {
			ks := fresh()
			var wg sync.WaitGroup
			for v, s := range states {
				wg.Go(func() { s.notify(ks, v) })
			}
			wg.Wait()
			if k := ks.Authenticate(raw); !states[3].matches(k) {
				t.Fatalf("key = %+v, want version 3's fields", k)
			}
		}
	})
}

// A complete, empty pull clears control-plane keys from both indexes,
// including an entry present in only one of them, and leaves config.yaml keys
// alone. The minted key here was added well before the pull started, past the
// new-key grace, so nothing keeps it.
func TestApplyCompleteEmptyPull_ClearsBothIndexesAndKeepsConfig(t *testing.T) {
	ks := NewKeyStore(authCfg(config.AuthKeyConfig{Name: "config-key", Key: "sk-agentcc-config-key"}))
	clock := withFakeClock(ks, 5*time.Second)
	ks.SyncFromHashes([]SyncedKey{{ID: "key_a", Name: "synced-a", KeyHash: HashKey("sk-agentcc-synced-a")}})
	_, minted := ks.Create("minted", "", nil, nil, nil)
	ks.mu.Lock()
	ks.byID["key_id_only"] = &APIKey{keyUsage: &keyUsage{}, ID: "key_id_only", Status: "active", Source: "sync",
		KeyHash: HashKey("sk-agentcc-id-only")}
	ks.byHash[HashKey("sk-agentcc-hash-only")] = &APIKey{keyUsage: &keyUsage{}, ID: "key_hash_only", Status: "active",
		Source: "sync", KeyHash: HashKey("sk-agentcc-hash-only")}
	ks.mu.Unlock()
	clock.advance(time.Minute)

	removed, kept, ok := ks.ApplyCompleteEmptyPull(ks.BeginKeySyncPull())
	if !ok {
		t.Fatal("ApplyCompleteEmptyPull: the only pull was not applied")
	}
	if removed != 3 || kept != 0 {
		t.Errorf("ApplyCompleteEmptyPull() removed %d, kept %d; want 3 (synced, minted, ID-only) and 0", removed, kept)
	}

	ks.mu.RLock()
	for hash, key := range ks.byHash {
		if key.Source == "sync" {
			t.Errorf("hash index still holds synced key %s (%s)", key.ID, hash)
		}
	}
	for id, key := range ks.byID {
		if key.Source == "sync" {
			t.Errorf("ID index still holds synced key %s", id)
		}
	}
	ks.mu.RUnlock()

	for _, raw := range []string{"sk-agentcc-synced-a", minted, "sk-agentcc-hash-only"} {
		if ks.Authenticate(raw) != nil {
			t.Error("a synced key still authenticates")
		}
	}
	if k := ks.Authenticate("sk-agentcc-config-key"); k == nil || k.Source != "config" || ks.Get(k.ID) != k {
		t.Fatalf("config key = %+v, want it untouched in both indexes", k)
	}
	if n := ks.Count(); n != 1 {
		t.Errorf("Count() = %d, want only the config key", n)
	}
}

// An empty set without the complete marker keeps synced keys while one of them
// is not revoked. Revoked keys do not count: they cannot authenticate, so
// clearing them cannot lock anyone out.
func TestSyncFromHashes_EmptySetGuardIgnoresRevokedKeys(t *testing.T) {
	cfg := authCfg(config.AuthKeyConfig{Name: "config-key", Key: "sk-agentcc-config-key"})
	seed := []SyncedKey{
		{ID: "key_a", Name: "synced-a", KeyHash: HashKey("sk-agentcc-synced-a")},
		{ID: "key_b", Name: "synced-b", KeyHash: HashKey("sk-agentcc-synced-b")},
	}

	t.Run("a key not revoked keeps the set", func(t *testing.T) {
		ks := NewKeyStore(cfg)
		ks.SyncFromHashes(seed)
		ks.Revoke("key_b")

		if loaded := ks.SyncFromHashes(nil); loaded != 0 {
			t.Errorf("SyncFromHashes(nil) = %d, want 0", loaded)
		}
		if k := ks.Authenticate("sk-agentcc-synced-a"); k == nil || k.ID != "key_a" {
			t.Errorf("key_a = %+v, want it kept", k)
		}
		if k := ks.Get("key_b"); k == nil || k.Status != "revoked" {
			t.Errorf("key_b = %+v, want it kept as revoked", k)
		}
		if n := ks.Count(); n != 3 {
			t.Errorf("Count() = %d, want 3", n)
		}
	})

	t.Run("only revoked keys are cleared", func(t *testing.T) {
		ks := NewKeyStore(cfg)
		ks.SyncFromHashes(seed)
		ks.Revoke("key_a")
		ks.Revoke("key_b")

		ks.SyncFromHashes(nil)

		if ks.Get("key_a") != nil || ks.Get("key_b") != nil {
			t.Error("revoked synced keys survived an empty set")
		}
		if ks.Lookup("sk-agentcc-synced-a") != nil || ks.Lookup("sk-agentcc-synced-b") != nil {
			t.Error("revoked synced keys are still in the hash index")
		}
		if k := ks.Authenticate("sk-agentcc-config-key"); k == nil || k.Source != "config" || ks.Get(k.ID) != k {
			t.Errorf("config key = %+v, want it untouched in both indexes", k)
		}
		if n := ks.Count(); n != 1 {
			t.Errorf("Count() = %d, want only the config key", n)
		}
	})
}

// A key a walk's set leaves out stays when it was created after the walk
// began: the walk can have read its pages before the control plane stored the
// key. Any other key the set leaves out is dropped, whatever notice reached it
// after the walk began (a versioned or unversioned update, a versioned or
// bare-id revoke, an import): the control plane served the set without it, as
// once the key is revoked or deleted. A dropped key's disable stays. The next
// walk that began after the create and still leaves that key out drops it
// too.
func TestVersions_WalkDropsKeysItLeavesOutUnlessCreatedAfterItBegan(t *testing.T) {
	ks := syncKeyStore()
	loadVersioned(ks,
		versionedRow("key_old", "sk-agentcc-old", 1),
		versionedRow("key_k", "sk-agentcc-updated", 4),
		versionedRow("key_u", "sk-agentcc-unversioned", 1),
		versionedRow("key_rev", "sk-agentcc-revoked", 1),
		versionedRow("key_bare", "sk-agentcc-bare", 1),
		otherRow,
	)

	start := ks.beginWalk()
	_, created := ks.CreateVersioned(1, "created", "", nil, nil, map[string]string{"org_id": "org-1"})
	keyState{name: "k", models: []string{"gpt-4o"}, providers: []string{}, metadata: map[string]string{}}.notify(ks, 5)
	if _, ok := ks.Update("key_u", nil, nil, []string{"o1"}, nil, nil); !ok {
		t.Fatal("Update(key_u) found no key")
	}
	ks.RevokeVersioned("key_rev", 2)
	ks.Revoke("key_bare")
	if n := ks.LoadFromHashes([]SyncedKey{{ID: "key_imp", KeyHash: HashKey("sk-agentcc-imported")}}); n != 1 {
		t.Fatalf("an import of key_imp loaded %d keys, want 1", n)
	}
	ks.loadWalk([]SyncedKey{otherRow}, start, true)

	if ks.Authenticate(created) == nil {
		t.Error("key created after the walk began was dropped by it")
	}
	for _, raw := range []string{
		"sk-agentcc-old", "sk-agentcc-updated", "sk-agentcc-unversioned",
		"sk-agentcc-revoked", "sk-agentcc-bare", "sk-agentcc-imported",
	} {
		if k := ks.Lookup(raw); k != nil {
			t.Errorf("%s = %+v after a walk that leaves it out, want it dropped", k.ID, k)
		}
	}
	if kv, found := record(ks, "key_rev"); !found || !kv.disabled || kv.version != 2 {
		t.Errorf("record of key_rev = %+v (found %v), want its disable at 2 kept after the drop", kv, found)
	}
	if kv, found := record(ks, "key_k"); found {
		t.Errorf("record of key_k = %+v, want it gone with the key", kv)
	}

	loadVersioned(ks, otherRow)
	if k := ks.Lookup(created); k != nil {
		t.Errorf("created key = %+v after a walk that began after its create and left it out, want it dropped", k)
	}
	if ks.Authenticate("sk-agentcc-other") == nil {
		t.Error("the key in the set did not load")
	}
}

// The same in a legacy walk: a key its set leaves out is removed whatever
// notice reached it after the walk began, unless it was created after the
// walk began.
func TestLegacyWalkDropsKeysItLeavesOutUnlessCreatedAfterItBegan(t *testing.T) {
	ks := syncKeyStore()
	ks.SyncFromHashes([]SyncedKey{
		{ID: "key_k", KeyHash: HashKey("sk-agentcc-updated")},
		{ID: "key_u", KeyHash: HashKey("sk-agentcc-unversioned")},
		{ID: "key_rev", KeyHash: HashKey("sk-agentcc-revoked")},
		legacyOtherRow,
	})

	start := ks.beginWalk()
	_, created := ks.Create("created", "", nil, nil, nil)
	ks.UpdateVersioned("key_k", 2, nil, nil, []string{"gpt-4o"}, nil, nil)
	ks.Update("key_u", nil, nil, []string{"o1"}, nil, nil)
	ks.Revoke("key_rev")
	ks.loadWalk([]SyncedKey{legacyOtherRow}, start, false)

	if ks.Authenticate(created) == nil {
		t.Error("key created after the legacy walk began was dropped by it")
	}
	for _, raw := range []string{"sk-agentcc-updated", "sk-agentcc-unversioned", "sk-agentcc-revoked"} {
		if k := ks.Lookup(raw); k != nil {
			t.Errorf("%s = %+v after a legacy walk that leaves it out, want it dropped", k.ID, k)
		}
	}
	if ks.Authenticate("sk-agentcc-other") == nil {
		t.Error("the key in the set did not load")
	}
}

// A versioned notice applied while a walk reads its pages is ordered against
// the key's row by version alone. A versioned update for a key the store does
// not have, as on a replica loading its first key set, records a pending
// floor: the walk's row at the floor or above loads the key and clears the
// floor, and a row below it does not. For a key the store has, the row at the
// update's version loads, with the fields the notice does not carry.
func TestVersionedNoticeDuringTheWalkLetsItsRowLoad(t *testing.T) {
	const raw = "sk-agentcc-during-walk"
	for _, tc := range []struct {
		name  string
		row   int64
		loads bool
	}{
		{"row at the floor", 5, true},
		{"row above the floor", 6, true},
		{"row below the floor", 4, false},
	} {
		t.Run("key not held, "+tc.name, func(t *testing.T) {
			ks := syncKeyStore()
			start := ks.beginWalk()
			if key, ok := ks.UpdateVersioned("key_k", 5, nil, nil, []string{"gpt-4o-mini"}, nil, nil); key != nil || !ok {
				t.Fatalf("UpdateVersioned(key_k, 5) = %+v, %v; want nil, true for a key not held", key, ok)
			}
			ks.loadWalk([]SyncedKey{versionedRow("key_k", raw, tc.row, "gpt-4o-mini"), otherRow}, start, true)

			kv, found := record(ks, "key_k")
			if !tc.loads {
				if k := ks.Lookup(raw); k != nil {
					t.Fatalf("a row at %d, below the floor at 5, loaded the key as %+v", tc.row, k)
				}
				if !found || !kv.pending || kv.version != 5 {
					t.Errorf("record of key_k = %+v (found %v), want the floor at 5 kept", kv, found)
				}
				return
			}
			if k := ks.Authenticate(raw); k == nil || !slices.Equal(k.AllowedModels, []string{"gpt-4o-mini"}) {
				t.Fatalf("key = %+v, want the row at %d loaded over the floor recorded during the walk", k, tc.row)
			}
			if !found || kv.pending || kv.version != tc.row {
				t.Errorf("record of key_k = %+v (found %v), want version %d with the floor cleared", kv, found, tc.row)
			}
		})
	}

	t.Run("key held, row at the update's version", func(t *testing.T) {
		narrowed := keyState{name: "k", models: []string{"gpt-4o-mini"}, providers: []string{},
			metadata: map[string]string{"org_id": "org-1"}}
		ks := syncKeyStore()
		loadVersioned(ks, versionedRow("key_k", raw, 1, "gpt-4o", "o1"), otherRow)
		start := ks.beginWalk()
		narrowed.notify(ks, 2)
		expires := time.Now().Add(time.Hour).Truncate(time.Second)
		row := narrowed.row(raw, 2)
		row.ExpiresAt = &expires
		ks.loadWalk([]SyncedKey{row, otherRow}, start, true)

		k := ks.Authenticate(raw)
		if !narrowed.matches(k) {
			t.Fatalf("key = %+v, want the update's fields", k)
		}
		if k.ExpiresAt == nil || !k.ExpiresAt.Equal(expires) {
			t.Errorf("ExpiresAt = %v, want the row's %v: the row at the update's version loads", k.ExpiresAt, expires)
		}
	})
}

// The walk-start guard: a key the walk serves is left as the store has it,
// whatever the walk read for it, when a notice with no version reached it
// after the walk began (in a versioned walk), or any notice did (in a legacy
// one). Those are the notices the version rule cannot order against a row.
func TestWalkGuardKeepsNoticesAppliedDuringTheWalk(t *testing.T) {
	const raw = "sk-agentcc-guard"

	t.Run("bare-id revoke, versioned row above the version kept", func(t *testing.T) {
		ks := syncKeyStore()
		loadVersioned(ks, versionedRow("key_k", raw, 1, "gpt-4o"), otherRow)
		start := ks.beginWalk()
		ks.Revoke("key_k")
		ks.loadWalk([]SyncedKey{versionedRow("key_k", raw, 2, "gpt-4o"), otherRow}, start, true)

		if k := ks.Authenticate(raw); k != nil {
			t.Fatalf("key revoked during the walk authenticated as %+v", k)
		}
		if k := ks.Get("key_k"); k == nil || k.Status != "revoked" {
			t.Errorf("key_k = %+v, want it kept, revoked", k)
		}
	})

	// A versioned notice after the bare-id revoke does not lift the guard:
	// the revoke's own version is unknown, so a row above the versioned
	// notice can still be older than the revoke.
	t.Run("bare-id revoke, then a versioned update, versioned row above both", func(t *testing.T) {
		ks := syncKeyStore()
		loadVersioned(ks, versionedRow("key_k", raw, 4, "gpt-4o"), otherRow)
		start := ks.beginWalk()
		ks.Revoke("key_k")
		keyState{name: "k", models: []string{"gpt-4o"}, providers: []string{}, metadata: map[string]string{}}.notify(ks, 5)
		ks.loadWalk([]SyncedKey{versionedRow("key_k", raw, 6, "gpt-4o"), otherRow}, start, true)

		if k := ks.Authenticate(raw); k != nil {
			t.Fatalf("key revoked during the walk authenticated as %+v", k)
		}
		if k := ks.Get("key_k"); k == nil || k.Status != "revoked" {
			t.Errorf("key_k = %+v, want it kept, revoked", k)
		}
	})

	t.Run("unversioned narrowing update, versioned row at the version kept", func(t *testing.T) {
		ks := syncKeyStore()
		loadVersioned(ks, versionedRow("key_k", raw, 1, "gpt-4o", "o1"), otherRow)
		start := ks.beginWalk()
		if _, ok := ks.Update("key_k", nil, nil, []string{"gpt-4o-mini"}, nil, nil); !ok {
			t.Fatal("Update(key_k) found no key")
		}
		ks.loadWalk([]SyncedKey{versionedRow("key_k", raw, 1, "gpt-4o", "o1"), otherRow}, start, true)

		if k := ks.Authenticate(raw); k == nil || !slices.Equal(k.AllowedModels, []string{"gpt-4o-mini"}) {
			t.Errorf("key = %+v, want the update's [gpt-4o-mini] kept over the walk's row", k)
		}
	})

	t.Run("legacy walk: revoke, narrowing update and create", func(t *testing.T) {
		rows := []SyncedKey{
			{ID: "key_rev", KeyHash: HashKey("sk-agentcc-rev")},
			{ID: "key_k", KeyHash: HashKey(raw), Models: []string{"gpt-4o", "o1"}},
			legacyOtherRow,
		}
		ks := syncKeyStore()
		ks.SyncFromHashes(rows)
		start := ks.beginWalk()
		ks.Revoke("key_rev")
		ks.Update("key_k", nil, nil, []string{"gpt-4o-mini"}, nil, nil)
		_, created := ks.Create("created", "", nil, nil, nil)
		ks.loadWalk(rows, start, false)

		if k := ks.Authenticate("sk-agentcc-rev"); k != nil {
			t.Errorf("key revoked during the legacy walk authenticated as %+v", k)
		}
		if k := ks.Authenticate(raw); k == nil || !slices.Equal(k.AllowedModels, []string{"gpt-4o-mini"}) {
			t.Errorf("key_k = %+v, want the update's [gpt-4o-mini] kept over the walk's row", k)
		}
		if ks.Authenticate(created) == nil {
			t.Error("key created during the legacy walk was dropped by it")
		}
		if ks.Authenticate("sk-agentcc-other") == nil {
			t.Error("the other key in the set did not load")
		}

		// A legacy walk that begins after those notices loads its set as
		// before versions existed.
		ks.SyncFromHashes(rows)
		if ks.Authenticate("sk-agentcc-rev") == nil {
			t.Error("a later legacy walk serving key_rev active did not load it")
		}
		if k := ks.Authenticate(raw); k == nil || !slices.Equal(k.AllowedModels, []string{"gpt-4o", "o1"}) {
			t.Errorf("key_k = %+v after a later legacy walk, want its row's models", k)
		}
		if k := ks.Lookup(created); k != nil {
			t.Errorf("created key = %+v after a later legacy walk that leaves it out, want it dropped", k)
		}
	})
}

// With no versions anywhere, as from a control plane that predates them,
// everything behaves as before versions existed: every walk row loads in
// place of its key, an update merges metadata, a revoke revokes, a later walk
// that serves the revoked key active loads it again, and a key a walk leaves
// out is dropped.
func TestVersions_UnversionedRowsAndNoticesBehaveAsBefore(t *testing.T) {
	const raw = "sk-agentcc-unversioned"
	ks := syncKeyStore()
	row := func(models ...string) SyncedKey {
		return SyncedKey{ID: "key_k", KeyHash: HashKey(raw), Models: models, Metadata: map[string]string{"org_id": "org-1"}}
	}

	ks.SyncFromHashes([]SyncedKey{row("gpt-4o"), legacyOtherRow})
	if n := ks.SyncFromHashes([]SyncedKey{row("o1"), legacyOtherRow}); n != 2 {
		t.Errorf("loaded = %d, want both rows loaded again", n)
	}
	if k := ks.Authenticate(raw); k == nil || !slices.Equal(k.AllowedModels, []string{"o1"}) {
		t.Fatalf("key = %+v, want the later row's [o1]", k)
	}

	if _, ok := ks.Update("key_k", nil, nil, nil, nil, map[string]string{"env": "prod"}); !ok {
		t.Fatal("Update(key_k) found no key")
	}
	if k := ks.Get("key_k"); k.Metadata["env"] != "prod" || k.Metadata["org_id"] != "org-1" {
		t.Errorf("Metadata = %v, want env merged beside org_id", k.Metadata)
	}
	ks.SyncFromHashes([]SyncedKey{row("o1"), legacyOtherRow})
	if k := ks.Get("key_k"); !maps.Equal(k.Metadata, map[string]string{"org_id": "org-1"}) {
		t.Errorf("Metadata = %v, want the row's alone", k.Metadata)
	}

	if !ks.Revoke("key_k") {
		t.Fatal("Revoke(key_k) found no key")
	}
	if k := ks.Authenticate(raw); k != nil {
		t.Fatalf("key authenticated as %+v after an unversioned revoke", k)
	}
	ks.SyncFromHashes([]SyncedKey{row("o1"), legacyOtherRow})
	if k := ks.Authenticate(raw); k == nil {
		t.Error("an unversioned walk that serves the revoked key active did not load it, as before versions")
	}
	ks.SyncFromHashes([]SyncedKey{legacyOtherRow})
	if k := ks.Get("key_k"); k != nil {
		t.Errorf("key_k = %+v after a set that leaves it out, want it dropped", k)
	}
}

// A legacy walk after versioned changes, as from a control plane rolled back
// to one that predates versions, is authoritative for the keys it serves: its
// rows load though the store keeps higher versions, a key revoked by a
// versioned notice loads again when the set serves it active, and the
// records of the keys it serves are forgotten, so a later versioned row at
// version 1 loads. A key created after the walk began is kept (the
// walk-start guard).
func TestVersions_LegacyWalkAfterVersionedStateIsAuthoritativeForItsKeys(t *testing.T) {
	ks := syncKeyStore()
	loadVersioned(ks,
		versionedRow("key_k", "sk-agentcc-k", 5, "gpt-4o-mini"),
		versionedRow("key_rev", "sk-agentcc-rev", 3),
		otherRow,
	)
	ks.RevokeVersioned("key_rev", 4)
	start := ks.beginWalk()
	_, created := ks.CreateVersioned(1, "created", "", nil, nil, nil)

	ks.loadWalk([]SyncedKey{
		{ID: "key_k", KeyHash: HashKey("sk-agentcc-k"), Models: []string{"gpt-4o"}},
		{ID: "key_rev", KeyHash: HashKey("sk-agentcc-rev")},
		legacyOtherRow,
	}, start, false)

	if k := ks.Authenticate("sk-agentcc-k"); k == nil || !slices.Equal(k.AllowedModels, []string{"gpt-4o"}) {
		t.Errorf("key_k = %+v, want the legacy row's [gpt-4o] over version 5's", k)
	}
	if ks.Authenticate("sk-agentcc-rev") == nil {
		t.Error("a key revoked at version 4 stayed out of a legacy walk that serves it active")
	}
	if ks.Authenticate(created) == nil {
		t.Error("key created after the legacy walk began was dropped by it")
	}

	loadVersioned(ks, versionedRow("key_k", "sk-agentcc-k", 1, "o1"), otherRow)
	if k := ks.Authenticate("sk-agentcc-k"); k == nil || !slices.Equal(k.AllowedModels, []string{"o1"}) {
		t.Errorf("key_k = %+v, want a versioned row at 1 loaded once the legacy walk forgot version 5", k)
	}
}

// P4: a legacy walk forgets the version records of the keys it serves and
// keeps those of the keys it leaves out. A disable of a key it leaves out
// still refuses that key's older rows and imports, and a pending floor still
// refuses imports.
func TestLegacyWalkKeepsRecordsOfKeysItLeavesOut(t *testing.T) {
	ks := syncKeyStore()
	loadVersioned(ks,
		versionedRow("key_rev", "sk-agentcc-rev", 1),
		versionedRow("key_served", "sk-agentcc-served", 2),
		otherRow,
	)
	ks.RevokeVersioned("key_rev", 3)
	ks.RevokeVersioned("key_served", 3)
	ks.UpdateVersioned("key_floor", 4, nil, nil, []string{"o1"}, nil, nil)

	ks.SyncFromHashes([]SyncedKey{
		{ID: "key_served", KeyHash: HashKey("sk-agentcc-served")},
		legacyOtherRow,
	})

	if ks.Authenticate("sk-agentcc-served") == nil {
		t.Error("the legacy walk did not load the key it serves active")
	}
	if kv, found := record(ks, "key_served"); found {
		t.Errorf("record of key_served = %+v, want it forgotten by the walk that serves the key", kv)
	}
	if kv, found := record(ks, "key_rev"); !found || !kv.disabled || kv.version != 3 {
		t.Errorf("record of key_rev = %+v (found %v), want its disable at 3 kept", kv, found)
	}
	if kv, found := record(ks, "key_floor"); !found || !kv.pending || kv.version != 4 {
		t.Errorf("record of key_floor = %+v (found %v), want its pending floor at 4 kept", kv, found)
	}
	for _, sk := range []SyncedKey{
		{ID: "key_rev", KeyHash: HashKey("sk-agentcc-rev")},
		{ID: "key_floor", KeyHash: HashKey("sk-agentcc-floor")},
	} {
		if n := ks.LoadFromHashes([]SyncedKey{sk}); n != 0 {
			t.Errorf("an import of %s loaded %d keys, want none", sk.ID, n)
		}
	}
	loadVersioned(ks, versionedRow("key_rev", "sk-agentcc-rev", 3), otherRow)
	if k := ks.Lookup("sk-agentcc-rev"); k != nil {
		t.Errorf("key_rev = %+v after a row at its disabled version, want it left out", k)
	}
}

// An unversioned update after a versioned one, as from a control plane rolled
// back to one that predates versions, applies, merging its metadata as before
// versions existed; the version kept stays, so a versioned notice at or below
// it is still ignored. An unversioned revoke revokes.
func TestVersions_UnversionedUpdateAfterAVersionedOneApplies(t *testing.T) {
	const raw = "sk-agentcc-mixed"
	ks := syncKeyStore()
	loadVersioned(ks, versionedRow("key_k", raw, 1, "gpt-4o"), otherRow)
	keyState{name: "k", models: []string{"gpt-4o-mini"}, providers: []string{},
		metadata: map[string]string{"org_id": "org-1"}}.notify(ks, 2)

	if _, ok := ks.Update("key_k", nil, nil, []string{"o1"}, nil, map[string]string{"env": "prod"}); !ok {
		t.Fatal("Update(key_k) found no key")
	}
	k := ks.Authenticate(raw)
	if k == nil || !slices.Equal(k.AllowedModels, []string{"o1"}) ||
		!maps.Equal(k.Metadata, map[string]string{"org_id": "org-1", "env": "prod"}) {
		t.Fatalf("key = %+v, want the unversioned update applied, metadata merged", k)
	}

	keyState{name: "older", models: []string{"gpt-4o"}, providers: []string{},
		metadata: map[string]string{}}.notify(ks, 2)
	if k := ks.Get("key_k"); k == nil || !slices.Equal(k.AllowedModels, []string{"o1"}) {
		t.Errorf("key = %+v after a versioned notice at the version kept, want it as it was", k)
	}

	if !ks.Revoke("key_k") {
		t.Fatal("Revoke(key_k) found no key")
	}
	if k := ks.Authenticate(raw); k != nil {
		t.Errorf("key authenticated as %+v after an unversioned revoke", k)
	}
}

// D5: a versioned update for a key the store does not have is taken. It
// records a pending floor at its version and counts as a notice, and no
// import (unversioned) loads the key under it. A versioned walk that began
// before the update keeps the floor; one that began after it and leaves the
// key out forgets it, as the control plane no longer serves the key. An
// unversioned update for such a key is still not found, and records nothing.
func TestUpdateForUnheldKeyRecordsPendingFloor(t *testing.T) {
	const raw = "sk-agentcc-not-held"
	ks := syncKeyStore()
	loadVersioned(ks, otherRow)
	start := ks.beginWalk()

	key, ok := ks.UpdateVersioned("key_k", 5, nil, nil, []string{"gpt-4o-mini"}, nil, nil)
	if key != nil || !ok {
		t.Fatalf("UpdateVersioned(key_k, 5) = %+v, %v; want nil, true for a key not held", key, ok)
	}
	if kv, found := record(ks, "key_k"); !found || kv.version != 5 || !kv.pending || kv.disabled || kv.notice <= start.notices {
		t.Fatalf("record of key_k = %+v (found %v), want a pending floor at 5, counted as a notice", kv, found)
	}
	if n := ks.LoadFromHashes([]SyncedKey{{ID: "key_k", KeyHash: HashKey(raw)}}); n != 0 {
		t.Errorf("an import under the pending floor loaded %d keys, want none", n)
	}

	ks.loadWalk([]SyncedKey{otherRow}, start, true)
	if _, found := record(ks, "key_k"); !found {
		t.Error("a walk that began before the update forgot its floor")
	}
	loadVersioned(ks, otherRow)
	if kv, found := record(ks, "key_k"); found {
		t.Errorf("record of key_k = %+v after a walk that began after the update and left the key out, want it forgotten", kv)
	}
	if n := ks.LoadFromHashes([]SyncedKey{{ID: "key_k", KeyHash: HashKey(raw)}}); n != 1 {
		t.Errorf("an import once the floor is forgotten loaded %d keys, want 1", n)
	}

	if key, ok := ks.Update("key_absent", nil, nil, []string{"o1"}, nil, nil); key != nil || ok {
		t.Errorf("unversioned Update(key_absent) = %+v, %v; want nil, false", key, ok)
	}
	if kv, found := record(ks, "key_absent"); found {
		t.Errorf("record of key_absent = %+v after an unversioned update, want none", kv)
	}
}

// The walk row at a pending floor's version loads the key, and clears the
// floor.
func TestPendingFloorLetsEqualRowLoad(t *testing.T) {
	const raw = "sk-agentcc-floor-equal"
	ks := syncKeyStore()
	ks.UpdateVersioned("key_k", 5, nil, nil, []string{"gpt-4o-mini"}, nil, nil)

	if n := loadVersioned(ks, versionedRow("key_k", raw, 5, "gpt-4o-mini"), otherRow); n != 2 {
		t.Errorf("loaded = %d, want the row at the floor and the other row", n)
	}
	if k := ks.Authenticate(raw); k == nil || !slices.Equal(k.AllowedModels, []string{"gpt-4o-mini"}) {
		t.Fatalf("key = %+v, want the row at the floor loaded", k)
	}
	if kv, found := record(ks, "key_k"); !found || kv.pending || kv.version != 5 {
		t.Errorf("record of key_k = %+v (found %v), want version 5 with the floor cleared", kv, found)
	}
}

// A walk row below a pending floor does not load the key, and the floor
// stays; the row at the floor loads it.
func TestPendingFloorRefusesOlderRow(t *testing.T) {
	const raw = "sk-agentcc-floor-older"
	ks := syncKeyStore()
	ks.UpdateVersioned("key_k", 5, nil, nil, []string{"gpt-4o-mini"}, nil, nil)

	loadVersioned(ks, versionedRow("key_k", raw, 4, "gpt-4o", "o1"), otherRow)
	if k := ks.Lookup(raw); k != nil {
		t.Fatalf("a row below the floor loaded the key as %+v", k)
	}
	if kv, found := record(ks, "key_k"); !found || !kv.pending || kv.version != 5 {
		t.Errorf("record of key_k = %+v (found %v), want the floor at 5 kept", kv, found)
	}

	loadVersioned(ks, versionedRow("key_k", raw, 5, "gpt-4o-mini"), otherRow)
	if k := ks.Authenticate(raw); k == nil || !slices.Equal(k.AllowedModels, []string{"gpt-4o-mini"}) {
		t.Errorf("key = %+v, want the row at the floor loaded", k)
	}
}

// A revoke at a version, then the walk row at that version: the row does not
// load, as a disable refuses every row at or below its version.
func TestEqualVersionWalkRowRefusedAfterDisable(t *testing.T) {
	const raw = "sk-agentcc-equal-disabled"
	ks := syncKeyStore()
	loadVersioned(ks, versionedRow("key_k", raw, 1), otherRow)
	ks.RevokeVersioned("key_k", 2)

	loadVersioned(ks, versionedRow("key_k", raw, 2), otherRow)
	if k := ks.Authenticate(raw); k != nil {
		t.Fatalf("key disabled at 2 authenticated as %+v after the row at 2", k)
	}
	if k := ks.Get("key_k"); k == nil || k.Status != "revoked" {
		t.Errorf("key_k = %+v, want it kept, revoked", k)
	}
}

// Versions leave a config.yaml key as it was: a versioned update merges into
// it and a versioned revoke revokes it, with no version kept, and a row with
// its ID is still refused.
func TestVersions_ConfigKeysKeepNoVersion(t *testing.T) {
	ks := NewKeyStore(authCfg(config.AuthKeyConfig{Name: "config-key", Key: "sk-agentcc-config-key",
		Metadata: map[string]string{"org_id": "org-1"}}))

	if _, ok := ks.UpdateVersioned("cfg_1", 7, nil, nil, nil, nil, map[string]string{"env": "prod"}); !ok {
		t.Fatal("UpdateVersioned(cfg_1) found no key")
	}
	if k := ks.Get("cfg_1"); k.Metadata["org_id"] != "org-1" || k.Metadata["env"] != "prod" {
		t.Errorf("config key Metadata = %v, want env merged beside org_id", k.Metadata)
	}
	if !ks.RevokeVersioned("cfg_1", 8) {
		t.Fatal("RevokeVersioned(cfg_1) found no key")
	}
	if k := ks.Get("cfg_1"); k == nil || k.Status != "revoked" || k.Source != "config" {
		t.Errorf("cfg_1 = %+v, want the config key revoked", k)
	}
	if _, kept := record(ks, "cfg_1"); kept {
		t.Error("a version was kept for a config.yaml key")
	}
	if n := loadVersioned(ks, SyncedKey{ID: "cfg_1", KeyHash: HashKey("sk-agentcc-posing"), Version: 9}); n != 0 {
		t.Errorf("loaded = %d, want a row with a config key's ID refused", n)
	}
}

// S2: an empty set, versioned or not, changes no key and no record while no
// synced key is loaded: a disable recorded for a key not held stays, and keeps
// refusing the key's row at that version.
func TestEmptyWalkKeepsTombstonesEitherFlag(t *testing.T) {
	const raw = "sk-agentcc-tombstone"
	for _, versioned := range []bool{true, false} {
		t.Run(fmt.Sprintf("versioned=%v", versioned), func(t *testing.T) {
			ks := syncKeyStore()
			if !ks.RevokeVersioned("key_k", 2) {
				t.Fatal("RevokeVersioned(key_k, 2) = false, want the revoke taken")
			}

			if n := ks.loadWalk(nil, ks.beginWalk(), versioned); n != 0 {
				t.Errorf("an empty set loaded %d keys", n)
			}
			if kv, found := record(ks, "key_k"); !found || !kv.disabled || kv.version != 2 {
				t.Fatalf("record of key_k = %+v (found %v) after an empty set, want the disable at 2 kept", kv, found)
			}

			loadVersioned(ks, versionedRow("key_k", raw, 2), otherRow)
			if k := ks.Lookup(raw); k != nil {
				t.Errorf("key disabled at 2 loaded as %+v after an empty set", k)
			}
			if ks.Authenticate("sk-agentcc-other") == nil {
				t.Error("the other key did not load")
			}
		})
	}
}

// An empty set, versioned or not, changes no key and no record while synced
// keys are loaded: every key stays as it was, a revoked one included, and so do
// the version records.
func TestEmptyWalkWithSyncedKeysChangesNothing(t *testing.T) {
	for _, versioned := range []bool{true, false} {
		t.Run(fmt.Sprintf("versioned=%v", versioned), func(t *testing.T) {
			ks := syncKeyStore()
			loadVersioned(ks, versionedRow("key_k", "sk-agentcc-k", 1), otherRow)
			ks.RevokeVersioned("key_k", 2)
			ks.UpdateVersioned("key_floor", 3, nil, nil, []string{"o1"}, nil, nil)

			if n := ks.loadWalk(nil, ks.beginWalk(), versioned); n != 0 {
				t.Errorf("loaded = %d, want 0 for an empty set", n)
			}
			if n := ks.Count(); n != 2 {
				t.Errorf("Count() = %d, want both keys kept", n)
			}
			if k := ks.Get("key_k"); k == nil || k.Status != "revoked" {
				t.Errorf("key_k = %+v, want it kept and revoked", k)
			}
			if ks.Authenticate("sk-agentcc-other") == nil {
				t.Error("a kept key did not authenticate")
			}
			if kv, found := record(ks, "key_k"); !found || !kv.disabled || kv.version != 2 {
				t.Errorf("record of key_k = %+v (found %v), want the disable at 2", kv, found)
			}
			if kv, found := record(ks, "key_floor"); !found || !kv.pending || kv.version != 3 {
				t.Errorf("record of key_floor = %+v (found %v), want the pending floor at 3", kv, found)
			}
		})
	}
}

// A startup walk and a periodic walk overlap, and a revoke reaches the replica
// between their starts and their loads: as a notice for a key it has, or as
// a broadcast for a key it does not have yet (B1'). The later walk reads the
// full set or an empty one (S2). In every order of the two loads the key ends
// revoked, and a walk that begins after it still refuses the older row.
func TestOverlappingWalksWithARevokeBetweenThemEndRevoked(t *testing.T) {
	const raw = "sk-agentcc-overlap"
	full := []SyncedKey{versionedRow("key_k", raw, 1), otherRow}
	for _, held := range []bool{true, false} {
		for _, emptyPeriodic := range []bool{true, false} {
			for _, startupFirst := range []bool{true, false} {
				name := fmt.Sprintf("held=%v, empty periodic set=%v, startup loads first=%v", held, emptyPeriodic, startupFirst)
				t.Run(name, func(t *testing.T) {
					ks := syncKeyStore()
					if held {
						loadVersioned(ks, full...)
					}
					startup := ks.beginWalk()
					periodic := ks.beginWalk()
					ks.RevokeVersioned("key_k", 2)

					periodicSet := full
					if emptyPeriodic {
						periodicSet = nil
					}
					loads := []func(){
						func() { ks.loadWalk(full, startup, true) },
						func() { ks.loadWalk(periodicSet, periodic, true) },
					}
					if !startupFirst {
						slices.Reverse(loads)
					}
					for _, load := range loads {
						load()
					}
					if k := ks.Authenticate(raw); k != nil {
						t.Fatalf("key revoked between the walks authenticated as %+v", k)
					}

					loadVersioned(ks, full...)
					if k := ks.Authenticate(raw); k != nil {
						t.Errorf("key revoked at 2 authenticated as %+v after a later walk serving version 1", k)
					}
				})
			}
		}
	}
}

// Two walks overlap with no notice between their starts, as the startup walk
// and the walk after a resubscribe can. The replica missed the broadcast of a
// revoke of key_k, as in a reconnect gap: the walk that began later reads a
// set without key_k and loads first, dropping key_k (and its record) if held.
// The walk that began earlier read key_k's page before the revoke; its set,
// arriving last, does not load at all, so key_k stays out, held or not, in a
// versioned walk and in a legacy one. A walk that begins after both loads its
// set as usual.
func TestOlderWalkDoesNotLoadOverAWalkThatBeganLater(t *testing.T) {
	const raw = "sk-agentcc-older-walk"
	for _, versioned := range []bool{true, false} {
		for _, held := range []bool{true, false} {
			t.Run(fmt.Sprintf("versioned=%v, held=%v", versioned, held), func(t *testing.T) {
				rowAt := func(v int64) SyncedKey {
					if !versioned {
						return SyncedKey{ID: "key_k", KeyHash: HashKey(raw), Models: []string{"gpt-4o"}}
					}
					return versionedRow("key_k", raw, v, "gpt-4o")
				}
				other := otherRow
				if !versioned {
					other = legacyOtherRow
				}
				ks := syncKeyStore()
				read := int64(1)
				if held {
					read = 4
					ks.loadWalk([]SyncedKey{rowAt(read), other}, ks.beginWalk(), versioned)
					if ks.Authenticate(raw) == nil {
						t.Fatal("key_k did not load before the walks began")
					}
				}

				older := ks.beginWalk()
				newer := ks.beginWalk()
				if n := ks.loadWalk([]SyncedKey{other}, newer, versioned); n != 1 {
					t.Fatalf("the walk that began later loaded %d keys, want 1", n)
				}
				if n := ks.loadWalk([]SyncedKey{rowAt(read), other}, older, versioned); n != 0 {
					t.Errorf("the walk that began earlier loaded %d keys after a later one had loaded, want none", n)
				}

				if k := ks.Authenticate(raw); k != nil {
					t.Fatalf("key_k authenticated as %+v from a walk that began before the walk that left it out", k)
				}
				if ks.Authenticate("sk-agentcc-other") == nil {
					t.Error("the key both sets serve did not stay loaded")
				}

				next := SyncedKey{ID: "key_next", KeyHash: HashKey("sk-agentcc-next")}
				if versioned {
					next.Version = 1
				}
				ks.loadWalk([]SyncedKey{next, other}, ks.beginWalk(), versioned)
				if ks.Authenticate("sk-agentcc-next") == nil {
					t.Error("a walk that began after both did not load its set")
				}
			})
		}
	}
}

// Walks that load in the order they began both load, the later one last. A
// later walk whose versioned set is empty changes no key and no record, but
// counts as a walk that has loaded: the set of a walk that began before it
// does not load. (So when the revoked key was the only key the control plane
// served, and the replica did not have it, the earlier walk's set does not
// load it.) A later walk whose set is empty and not versioned leaves the
// order as it is: the earlier walk's set still loads.
func TestWalksLoadInTheOrderTheyBegan(t *testing.T) {
	const raw = "sk-agentcc-in-order"
	t.Run("loaded in the order they began", func(t *testing.T) {
		ks := syncKeyStore()
		older := ks.beginWalk()
		newer := ks.beginWalk()
		if n := ks.loadWalk([]SyncedKey{versionedRow("key_k", raw, 1), otherRow}, older, true); n != 2 {
			t.Errorf("the walk that began earlier loaded %d keys, want 2", n)
		}
		if n := ks.loadWalk([]SyncedKey{otherRow}, newer, true); n != 1 {
			t.Errorf("the walk that began later loaded %d keys, want 1", n)
		}
		if k := ks.Lookup(raw); k != nil {
			t.Errorf("key_k = %+v after the later walk left it out, want it dropped", k)
		}
		if ks.Authenticate("sk-agentcc-other") == nil {
			t.Error("the key both sets serve did not load")
		}
	})

	t.Run("later versioned set empty", func(t *testing.T) {
		ks := syncKeyStore()
		older := ks.beginWalk()
		newer := ks.beginWalk()
		if n := ks.loadWalk(nil, newer, true); n != 0 {
			t.Errorf("an empty set loaded %d keys", n)
		}
		if n := ks.loadWalk([]SyncedKey{versionedRow("key_k", raw, 1), otherRow}, older, true); n != 0 {
			t.Errorf("the walk that began earlier loaded %d keys after an empty versioned later set, want none", n)
		}
		if k := ks.Lookup(raw); k != nil {
			t.Errorf("key_k = %+v from the earlier walk's set after an empty versioned later set, want it not loaded", k)
		}

		next := versionedRow("key_next", "sk-agentcc-next", 1)
		if n := ks.loadWalk([]SyncedKey{next}, ks.beginWalk(), true); n != 1 {
			t.Errorf("a walk that began after both loaded %d keys, want 1", n)
		}
	})

	t.Run("later unversioned set empty", func(t *testing.T) {
		ks := syncKeyStore()
		older := ks.beginWalk()
		newer := ks.beginWalk()
		if n := ks.loadWalk(nil, newer, false); n != 0 {
			t.Errorf("an empty set loaded %d keys", n)
		}
		legacyK := SyncedKey{ID: "key_k", KeyHash: HashKey(raw)}
		if n := ks.loadWalk([]SyncedKey{legacyK, legacyOtherRow}, older, false); n != 2 {
			t.Errorf("the walk that began earlier loaded %d keys after an empty unversioned later set, want 2", n)
		}
		if ks.Authenticate(raw) == nil {
			t.Error("key_k did not load from the earlier walk's set")
		}
	})
}

// Walks, broadcast disables (versioned and bare), update notices and imports
// interleave, as under -race. Throughout, no key with a disable record is
// served active: a disable at a version refuses every row at or below it.
// Every row and update here is at version 2 or below and every key gets a
// disable at 3, so at the end no key authenticates.
func TestVersions_InterleavedChangesNeverServeADisabledKey(t *testing.T) {
	const keys = 8
	raw := func(i int) string { return fmt.Sprintf("sk-agentcc-interleaved-%d", i) }
	id := func(i int) string { return fmt.Sprintf("key_%d", i) }
	set := func(v int64) []SyncedKey {
		rows := make([]SyncedKey, 0, keys+1)
		for i := range keys {
			rows = append(rows, versionedRow(id(i), raw(i), v, "gpt-4o"))
		}
		return append(rows, otherRow)
	}
	imports := make([]SyncedKey, 0, keys)
	for i := range keys {
		imports = append(imports, SyncedKey{ID: id(i), KeyHash: HashKey(raw(i))})
	}
	violation := func(ks *KeyStore) string {
		ks.mu.RLock()
		defer ks.mu.RUnlock()
		for kid, kv := range ks.versions {
			if k := ks.byID[kid]; kv.disabled && k != nil && k.Status != "revoked" {
				return fmt.Sprintf("%s is disabled at %d but served active", kid, kv.version)
			}
		}
		return ""
	}

	for round := range 20 {
		ks := syncKeyStore()
		if round%2 == 0 {
			loadVersioned(ks, set(1)...)
		}
		var wg sync.WaitGroup
		done := make(chan struct{})
		found := make(chan string, 1)
		wg.Go(func() {
			for v := int64(1); v <= 2; v++ {
				start := ks.beginWalk()
				ks.loadWalk(set(v), start, true)
				loadVersioned(ks, set(v)...)
			}
		})
		wg.Go(func() {
			for i := range keys {
				ks.RevokeVersioned(id(i), 3)
				ks.Revoke(id(i))
			}
		})
		wg.Go(func() {
			for i := range keys {
				ks.UpdateVersioned(id(i), 2, nil, nil, []string{"gpt-4o-mini"}, nil, nil)
			}
		})
		wg.Go(func() {
			ks.LoadFromHashes(imports)
		})
		checked := make(chan struct{})
		go func() {
			defer close(checked)
			for {
				if v := violation(ks); v != "" {
					select {
					case found <- v:
					default:
					}
					return
				}
				select {
				case <-done:
					return
				default:
				}
			}
		}()
		wg.Wait()
		close(done)
		<-checked
		select {
		case v := <-found:
			t.Fatalf("round %d: %s", round, v)
		default:
		}
		if v := violation(ks); v != "" {
			t.Fatalf("round %d at the end: %s", round, v)
		}
		for i := range keys {
			if k := ks.Authenticate(raw(i)); k != nil {
				t.Fatalf("round %d: %s authenticated as %+v after its disable at 3", round, id(i), k)
			}
		}
	}
}

// ========== Managed Keys & Credits Tests ==========

// ---------- USDToMicros ----------

func TestUSDToMicros(t *testing.T) {
	tests := []struct {
		usd    float64
		micros int64
	}{
		{1.0, 1_000_000},
		{0.005, 5_000},
		{0.000001, 1},
		{0.0, 0},
		{100.50, 100_500_000},
	}
	for _, tc := range tests {
		got := USDToMicros(tc.usd)
		if got != tc.micros {
			t.Errorf("USDToMicros(%f) = %d, want %d", tc.usd, got, tc.micros)
		}
	}
}

// ---------- MicrosToUSD ----------

func TestMicrosToUSD(t *testing.T) {
	tests := []struct {
		micros int64
		usd    float64
	}{
		{1_000_000, 1.0},
		{5_000, 0.005},
		{1, 0.000001},
		{0, 0.0},
		{100_500_000, 100.50},
	}
	for _, tc := range tests {
		got := MicrosToUSD(tc.micros)
		if math.Abs(got-tc.usd) > 1e-9 {
			t.Errorf("MicrosToUSD(%d) = %f, want %f", tc.micros, got, tc.usd)
		}
	}
}

// ---------- APIKey.BalanceUSD ----------

func TestAPIKey_BalanceUSD(t *testing.T) {
	cfg := authCfg(config.AuthKeyConfig{
		Name:          "managed",
		Key:           "sk-agentcc-managed-balance",
		KeyType:       "managed",
		CreditBalance: 5.25,
	})
	ks := NewKeyStore(cfg)
	key := ks.Get("cfg_1")
	if key == nil {
		t.Fatal("expected key to exist")
	}
	bal := key.BalanceUSD()
	if math.Abs(bal-5.25) > 1e-9 {
		t.Errorf("expected BalanceUSD 5.25, got %f", bal)
	}
}

// ---------- APIKey.DeductMicros ----------

func TestAPIKey_DeductMicros(t *testing.T) {
	cfg := authCfg(config.AuthKeyConfig{
		Name:          "managed",
		Key:           "sk-agentcc-managed-deduct",
		KeyType:       "managed",
		CreditBalance: 10.0,
	})
	ks := NewKeyStore(cfg)
	key := ks.Get("cfg_1")
	if key == nil {
		t.Fatal("expected key to exist")
	}

	// Deduct $3.50 (3_500_000 micros).
	newBal := key.DeductMicros(3_500_000)
	if math.Abs(newBal-6.5) > 1e-9 {
		t.Errorf("expected 6.5 after deduction, got %f", newBal)
	}
	if math.Abs(key.BalanceUSD()-6.5) > 1e-9 {
		t.Errorf("expected BalanceUSD() 6.5, got %f", key.BalanceUSD())
	}
}

// ---------- APIKey.AddMicros ----------

func TestAPIKey_AddMicros(t *testing.T) {
	cfg := authCfg(config.AuthKeyConfig{
		Name:          "managed",
		Key:           "sk-agentcc-managed-add",
		KeyType:       "managed",
		CreditBalance: 2.0,
	})
	ks := NewKeyStore(cfg)
	key := ks.Get("cfg_1")
	if key == nil {
		t.Fatal("expected key to exist")
	}

	// Add $5.00 (5_000_000 micros).
	newBal := key.AddMicros(5_000_000)
	if math.Abs(newBal-7.0) > 1e-9 {
		t.Errorf("expected 7.0 after addition, got %f", newBal)
	}
	if math.Abs(key.BalanceUSD()-7.0) > 1e-9 {
		t.Errorf("expected BalanceUSD() 7.0, got %f", key.BalanceUSD())
	}
}

// ---------- APIKey SetBalanceMicros ----------

func TestAPIKey_SetBalanceMicros(t *testing.T) {
	cfg := authCfg(config.AuthKeyConfig{
		Name:          "managed",
		Key:           "sk-agentcc-managed-setbal",
		KeyType:       "managed",
		CreditBalance: 10.0,
	})
	ks := NewKeyStore(cfg)
	key := ks.Get("cfg_1")
	if key == nil {
		t.Fatal("expected key to exist")
	}

	// Set balance to $3.50 exactly.
	key.SetBalanceMicros(3_500_000)
	if math.Abs(key.BalanceUSD()-3.5) > 1e-9 {
		t.Errorf("expected 3.5 after SetBalanceMicros, got %f", key.BalanceUSD())
	}

	// Set to negative (simulating Redis reporting negative after over-deduct).
	key.SetBalanceMicros(-1_000_000)
	if math.Abs(key.BalanceUSD()-(-1.0)) > 1e-9 {
		t.Errorf("expected -1.0 after SetBalanceMicros, got %f", key.BalanceUSD())
	}
}

// ---------- APIKey concurrent deductions ----------

func TestAPIKey_ConcurrentDeductions(t *testing.T) {
	cfg := authCfg(config.AuthKeyConfig{
		Name:          "managed",
		Key:           "sk-agentcc-managed-concurrent",
		KeyType:       "managed",
		CreditBalance: 1.0, // 1_000_000 micros
	})
	ks := NewKeyStore(cfg)
	key := ks.Get("cfg_1")
	if key == nil {
		t.Fatal("expected key to exist")
	}

	// 100 goroutines each deducting 1 micro.
	var wg sync.WaitGroup
	for i := 0; i < 100; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			key.DeductMicros(1)
		}()
	}
	wg.Wait()

	// Initial = 1_000_000, deducted = 100, remaining = 999_900.
	expectedMicros := int64(1_000_000 - 100)
	expectedUSD := MicrosToUSD(expectedMicros)
	bal := key.BalanceUSD()
	if math.Abs(bal-expectedUSD) > 1e-9 {
		t.Errorf("expected balance %f after 100 concurrent deductions, got %f", expectedUSD, bal)
	}
}

// ---------- KeyStore.AddCredits ----------

func TestKeyStore_AddCredits(t *testing.T) {
	cfg := authCfg(config.AuthKeyConfig{
		Name:          "managed",
		Key:           "sk-agentcc-managed-addcredits",
		KeyType:       "managed",
		CreditBalance: 5.0,
	})
	ks := NewKeyStore(cfg)
	key := ks.Get("cfg_1")
	if key == nil {
		t.Fatal("expected key to exist")
	}

	newBal, ok := ks.AddCredits(key.ID, 3.0)
	if !ok {
		t.Fatal("expected AddCredits to return true for managed key")
	}
	if math.Abs(newBal-8.0) > 1e-9 {
		t.Errorf("expected new balance 8.0, got %f", newBal)
	}
	if math.Abs(key.BalanceUSD()-8.0) > 1e-9 {
		t.Errorf("expected BalanceUSD() 8.0, got %f", key.BalanceUSD())
	}
}

func TestKeyStore_AddCredits_ByokKey(t *testing.T) {
	cfg := authCfg(config.AuthKeyConfig{
		Name:    "byok",
		Key:     "sk-agentcc-byok-addcredits",
		KeyType: "byok",
	})
	ks := NewKeyStore(cfg)
	key := ks.Get("cfg_1")
	if key == nil {
		t.Fatal("expected key to exist")
	}

	_, ok := ks.AddCredits(key.ID, 10.0)
	if ok {
		t.Error("expected AddCredits to return false for BYOK key")
	}
}

func TestKeyStore_AddCredits_NotFound(t *testing.T) {
	ks := NewKeyStore(authCfg())

	_, ok := ks.AddCredits("nonexistent", 10.0)
	if ok {
		t.Error("expected AddCredits to return false for non-existent key")
	}
}

// ---------- APIKey.IsManaged ----------

func TestAPIKey_IsManaged(t *testing.T) {
	cfg := authCfg(
		config.AuthKeyConfig{
			Name:          "managed",
			Key:           "sk-agentcc-managed-ismanaged",
			KeyType:       "managed",
			CreditBalance: 1.0,
		},
		config.AuthKeyConfig{
			Name:    "byok",
			Key:     "sk-agentcc-byok-ismanaged",
			KeyType: "byok",
		},
	)
	ks := NewKeyStore(cfg)

	managed := ks.Get("cfg_1")
	byok := ks.Get("cfg_2")
	if managed == nil || byok == nil {
		t.Fatal("expected both keys to exist")
	}

	if !managed.IsManaged() {
		t.Error("expected managed key to return true for IsManaged()")
	}
	if byok.IsManaged() {
		t.Error("expected byok key to return false for IsManaged()")
	}
}

func TestAPIKey_ZeroValueUsageReadsAsZero(t *testing.T) {
	var k APIKey
	if got := k.BalanceMicros(); got != 0 {
		t.Errorf("BalanceMicros() = %d, want 0", got)
	}
	if got := k.BalanceUSD(); got != 0 {
		t.Errorf("BalanceUSD() = %v, want 0", got)
	}
	if got := k.GetLastUsedAt(); got != nil {
		t.Errorf("GetLastUsedAt() = %v, want nil", got)
	}
}
