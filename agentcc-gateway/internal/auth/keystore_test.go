package auth

import (
	"bytes"
	"encoding/json"
	"errors"
	"log/slog"
	"math"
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

	key, rawKey := ks.Create("revoked", "alice", nil, nil, nil, "off")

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
		map[string]string{"env": "prod"}, "off")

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
	key, _ := ks.Create("revokeMe", "owner", nil, nil, nil, "off")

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
	key, _ := ks.Create("original", "alice", nil, nil, nil, "off")

	newName := "updated"
	newOwner := "bob"
	newModels := []string{"gpt-4", "claude-3"}

	updated, err := ks.Update(key.ID, &newName, &newOwner, newModels, nil, map[string]string{"service": "infra"}, "reject")
	if err != nil {
		t.Fatalf("Update: %v", err)
	}
	if updated.MetadataEnforcement != "reject" {
		t.Errorf("expected metadata_enforcement reject, got %s", updated.MetadataEnforcement)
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
	if updated.Metadata["service"] != "infra" {
		t.Errorf("expected metadata service=infra, got %s", updated.Metadata["service"])
	}
	if !updated.UpdatedAt.After(key.CreatedAt) || updated.UpdatedAt.Equal(key.CreatedAt) {
		// UpdatedAt should be at or after CreatedAt (they may be equal at nanosecond level)
	}
}

func TestUpdate_NotFound(t *testing.T) {
	ks := NewKeyStore(authCfg())
	name := "x"
	_, err := ks.Update("nonexistent", &name, nil, nil, nil, nil)
	if !errors.Is(err, ErrKeyNotFound) {
		t.Errorf("expected ErrKeyNotFound for unknown ID, got %v", err)
	}
}

func TestUpdate_RefusesToRebindOrgID(t *testing.T) {
	ks := NewKeyStore(authCfg())
	key, _ := ks.Create("org-a-key", "alice", nil, nil, map[string]string{"org_id": "org-a"})
	name := "renamed"

	_, err := ks.Update(key.ID, &name, nil, nil, nil, map[string]string{"org_id": "org-b", "env": "prod"})

	var reserved *ReservedMetadataError
	if !errors.As(err, &reserved) || len(reserved.Keys) != 1 || reserved.Keys[0] != "org_id" {
		t.Fatalf("expected a ReservedMetadataError naming org_id, got %v", err)
	}
	got := ks.Get(key.ID)
	if got.Metadata["org_id"] != "org-a" {
		t.Errorf("org_id = %q, want org-a", got.Metadata["org_id"])
	}
	if got.Name != "org-a-key" || got.Metadata["env"] != "" {
		t.Errorf("a refused update must change nothing: name=%q metadata=%v", got.Name, got.Metadata)
	}
}

func TestUpdate_RefusesToAddReservedMetadata(t *testing.T) {
	ks := NewKeyStore(authCfg())
	key, _ := ks.Create("plain", "alice", nil, nil, map[string]string{"org_id": "org-a"})

	_, err := ks.Update(key.ID, nil, nil, nil, nil, map[string]string{
		"type": "internal", "access_groups": "internal", "role": "admin",
		"key_type": "managed", "allow_policy_override": "true",
	})

	var reserved *ReservedMetadataError
	if !errors.As(err, &reserved) {
		t.Fatalf("expected a ReservedMetadataError, got %v", err)
	}
	want := "access_groups,allow_policy_override,key_type,role,type"
	if got := strings.Join(reserved.Keys, ","); got != want {
		t.Errorf("reserved keys = %s, want %s", got, want)
	}
	if !strings.Contains(err.Error(), "access_groups, allow_policy_override") {
		t.Errorf("error should name the keys: %v", err)
	}
	if len(ks.Get(key.ID).Metadata) != 1 {
		t.Errorf("metadata changed: %v", ks.Get(key.ID).Metadata)
	}
}

