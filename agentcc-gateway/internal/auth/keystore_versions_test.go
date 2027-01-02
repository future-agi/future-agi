package auth

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func versionedKey(id, name string, version int64) SyncedKey {
	return SyncedKey{ID: id, KeyHash: HashKey("raw-" + id), Name: name, Version: version}
}

func strPtr(s string) *string { return &s }

func heldName(t *testing.T, ks *KeyStore, id string) string {
	t.Helper()
	key := ks.Get(id)
	if key == nil {
		t.Fatalf("key %s is not held", id)
	}
	return ks.Snapshot(key).Name
}

// Updates that arrive out of order: the newest one wins whatever order they
// come in, and an update at a version the store already has changes nothing.
func TestUpdateVersioned_AppliesOnlyANewerVersion(t *testing.T) {
	ks := NewKeyStore(config.AuthConfig{})
	ks.syncFromList([]SyncedKey{versionedKey("k1", "v1", 1)}, time.Now())

	if _, err := ks.UpdateVersioned("k1", 3, strPtr("v3"), nil, nil, nil, nil); err != nil {
		t.Fatalf("update at 3: %v", err)
	}
	if _, err := ks.UpdateVersioned("k1", 2, strPtr("v2"), nil, nil, nil, nil); err != nil {
		t.Fatalf("late update at 2: %v", err)
	}
	if got := heldName(t, ks, "k1"); got != "v3" {
		t.Fatalf("after a late update at 2 the name is %q, want v3", got)
	}
	if _, err := ks.UpdateVersioned("k1", 3, strPtr("again"), nil, nil, nil, nil); err != nil {
		t.Fatalf("repeated update at 3: %v", err)
	}
	if got := heldName(t, ks, "k1"); got != "v3" {
		t.Fatalf("a repeated update at 3 changed the name to %q", got)
	}
	if _, err := ks.UpdateVersioned("k1", 4, strPtr("v4"), nil, nil, nil, nil); err != nil {
		t.Fatalf("update at 4: %v", err)
	}
	if got := heldName(t, ks, "k1"); got != "v4" {
		t.Fatalf("after an update at 4 the name is %q, want v4", got)
	}
}

// A control plane that predates versions sends updates with none: they apply
// as before, whatever version the store holds.
func TestUpdateVersioned_UnversionedAlwaysApplies(t *testing.T) {
	ks := NewKeyStore(config.AuthConfig{})
	ks.syncFromList([]SyncedKey{versionedKey("k1", "v5", 5)}, time.Now())

	if _, err := ks.UpdateVersioned("k1", 0, strPtr("plain"), nil, nil, nil, nil); err != nil {
		t.Fatalf("unversioned update: %v", err)
	}
	if got := heldName(t, ks, "k1"); got != "plain" {
		t.Fatalf("an unversioned update left the name %q", got)
	}
	if _, err := ks.Update("k1", strPtr("update"), nil, nil, nil, nil); err != nil {
		t.Fatalf("Update: %v", err)
	}
	if got := heldName(t, ks, "k1"); got != "update" {
		t.Fatalf("Update left the name %q", got)
	}
}

// A versioned update keeps the reserved-metadata guard and the missing-key
// answer of Update.
func TestUpdateVersioned_KeepsUpdateGuards(t *testing.T) {
	ks := NewKeyStore(config.AuthConfig{})
	key := versionedKey("k1", "v1", 1)
	key.Metadata = map[string]string{"org_id": "org-a"}
	ks.syncFromList([]SyncedKey{key}, time.Now())

	if _, err := ks.UpdateVersioned("k1", 2, nil, nil, nil, nil, map[string]string{"org_id": "org-b"}); err == nil {
		t.Fatal("a versioned update moved the key to another org")
	}
	if _, err := ks.UpdateVersioned("missing", 2, strPtr("x"), nil, nil, nil, nil); err != ErrKeyNotFound {
		t.Fatalf("update of a key not held: err = %v, want ErrKeyNotFound", err)
	}
	// The refused update recorded no version: the same change, fixed, applies.
	if _, err := ks.UpdateVersioned("k1", 2, strPtr("v2"), nil, nil, nil, map[string]string{"org_id": "org-a"}); err != nil {
		t.Fatalf("update at 2 after a refused one: %v", err)
	}
	if got := heldName(t, ks, "k1"); got != "v2" {
		t.Fatalf("name = %q, want v2", got)
	}
}

