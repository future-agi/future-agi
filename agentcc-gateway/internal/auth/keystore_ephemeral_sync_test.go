package auth

import (
	"testing"
	"time"
)

// A sandbox run's key is minted through the admin API with an expiry and
// metadata ephemeral=true. The control plane never lists it (it has no row
// there), so a key sync must keep it until it expires or is revoked, not drop
// it once the new-key grace has passed.

var ephemeralMeta = map[string]string{"scope": "simulate_sandbox", "run_id": "run-1", "ephemeral": "true"}

// ephemeralControlPlaneStore is a control-plane store whose clock the test
// drives, starting at the real time so Authenticate's expiry check agrees.
func ephemeralControlPlaneStore(t *testing.T) (*KeyStore, *fakeClock) {
	t.Helper()
	clock := &fakeClock{t: time.Now().UTC()}
	ks := NewKeyStore(authCfg(), true)
	ks.now = clock.Now
	return ks, clock
}

func TestEphemeralKey_RefusedBeforeFirstControlPlaneSync(t *testing.T) {
	ks, clock := ephemeralControlPlaneStore(t)
	expires := clock.Now().Add(time.Hour)
	if k, raw := ks.CreateExpiring("sandbox-run-1", "simulate-sandbox", nil, nil, ephemeralMeta, "off", &expires); k != nil || raw != "" {
		t.Fatal("control-plane store minted an unowned key before its first key list")
	}
	ks.SyncFromHashes(otherKeys) // a pre-733 list: no snapshot
	if k, _ := ks.CreateExpiring("sandbox-run-1", "simulate-sandbox", nil, nil, ephemeralMeta, "off", &expires); k == nil {
		t.Fatal("control-plane store refused an unowned key after a pre-733 key list")
	}
}

func TestEphemeralKey_SurvivesKeySyncUntilExpiry(t *testing.T) {
	ks, clock := ephemeralControlPlaneStore(t)
	ks.SyncFromHashes(otherKeys)
	expires := clock.Now().Add(time.Hour)
	created, raw := ks.CreateExpiring("sandbox-run-1", "simulate-sandbox", nil, nil, ephemeralMeta, "off", &expires)
	if created == nil {
		t.Fatal("mint refused")
	}

	for _, step := range []time.Duration{31 * time.Second, 90 * time.Second, 30 * time.Minute} {
		clock.Advance(step)
		ks.SyncFromHashes(otherKeys)
		if k := ks.Authenticate(raw); k == nil || k.ID != created.ID {
			t.Fatalf("ephemeral key dropped by a key sync %v before its expiry", expires.Sub(clock.Now()))
		}
	}

	clock.Advance(time.Hour) // past the expiry
	ks.SyncFromHashes(otherKeys)
	if ks.Get(created.ID) != nil {
		t.Fatal("ephemeral key still held by a key sync after its expiry")
	}
}

func TestEphemeralKey_RevokedIsDroppedOnNextSync(t *testing.T) {
	ks, clock := ephemeralControlPlaneStore(t)
	ks.SyncFromHashes(otherKeys)
	expires := clock.Now().Add(time.Hour)
	created, raw := ks.CreateExpiring("sandbox-run-1", "simulate-sandbox", nil, nil, ephemeralMeta, "off", &expires)
	clock.Advance(time.Minute)
	ks.SyncFromHashes(otherKeys)
	if !ks.Revoke(created.ID) {
		t.Fatal("revoke failed")
	}
	clock.Advance(time.Second)
	ks.SyncFromHashes(otherKeys)
	if ks.Authenticate(raw) != nil || ks.Get(created.ID) != nil {
		t.Fatal("revoked ephemeral key survived the next key sync")
	}
}