// In-flight requests hold key.Metadata and range over it without the store's
// lock. Update must give the key a new map rather than write into that one: a
// write into a map being ranged over is a fatal runtime error, not a panic.
func TestUpdate_NeverWritesIntoTheMetadataMapReadersHold(t *testing.T) {
	ks := NewKeyStore(authCfg())
	key, _ := ks.Create("org-a-key", "alice", nil, nil, map[string]string{"org_id": "org-a", "env": "dev"})
	held := ks.Get(key.ID).Metadata

	updated, err := ks.Update(key.ID, nil, nil, nil, nil, map[string]string{"org_id": "org-a", "env": "prod", "service": "infra"})
	if err != nil {
		t.Fatalf("Update: %v", err)
	}

	if len(held) != 2 || held["env"] != "dev" || held["service"] != "" {
		t.Errorf("Update wrote into the map a reader holds: %v", held)
	}
	if updated.Metadata["env"] != "prod" || updated.Metadata["service"] != "infra" || updated.Metadata["org_id"] != "org-a" {
		t.Errorf("updated metadata = %v", updated.Metadata)
	}
}

func TestUpdate_AcceptsTheKeysOwnOrgID(t *testing.T) {
	ks := NewKeyStore(authCfg())
	key, _ := ks.Create("org-a-key", "alice", nil, nil, map[string]string{"org_id": "org-a"})

	updated, err := ks.Update(key.ID, nil, nil, nil, nil, map[string]string{"org_id": "org-a", "service": "infra"})

	if err != nil {
		t.Fatalf("Update: %v", err)
	}
	if updated.Metadata["org_id"] != "org-a" || updated.Metadata["service"] != "infra" {
		t.Errorf("metadata = %v", updated.Metadata)
	}
}

// Revoke and Authenticate run concurrently in production (Redis pub/sub
// revocations); run under -race.
func TestAuthenticate_DoesNotRaceRevoke(t *testing.T) {
	ks := NewKeyStore(authCfg(config.AuthKeyConfig{Name: "k", Key: "raw-key-race"}))
	key := ks.Lookup("raw-key-race")
	var wg sync.WaitGroup
	wg.Add(2)
	go func() {
		defer wg.Done()
		for i := 0; i < 500; i++ {
			ks.Authenticate("raw-key-race")
		}
	}()
	go func() {
		defer wg.Done()
		for i := 0; i < 500; i++ {
			ks.Revoke(key.ID)
		}
	}()
	wg.Wait()
	if ks.Authenticate("raw-key-race") != nil {
		t.Error("a revoked key still authenticates")
	}
}

// ---------- List ----------