// A key list read before an update the store already has does not undo it;
// a row at the version held loads (it carries fields an update does not),
// and so does a newer one.
func TestSyncFromList_RowOlderThanTheHeldVersionKeepsTheKey(t *testing.T) {
	ks := NewKeyStore(config.AuthConfig{})
	ks.syncFromList([]SyncedKey{versionedKey("k1", "v1", 1), versionedKey("k2", "other", 1)}, time.Now())
	if _, err := ks.UpdateVersioned("k1", 3, strPtr("v3"), nil, nil, nil, nil); err != nil {
		t.Fatalf("update at 3: %v", err)
	}

	ks.syncFromList([]SyncedKey{versionedKey("k1", "stale", 2), versionedKey("k2", "other", 1)}, time.Now())
	if got := heldName(t, ks, "k1"); got != "v3" {
		t.Fatalf("a list row at 2 replaced the key held at 3: name %q", got)
	}
	if ks.Authenticate("raw-k1") == nil {
		t.Fatal("the key kept through an older row no longer authenticates")
	}

	equal := versionedKey("k1", "v3", 3)
	equal.Metadata = map[string]string{"team_label": "from-the-list"}
	ks.syncFromList([]SyncedKey{equal, versionedKey("k2", "other", 1)}, time.Now())
	if got := ks.MetadataOf(ks.Get("k1"))["team_label"]; got != "from-the-list" {
		t.Fatalf("a list row at the held version did not load: team_label %q", got)
	}

	ks.syncFromList([]SyncedKey{versionedKey("k1", "v4", 4), versionedKey("k2", "other", 1)}, time.Now())
	if got := heldName(t, ks, "k1"); got != "v4" {
		t.Fatalf("a list row at 4 did not load: name %q", got)
	}
	if _, err := ks.UpdateVersioned("k1", 4, strPtr("late"), nil, nil, nil, nil); err != nil {
		t.Fatalf("late update at 4: %v", err)
	}
	if got := heldName(t, ks, "k1"); got != "v4" {
		t.Fatalf("an update at the version a list row loaded changed the name to %q", got)
	}
}

// A key created here with an expiry takes the expiry its versioned row lists:
// a later one or none lets it live on, and it stops at a passed one.
func TestSyncFromList_VersionedRowChangesTheExpiryCreateSet(t *testing.T) {
	ks := NewKeyStore(config.AuthConfig{})
	set := time.Now().Add(time.Hour)
	created, raw := ks.CreateExpiring("k", "", nil, nil, map[string]string{"org_id": "o", "user_id": "u"}, "off", &set)
	if created == nil {
		t.Fatal("the key was not created")
	}
	sync := func(version int64, expiresAt *time.Time) *APIKey {
		t.Helper()
		ks.syncFromList([]SyncedKey{{ID: created.ID, KeyHash: HashKey(raw), Name: "k", Version: version, ExpiresAt: expiresAt}}, time.Now())
		key := ks.Snapshot(ks.Get(created.ID))
		if key == nil {
			t.Fatalf("version %d: the key is not held", version)
		}
		return key
	}

	later := set.Add(24 * time.Hour)
	if key := sync(2, &later); key.ExpiresAt == nil || !key.ExpiresAt.Equal(later) {
		t.Fatalf("listed with a later expiry: ExpiresAt %v, want %v", key.ExpiresAt, later)
	}
	if key := sync(3, nil); key.ExpiresAt != nil {
		t.Fatalf("listed with the expiry removed: ExpiresAt %v, want none", key.ExpiresAt)
	}

	if ks.Authenticate(raw) == nil {
		t.Fatal("the key does not work with no expiry")
	}

	// IsExpired reads the real clock, so an expiry already past stands for
	// one that has run out.
	past := time.Now().Add(-time.Second)
	sync(4, &past)
	if ks.Authenticate(raw) != nil {
		t.Fatal("the key still works after its expiry")
	}
}

