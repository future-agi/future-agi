package auth

import (
	"context"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// copies are what the gateways of an install leave for each other: a copy of each key
// that one of them created or changed.
type copies map[string]*APIKey

func (c copies) lookup(_ context.Context, hash string) (*APIKey, error) { return c[hash], nil }

func (c copies) save(ks *KeyStore, id string) { c[ks.Get(id).KeyHash] = ks.Snapshot(ks.Get(id)) }

func gatewayAt(now *time.Time, shared copies) *KeyStore {
	ks := NewKeyStore(config.AuthConfig{})
	ks.SetClock(func() time.Time { return *now })
	ks.SetSharedKeyLookup(shared.lookup)
	return ks
}

// The copy of a key is for the gateways that have not seen the control plane list it
// yet. Once a newer list lacks the key, the list decides: where the key was before, and
// in a gateway that started since.
func TestTheListDecidesOverAnOlderCopy(t *testing.T) {
	start := time.Date(2030, 1, 2, 3, 0, 0, 0, time.UTC)
	other := SyncedKey{ID: "other", KeyHash: HashKey("sk-other")}
	for _, tc := range []struct {
		name   string
		listed bool          // by the list a minute after the key was made
		edited time.Duration // when it was changed last, 0 for never
		lacks  time.Duration // when the first list that lacks it was fetched
	}{
		{"listed before", true, 0, 2 * time.Minute},
		{"listed before, changed just now", true, 115 * time.Second, 2 * time.Minute},
		{"never listed", false, 0, 2 * time.Minute},
	} {
		t.Run(tc.name, func(t *testing.T) {
			now := start
			shared := copies{}
			ks := gatewayAt(&now, shared)
			key, raw := ks.Create("k", "", nil, nil, nil)
			shared.save(ks, key.ID)
			row := SyncedKey{ID: key.ID, KeyHash: key.KeyHash}
			if tc.listed {
				now = start.Add(time.Minute)
				ks.syncFromList([]SyncedKey{other, row}, now)
			}
			if tc.edited > 0 {
				now = start.Add(tc.edited)
				name := "renamed"
				if _, err := ks.Update(key.ID, &name, nil, nil, nil, nil); err != nil {
					t.Fatal(err)
				}
				shared.save(ks, key.ID)
			}
			if ks.Authenticate(raw) == nil {
				t.Fatal("the key does not work while it is there")
			}
			for at := tc.lacks; at < SharedKeyCopyLife; at += time.Minute {
				now = start.Add(at)
				ks.syncFromList([]SyncedKey{other}, now)
				if ks.Authenticate(raw) != nil {
					t.Fatalf("the copy counted %s after the key was made", at)
				}
				later := gatewayAt(&now, shared)
				later.syncFromList([]SyncedKey{other}, now)
				if tc.edited == 0 && later.Authenticate(raw) != nil {
					t.Fatalf("the copy counted in a gateway that started %s after the key was made", at)
				}
			}
			now = now.Add(time.Minute)
			ks.syncFromList([]SyncedKey{other, row}, now)
			if ks.Authenticate(raw) == nil {
				t.Error("a key that is listed again does not work")
			}
			if _, remembered := ks.gone[other.KeyHash]; remembered {
				t.Error("the gateway remembers a key that is listed as removed")
			}
			now = now.Add(time.Minute)
			ks.syncFromList([]SyncedKey{other}, now)
			now = now.Add(SharedKeyCopyLife + time.Minute)
			ks.syncFromList([]SyncedKey{other}, now)
			if _, remembered := ks.gone[key.KeyHash]; remembered {
				t.Error("the gateway remembers a removed key for longer than its copy lasts")
			}
		})
	}
	// The other forms of a list, for a key that was changed just before it: one with
	// nothing in it, that says it is complete, and one that is applied by itself.
	for name, apply := range map[string]func(ks *KeyStore, at time.Time){
		"an empty list": func(ks *KeyStore, at time.Time) {
			ks.applyCompleteEmptyPull(ks.BeginKeySyncPull(), at, KeySyncState{})
		},
		"a pulled list": func(ks *KeyStore, _ time.Time) {
			ks.ApplyPulledKeys(ks.BeginKeySyncPull(), []SyncedKey{other})
		},
	} {
		t.Run(name, func(t *testing.T) {
			now := start
			shared := copies{}
			ks := gatewayAt(&now, shared)
			key, raw := ks.Create("k", "", nil, nil, nil)
			now = start.Add(time.Minute)
			ks.syncFromList([]SyncedKey{{ID: key.ID, KeyHash: key.KeyHash}}, now)
			changed := "renamed"
			if _, err := ks.Update(key.ID, &changed, nil, nil, nil, nil); err != nil {
				t.Fatal(err)
			}
			shared.save(ks, key.ID)
			now = now.Add(time.Second)
			apply(ks, now)
			if ks.Authenticate(raw) != nil {
				t.Error("the copy counted")
			}
		})
	}
}

// A key made on one gateway works on the others at once: before their first list, with
// a list from before it was made, and with one from before the control plane stored it.
// An ephemeral key, which no list ever has, works until it expires.
func TestACopyBringsANewKeyToTheOtherGateways(t *testing.T) {
	start := time.Now().Truncate(time.Second)
	expires := start.Add(time.Hour)
	other := []SyncedKey{{ID: "other", KeyHash: HashKey("sk-other")}}
	for _, tc := range []struct {
		name     string
		metadata map[string]string
		expires  *time.Time
		listedAt time.Duration // from when the key was made; 0 for no list
		works    bool
	}{
		{"no list yet", nil, nil, 0, true},
		{"an older list", nil, nil, -time.Minute, true},
		{"a list from the same moment", nil, nil, 20 * time.Second, true},
		{"a list that should have it", nil, nil, time.Minute, false},
		{"an ephemeral key", map[string]string{"ephemeral": "true"}, &expires, time.Minute, true},
		{"an ephemeral key without an end", map[string]string{"ephemeral": "true"}, nil, time.Minute, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			now := start
			shared := copies{}
			first := gatewayAt(&now, shared)
			key, raw := first.CreateExpiring("k", "", nil, nil, tc.metadata, "", tc.expires)
			shared.save(first, key.ID)
			second := gatewayAt(&now, shared)
			if tc.listedAt != 0 {
				second.syncFromList(other, start.Add(tc.listedAt))
			}
			if got := second.Authenticate(raw) != nil; got != tc.works {
				t.Errorf("the key works on the other gateway: %v, want %v", got, tc.works)
			}
		})
	}
}