func TestList(t *testing.T) {
	ks := NewKeyStore(authCfg())
	ks.Create("a", "o1", nil, nil, nil, "off")
	ks.Create("b", "o2", nil, nil, nil, "off")
	ks.Create("c", "o3", nil, nil, nil, "off")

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
			key, _ := ks.Create("k", "", nil, nil, nil, "off")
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

	created, raw := ks.Create("new", "", nil, nil, nil, "off")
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

func TestSyncFromHashes_ReusesIDShadowedByDuplicateHash(t *testing.T) {
	ks := syncKeyStore()
	oldHash, newHash := HashKey("old-synthetic"), HashKey("new-synthetic")
	ks.SyncFromHashes([]SyncedKey{{ID: "id1", KeyHash: oldHash}, {ID: "id2", KeyHash: oldHash}})
	if winner := ks.Lookup("old-synthetic"); winner == nil || winner.ID != "id2" || winner != ks.Get("id2") {
		t.Fatal("the last entry must win the duplicate hash in the first snapshot")
	}

	if n := ks.SyncFromHashes([]SyncedKey{{ID: "id1", KeyHash: newHash}}); n != 1 {
		t.Errorf("replacement snapshot loaded %d keys, want 1", n)
	}
	if k := ks.Get("id1"); k == nil || k.KeyHash != newHash || k != ks.Authenticate("new-synthetic") {
		t.Error("the reused ID and the new hash must resolve to the same replacement key")
	}
	if ks.Lookup("old-synthetic") != nil || ks.Get("id2") != nil || ks.Count() != 1 {
		t.Error("the replacement snapshot retained the old hash or an obsolete ID")
	}
}

func TestSyncFromHashes_EmptyInputPreservesIndexes(t *testing.T) {
	var logs bytes.Buffer
	previousLogger := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(&logs, nil)))
	t.Cleanup(func() { slog.SetDefault(previousLogger) })
	const warning = "key sync: non-authoritative empty list; keeping unlisted keys"
	ks := syncKeyStore()
	if n := ks.SyncFromHashes(nil); n != 0 || len(ks.byHash) != 0 || len(ks.byID) != 0 {
		t.Fatal("empty input must leave an empty store unchanged")
	}
	if logs.Len() != 0 {
		t.Fatal("empty store must not emit a sync warning")
	}

	const id = "sync-id"
	const raw = "synthetic-original"
	ks.SyncFromHashes([]SyncedKey{{ID: id, KeyHash: HashKey(raw)}})
	original := ks.Get(id)
	if original == nil || original.Source != "sync" {
		t.Fatal("missing original synced key")
	}
	if n := ks.SyncFromHashes(nil); n != 0 || ks.Get(id) != original || ks.Lookup(raw) != original {
		t.Fatal("empty input must preserve an ordinary synced key in both indexes")
	}
	if strings.Count(logs.String(), warning) != 1 || !strings.Contains(logs.String(), `"level":"WARN"`) {
		t.Fatal("ordinary synced key must produce one warning on empty input")
	}
	logs.Reset()

	// Model an old sync entry left only in the ID index.
	delete(ks.byHash, original.KeyHash)
	if n := ks.SyncFromHashes([]SyncedKey{}); n != 0 || ks.Get(id) != original || len(ks.byHash) != 0 {
		t.Fatal("empty input must neither remove the ID-only object nor recreate its hash entry")
	}
	if strings.Count(logs.String(), warning) != 1 || !strings.Contains(logs.String(), `"level":"WARN"`) {
		t.Fatal("ID-only synced key must produce one warning on empty input")
	}

	const replacement = "synthetic-replacement"
	if n := ks.SyncFromHashes([]SyncedKey{{ID: id, KeyHash: HashKey(replacement)}}); n != 1 {
		t.Fatalf("nonempty sync loaded %d keys, want 1", n)
	}
	if k := ks.Get(id); k == nil || k == original || k != ks.Lookup(replacement) || ks.Lookup(raw) != nil {
		t.Fatal("nonempty sync must replace the orphan and index the new key")
	}
}