// A revoked key stays revoked through any later list that still lists it,
// whatever version the row carries.
func TestSyncFromList_RevokedKeyStaysRevokedAtAnyVersion(t *testing.T) {
	ks := NewKeyStore(config.AuthConfig{})
	ks.syncFromList([]SyncedKey{versionedKey("k1", "v1", 1)}, time.Now())
	if !ks.Revoke("k1") {
		t.Fatal("revoke of a held key failed")
	}
	ks.syncFromList([]SyncedKey{versionedKey("k1", "v9", 9)}, time.Now())
	if ks.Authenticate("raw-k1") != nil {
		t.Fatal("a list row read before the revoke made the key active again")
	}
}

// A key list leaves out a key: the key and its version go, and the key, when
// listed again, loads at whatever version it comes back with.
func TestSyncFromList_UnlistedKeyDropsItsVersion(t *testing.T) {
	ks := NewKeyStore(config.AuthConfig{})
	ks.syncFromList([]SyncedKey{versionedKey("k1", "v5", 5), versionedKey("k2", "other", 1)}, time.Now())
	ks.syncFromList([]SyncedKey{versionedKey("k2", "other", 1)}, time.Now())
	if ks.Get("k1") != nil {
		t.Fatal("a key the list left out is still held")
	}
	ks.mu.RLock()
	_, kept := ks.versions["k1"]
	ks.mu.RUnlock()
	if kept {
		t.Fatal("a key the store no longer holds kept its version")
	}
}

// The expiry of a key created here can be changed afterwards: a versioned row
// carries what the control plane stores, so a later expiry, or none, applies.
func TestSyncFromList_VersionedRowSetsTheExpiryOfACreatedKey(t *testing.T) {
	ks := NewKeyStore(config.AuthConfig{})
	created := time.Now().Add(time.Hour).UTC().Truncate(time.Second)
	key, raw := ks.CreateExpiring("k", "", nil, nil, nil, "off", &created)
	row := func(version int64, expires *time.Time) SyncedKey {
		return SyncedKey{ID: key.ID, KeyHash: HashKey(raw), Name: "k", Version: version, ExpiresAt: expires}
	}
	held := func() *time.Time { return ks.Snapshot(ks.Get(key.ID)).ExpiresAt }

	ks.syncFromList([]SyncedKey{row(1, &created)}, time.Now())
	if got := held(); got == nil || !got.Equal(created) {
		t.Fatalf("after the first list ExpiresAt = %v, want %v", got, created)
	}
	later := created.Add(24 * time.Hour)
	ks.syncFromList([]SyncedKey{row(2, &later)}, time.Now())
	if got := held(); got == nil || !got.Equal(later) {
		t.Fatalf("after a later expiry was saved ExpiresAt = %v, want %v", got, later)
	}
	ks.syncFromList([]SyncedKey{row(3, nil)}, time.Now())
	if got := held(); got != nil {
		t.Fatalf("after the expiry was removed ExpiresAt = %v, want none", got)
	}
	past := time.Now().Add(-time.Minute)
	ks.syncFromList([]SyncedKey{row(4, &past)}, time.Now())
	if ks.Authenticate(raw) != nil {
		t.Fatal("a key whose saved expiry has passed still authenticates")
	}
}

// expires_at and ttl_seconds are free names for a customer's own tags: only on
// an ephemeral key (ephemeral=true) do they set its expiry.
func TestCreate_TagsNamedLikeAnExpirySetNone(t *testing.T) {
	for name, metadata := range map[string]map[string]string{
		"ttl_seconds":     {"ttl_seconds": "3600"},
		"expires_at":      {"expires_at": time.Now().Add(time.Hour).UTC().Format(time.RFC3339)},
		"expires_at past": {"expires_at": "2020-01-01T00:00:00Z"},
		"ephemeral=false": {"ttl_seconds": "3600", "ephemeral": "false"},
	} {
		t.Run(name, func(t *testing.T) {
			ks := NewKeyStore(config.AuthConfig{})
			key, raw := ks.Create("k", "", nil, nil, metadata)
			if key.ExpiresAt != nil || key.Source != "sync" {
				t.Fatalf("created with ExpiresAt = %v, Source = %q, want none and sync", key.ExpiresAt, key.Source)
			}
			if ks.Authenticate(raw) == nil {
				t.Fatal("the new key does not authenticate")
			}
			for _, version := range []int64{0, 1} {
				ks.syncFromList([]SyncedKey{{ID: key.ID, KeyHash: HashKey(raw), Name: "k", Version: version, Metadata: metadata}}, time.Now())
				if got := ks.Snapshot(ks.Get(key.ID)).ExpiresAt; got != nil {
					t.Fatalf("after a list row at version %d ExpiresAt = %v, want none", version, got)
				}
			}
		})
	}
}