// A platform_sandbox key keeps its type where the others have it from a copy, and
// through the lists that never have it, until it expires.
func TestACopyAndTheListsKeepThePlatformSandboxType(t *testing.T) {
	start := time.Now().Truncate(time.Second)
	now, expires := start, start.Add(time.Hour)
	other := []SyncedKey{{ID: "other", KeyHash: HashKey("sk-other")}}
	shared := copies{}
	first := gatewayAt(&now, shared)
	key, raw, err := first.CreatePlatformSandbox("k", "", []string{"m"}, nil, map[string]string{"ephemeral": "true", "org_id": "org-p"}, "", &expires)
	if err != nil || key.Source != "ephemeral" || key.KeyType != KeyTypePlatformSandbox {
		t.Fatalf("created %+v (%v), want an ephemeral %s key", key, err, KeyTypePlatformSandbox)
	}
	shared.save(first, key.ID)
	second := gatewayAt(&now, shared)
	for _, at := range []time.Duration{time.Minute, 30 * time.Minute, 59 * time.Minute} {
		now = start.Add(at)
		for name, ks := range map[string]*KeyStore{"the gateway that made it": first, "another gateway": second} {
			ks.syncFromList(other, now)
			got := ks.Authenticate(raw)
			if got == nil || got.KeyType != KeyTypePlatformSandbox || got.Source != "ephemeral" || got.Metadata["org_id"] != "org-p" {
				t.Fatalf("on %s, %s after the mint: %+v, want the ephemeral %s key of org-p", name, at, got, KeyTypePlatformSandbox)
			}
		}
	}
	now = expires.Add(time.Second)
	first.syncFromList(other, now)
	second.syncFromList(other, now)
	if first.Get(key.ID) != nil || second.Get(key.ID) != nil {
		t.Error("a list past the key's expiry keeps it")
	}
	// The type is given only to a key with a model list and an end within a day.
	late := start.Add(48 * time.Hour)
	for name, mint := range map[string]func() (*APIKey, string, error){
		"no models": func() (*APIKey, string, error) {
			return first.CreatePlatformSandbox("k", "", nil, nil, nil, "", &expires)
		},
		"no expiry": func() (*APIKey, string, error) {
			return first.CreatePlatformSandbox("k", "", []string{"m"}, nil, nil, "", nil)
		},
		"a late end": func() (*APIKey, string, error) {
			return first.CreatePlatformSandbox("k", "", []string{"m"}, nil, nil, "", &late)
		},
	} {
		if made, _, err := mint(); err == nil || made != nil {
			t.Errorf("%s: created %+v (%v), want a refusal", name, made, err)
		}
	}
}

// An update can bring the key's expiry: it holds at once, also for a key that was
// created with another one, and goes when the update clears it.
func TestAnUpdateBringsTheExpiry(t *testing.T) {
	soon, late := time.Now().Add(-time.Second), time.Now().Add(time.Hour)
	for _, created := range []*time.Time{nil, &late} {
		ks := NewKeyStore(config.AuthConfig{})
		key, raw := ks.CreateExpiring("k", "", nil, nil, nil, "", created)
		update := func(version int64, change *KeyExpiry) {
			t.Helper()
			if _, err := ks.UpdateVersionedWithExpiry(key.ID, version, nil, nil, nil, nil, nil, nil, change); err != nil {
				t.Fatal(err)
			}
		}
		works := func(want bool, when string) {
			t.Helper()
			if got := ks.Authenticate(raw) != nil; got != want {
				t.Errorf("created with %v, %s: works = %v, want %v", created, when, got, want)
			}
		}
		works(true, "new")
		update(3, &KeyExpiry{At: &soon})
		works(false, "expired by the update")
		update(2, &KeyExpiry{})
		works(false, "after an older update")
		update(4, nil)
		works(false, "after an update without an expiry")
		update(5, &KeyExpiry{})
		works(true, "cleared")
		// A list without versions holds a key to the expiry that it was given here, which
		// is the changed one now.
		later := late.Add(time.Hour)
		update(6, &KeyExpiry{At: &later})
		ks.syncFromList([]SyncedKey{{ID: key.ID, KeyHash: key.KeyHash, ExpiresAt: &later}}, time.Now())
		if got := ks.Get(key.ID).ExpiresAt; got == nil || !got.Equal(later) {
			t.Errorf("created with %v: the key expires %v after the next list, want %v", created, got, later)
		}
	}
}