func TestLoadFromHashes_PreservesUnrelatedSyncedKey(t *testing.T) {
	ks := syncKeyStore()
	ks.SyncFromHashes([]SyncedKey{{ID: "first", KeyHash: HashKey("first-synthetic")}})
	if n := ks.LoadFromHashes([]SyncedKey{{ID: "second", KeyHash: HashKey("second-synthetic")}}); n != 1 {
		t.Fatalf("additive load added %d keys, want 1", n)
	}
	for _, id := range []string{"first", "second"} {
		if k := ks.Get(id); k == nil || k.ID != id || k != ks.Authenticate(id+"-synthetic") {
			t.Errorf("both indexes must still resolve %q after additive load", id)
		}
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
				{ID: "hash-alias", Name: "same hash", KeyHash: HashKey("sk-agentcc-config-key")},
				{ID: "key_9", Name: "fine", KeyHash: HashKey("sk-agentcc-fine")},
				{ID: "key_9", Name: "dup-in-set", KeyHash: HashKey("sk-agentcc-dup")},
			})

			if loaded != 1 {
				t.Errorf("loaded = %d, want 1", loaded)
			}
			if k := ks.Get("cfg_1"); k == nil || k.Name != "config-key" || k != ks.Authenticate("sk-agentcc-config-key") {
				t.Errorf("cfg_1 = %+v, want the config key by both ID and hash", k)
			}
			if ks.Get("hash-alias") != nil {
				t.Error("a synced alias was installed for a config hash")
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

// Two configured keys with the same raw value get two IDs but share one hash,
// so only the last one is in the hash index. A sync must keep both IDs
// resolvable as config keys and keep both reserved against synced keys.
func TestSyncFromHashes_KeepsConfigKeyOnlyInByID(t *testing.T) {
	const shared = "sk-agentcc-shared-config"
	ks := NewKeyStore(authCfg(
		config.AuthKeyConfig{Name: "config-first", Key: shared},
		config.AuthKeyConfig{Name: "config-second", Key: shared},
	))
	const firstID, secondID = "cfg_1", "cfg_2"

	for _, id := range []string{firstID, secondID} {
		if k := ks.Get(id); k == nil || k.Source != "config" {
			t.Fatalf("before sync, Get(%q) = %+v, want the config key", id, k)
		}
	}
	if k := ks.Authenticate(shared); k == nil || k.ID != secondID {
		t.Fatalf("shared raw key authenticated as %+v, want %s (the last one wins the hash)", k, secondID)
	}

	if n := ks.SyncFromHashes([]SyncedKey{{ID: "sync-a", Name: "synced", KeyHash: HashKey("sk-agentcc-sync-a")}}); n != 1 {
		t.Fatalf("first sync loaded %d keys, want 1", n)
	}
	for _, id := range []string{firstID, secondID} {
		if k := ks.Get(id); k == nil || k.Source != "config" {
			t.Errorf("after sync, Get(%q) = %+v, want the config key", id, k)
		}
	}
	if ks.Get("sync-a") == nil {
		t.Error("the synced key was not loaded")
	}
	if ks.Count() != 3 {
		t.Errorf("Count() = %d, want 3 (both config IDs and the synced key)", ks.Count())
	}

	// The first config ID is still taken, so a synced key that reuses it with a
	// different hash is skipped and the config key stays in place.
	n := ks.SyncFromHashes([]SyncedKey{
		{ID: "sync-a", Name: "synced", KeyHash: HashKey("sk-agentcc-sync-a")},
		{ID: firstID, Name: "clashing", KeyHash: HashKey("sk-agentcc-clashing")},
	})
	if n != 1 {
		t.Errorf("second sync loaded %d keys, want 1 (the clashing key skipped)", n)
	}
	if k := ks.Get(firstID); k == nil || k.Source != "config" || k.Name != "config-first" {
		t.Errorf("Get(%q) = %+v, want the first config key", firstID, k)
	}
	if ks.Authenticate("sk-agentcc-clashing") != nil {
		t.Error("a synced key reusing a config ID was loaded")
	}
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
	ks.byID["key_id_only"] = &APIKey{ID: "key_id_only", Status: "active", Source: "sync",
		KeyHash: HashKey("sk-agentcc-id-only")}
	ks.byHash[HashKey("sk-agentcc-hash-only")] = &APIKey{ID: "key_hash_only", Status: "active",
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

func TestAuthoringKeySyncPreservesIdentityAcrossRestart(t *testing.T) {
	raw := "sk-authoring-restart-test"
	sk := fromWire(t, `{"id":"harness_authoring_test","key_hash":"`+HashKey(raw)+`","key_type":"internal","models":["gemini-3.7-flash"],"expires_at":"2030-01-01T00:00:00Z"}`)
	for _, sync := range []bool{false, true} {
		store := NewKeyStore(config.AuthConfig{})
		if sync {
			store.SyncFromHashes([]SyncedKey{sk})
		} else {
			store.LoadFromHashes([]SyncedKey{sk})
		}
		key := store.Authenticate(raw)
		if key == nil || key.KeyType != "internal" || key.ID != sk.ID || key.ExpiresAt == nil {
			t.Fatal("restart changed authoring identity")
		}
		if id := store.Identity(key); !id.Internal || id.FromConfig {
			t.Fatalf("identity = %+v, want an internal key that is not from the config", id)
		}
	}
}