func TestEphemeralKey_OthersStillDroppedAfterGrace(t *testing.T) {
	inHour := func(c *fakeClock) *time.Time { e := c.Now().Add(time.Hour); return &e }
	inTwoDays := func(c *fakeClock) *time.Time { e := c.Now().Add(48 * time.Hour); return &e }
	noExpiry := func(*fakeClock) *time.Time { return nil }
	for _, tc := range []struct {
		name    string
		meta    map[string]string
		expires func(*fakeClock) *time.Time
	}{
		{"no ephemeral metadata", map[string]string{"scope": "simulate_sandbox"}, inHour},
		{"ephemeral without expiry", ephemeralMeta, noExpiry},
		{"expiry past the longest sandbox key life", ephemeralMeta, inTwoDays},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ks, clock := ephemeralControlPlaneStore(t)
			ks.SyncFromHashes(otherKeys)
			created, _ := ks.CreateExpiring("k", "", nil, nil, tc.meta, "off", tc.expires(clock))
			if created == nil {
				t.Fatal("mint refused")
			}
			clock.Advance(31 * time.Second)
			ks.SyncFromHashes(otherKeys)
			if ks.Get(created.ID) != nil {
				t.Fatal("unlisted key kept past the grace")
			}
		})
	}
}

// A key minted with the longest sandbox key life by a host whose clock runs a
// little ahead of the gateway's is still held.
func TestEphemeralKey_LongestLifeWithClockSkewIsHeld(t *testing.T) {
	ks, clock := ephemeralControlPlaneStore(t)
	ks.SyncFromHashes(otherKeys)
	expires := clock.Now().Add(24*time.Hour + 2*time.Minute)
	created, raw := ks.CreateExpiring("sandbox-run-1", "simulate-sandbox", nil, nil, ephemeralMeta, "off", &expires)
	if created == nil {
		t.Fatal("mint refused")
	}
	clock.Advance(time.Minute)
	ks.SyncFromHashes(otherKeys)
	if k := ks.Authenticate(raw); k == nil || k.ID != created.ID {
		t.Fatal("longest-life ephemeral key dropped because of a small clock skew")
	}
}

// Under the 733 latch an unowned key goes whatever it is.
func TestEphemeralKey_UnownedDroppedUnderThe733Latch(t *testing.T) {
	ks, clock := ephemeralControlPlaneStore(t)
	ks.SyncFromHashes(otherKeys)
	expires := clock.Now().Add(time.Hour)
	created, _ := ks.CreateExpiring("sandbox-run-1", "simulate-sandbox", nil, nil, ephemeralMeta, "off", &expires)
	clock.Advance(time.Minute)
	ks.syncFromList(otherKeys, ks.now(), KeySyncState{Snapshot: &KeySnapshot{}})
	if ks.Get(created.ID) != nil {
		t.Fatal("unowned ephemeral key kept under the 733 latch")
	}
}

// A control plane that says it holds no keys at all keeps an ephemeral key
// past the grace too, until its expiry.
func TestEphemeralKey_SurvivesCompleteEmptyPullUntilExpiry(t *testing.T) {
	ks, clock := ephemeralControlPlaneStore(t)
	start := clock.Now()
	ks.monoNow = func() time.Duration { return clock.Now().Sub(start) }
	ks.SyncFromHashes(otherKeys)
	expires := clock.Now().Add(time.Hour)
	created, raw := ks.CreateExpiring("sandbox-run-1", "simulate-sandbox", nil, nil, ephemeralMeta, "off", &expires)
	if created == nil {
		t.Fatal("mint refused")
	}

	clock.Advance(5 * time.Minute)
	if _, _, ok := ks.applyCompleteEmptyPull(ks.BeginKeySyncPull(), ks.now(), KeySyncState{}); !ok {
		t.Fatal("complete empty pull not applied")
	}
	if k := ks.Authenticate(raw); k == nil || k.ID != created.ID {
		t.Fatal("ephemeral key dropped by a complete empty pull before its expiry")
	}

	clock.Advance(time.Hour)
	ks.applyCompleteEmptyPull(ks.BeginKeySyncPull(), ks.now(), KeySyncState{})
	if ks.Get(created.ID) != nil {
		t.Fatal("ephemeral key held by a complete empty pull after its expiry")
	}
}