// Such a tag does not hold a real expiry in place either: once a person
// removes the key's expiry, a versioned row ends it here too.
func TestSyncFromList_VersionedRowRemovesTheExpiryOfATaggedKey(t *testing.T) {
	ks := NewKeyStore(config.AuthConfig{})
	metadata := map[string]string{"ttl_seconds": "3600"}
	created := time.Now().Add(time.Hour)
	key, raw := ks.CreateExpiring("k", "", nil, nil, metadata, "off", &created)
	ks.syncFromList([]SyncedKey{{ID: key.ID, KeyHash: HashKey(raw), Name: "k", Version: 1, Metadata: metadata}}, time.Now())
	if got := ks.Snapshot(ks.Get(key.ID)).ExpiresAt; got != nil {
		t.Fatalf("after the expiry was removed ExpiresAt = %v, want none", got)
	}
}

// Rollout: a list from a control plane without versions loads over a key held
// at a version, as before versions, and clears it.
func TestSyncFromList_UnversionedRowLoadsAsBefore(t *testing.T) {
	ks := NewKeyStore(config.AuthConfig{})
	ks.syncFromList([]SyncedKey{versionedKey("k1", "v5", 5)}, time.Now())
	ks.syncFromList([]SyncedKey{versionedKey("k1", "legacy", 0)}, time.Now())
	if got := heldName(t, ks, "k1"); got != "legacy" {
		t.Fatalf("an unversioned row did not load: name %q", got)
	}
	if _, err := ks.UpdateVersioned("k1", 1, strPtr("v1"), nil, nil, nil, nil); err != nil {
		t.Fatalf("update at 1: %v", err)
	}
	if got := heldName(t, ks, "k1"); got != "v1" {
		t.Fatalf("after an unversioned row cleared the version, an update at 1 left %q", got)
	}
}

// The key sync reads each key's version from every page's versions map, and
// a control plane that sends none loads its keys unversioned.
func TestSyncKeysFromControlPlane_ReadsVersionsFromEveryPage(t *testing.T) {
	h1, h2 := HashKey("raw-k1"), HashKey("raw-k2")
	pages := map[string]string{
		"":   fmt.Sprintf(`{"status":true,"result":[{"id":"k1","key_hash":%q,"name":"one"}],"versions":{"k1":7},"next_after_id":"p2"}`, h1),
		"p2": fmt.Sprintf(`{"status":true,"result":[{"id":"k2","key_hash":%q,"name":"two"}],"versions":{"k2":2},"complete":true}`, h2),
	}
	app := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, pages[r.URL.Query().Get("after_id")])
	}))
	defer app.Close()

	ks := NewKeyStore(config.AuthConfig{})
	if err := SyncKeysFromControlPlane(context.Background(), app.URL, "t", ks); err != nil {
		t.Fatalf("sync: %v", err)
	}
	ks.mu.RLock()
	v1, v2 := ks.versions["k1"], ks.versions["k2"]
	ks.mu.RUnlock()
	if v1 != 7 || v2 != 2 {
		t.Fatalf("versions = k1:%d k2:%d, want k1:7 k2:2", v1, v2)
	}

	legacy := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"status":true,"result":[{"id":"k1","key_hash":%q,"name":"legacy"}],"complete":true}`, h1)
	}))
	defer legacy.Close()
	ks2 := NewKeyStore(config.AuthConfig{})
	if err := SyncKeysFromControlPlane(context.Background(), legacy.URL, "t", ks2); err != nil {
		t.Fatalf("legacy sync: %v", err)
	}
	if got := heldName(t, ks2, "k1"); got != "legacy" {
		t.Fatalf("a list without versions did not load: name %q", got)
	}
	ks2.mu.RLock()
	_, versioned := ks2.versions["k1"]
	ks2.mu.RUnlock()
	if versioned {
		t.Fatal("a list without versions recorded a version")
	}
}
