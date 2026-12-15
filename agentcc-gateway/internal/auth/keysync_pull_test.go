package auth

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// fakeMonoClock stands in for the store's monotonic clock, so a test moves
// time by hand instead of sleeping.
type fakeMonoClock struct{ now atomic.Int64 }

func (c *fakeMonoClock) read() time.Duration { return time.Duration(c.now.Load()) }

func (c *fakeMonoClock) advance(d time.Duration) { c.now.Add(int64(d)) }

// withFakeClock gives ks a fake clock starting at zero and the given new-key
// grace.
func withFakeClock(ks *KeyStore, grace time.Duration) *fakeMonoClock {
	c := &fakeMonoClock{}
	ks.mu.Lock()
	ks.monoNow = c.read
	ks.newKeyGrace = grace
	ks.mu.Unlock()
	return c
}

func intPtr(n int) *int { return &n }

// assertGone checks a key is in neither index.
func assertGone(t *testing.T, ks *KeyStore, raw, id, what string) {
	t.Helper()
	if ks.Lookup(raw) != nil {
		t.Errorf("%s is still in the hash index", what)
	}
	if ks.Get(id) != nil {
		t.Errorf("%s is still in the ID index", what)
	}
}

// assertLive checks a key authenticates and is in the ID index.
func assertLive(t *testing.T, ks *KeyStore, raw, id, what string) {
	t.Helper()
	if k := ks.Authenticate(raw); k == nil || k.ID != id {
		t.Errorf("%s = %+v, want it to authenticate as %s", what, k, id)
	}
	if ks.Get(id) == nil {
		t.Errorf("%s is missing from the ID index", what)
	}
}

// ---------- new-key grace setting ----------

func TestNewKeyStore_NewKeyGraceFromConfig(t *testing.T) {
	for name, tc := range map[string]struct {
		seconds *int
		want    time.Duration
	}{
		"unset is the default": {nil, config.DefaultKeySyncNewKeyGraceSeconds * time.Second},
		"zero":                 {intPtr(0), 0},
		"maximum":              {intPtr(config.MaxKeySyncNewKeyGraceSeconds), config.MaxKeySyncNewKeyGraceSeconds * time.Second},
		"above the maximum":    {intPtr(config.MaxKeySyncNewKeyGraceSeconds + 1), 0},
		"negative":             {intPtr(-1), 0},
	} {
		t.Run(name, func(t *testing.T) {
			ks := NewKeyStore(config.AuthConfig{KeySyncNewKeyGraceSeconds: tc.seconds})
			if ks.newKeyGrace != tc.want {
				t.Errorf("newKeyGrace = %s, want %s", ks.newKeyGrace, tc.want)
			}
		})
	}
	if config.DefaultKeySyncNewKeyGraceSeconds != 5 || config.MaxKeySyncNewKeyGraceSeconds != 300 {
		t.Errorf("grace bounds = default %d, max %d; want 5 and 300",
			config.DefaultKeySyncNewKeyGraceSeconds, config.MaxKeySyncNewKeyGraceSeconds)
	}
}

// ---------- complete, empty pull ----------

// A key added with Create or LoadFromHashes after the pull started is one the
// response could not list yet: it stays, with no grace at all. Keys the
// control plane listed before go, and the config key stays.
func TestApplyCompleteEmptyPull_KeepsKeysAddedAfterThePullStarted(t *testing.T) {
	ks := seededKeyStore(t)
	withFakeClock(ks, 0)

	pull := ks.BeginKeySyncPull()
	minted, mintedRaw := ks.Create("minted", "", nil, nil, nil)
	if n := ks.LoadFromHashes([]SyncedKey{{ID: "key_imported", KeyHash: HashKey("sk-agentcc-imported")}}); n != 1 {
		t.Fatalf("LoadFromHashes loaded %d, want 1", n)
	}

	removed, kept, ok := ks.ApplyCompleteEmptyPull(pull)
	if !ok || removed != 2 || kept != 2 {
		t.Errorf("ApplyCompleteEmptyPull = removed %d, kept %d, ok %v; want 2, 2, true", removed, kept, ok)
	}
	assertLive(t, ks, mintedRaw, minted.ID, "key created during the pull")
	assertLive(t, ks, "sk-agentcc-imported", "key_imported", "key imported during the pull")
	assertGone(t, ks, "sk-agentcc-synced-a", "key_a", "key_a")
	assertGone(t, ks, "sk-agentcc-synced-b", "key_b", "key_b")
	assertConfigKeyKept(t, ks)
}

// A key added before the pull started stays only while it is younger than
// the grace when the pull started; at the grace or older it goes. Age is
// measured at the pull's start, not when the response is applied.
func TestApplyCompleteEmptyPull_NewKeyGraceBoundsKeysAddedBeforeThePull(t *testing.T) {
	for name, grace := range map[string]time.Duration{
		"default": config.DefaultKeySyncNewKeyGraceSeconds * time.Second,
		"maximum": config.MaxKeySyncNewKeyGraceSeconds * time.Second,
	} {
		t.Run(name, func(t *testing.T) {
			ks := NewKeyStore(authCfg(config.AuthKeyConfig{Name: "config-key", Key: "sk-agentcc-config"}))
			clock := withFakeClock(ks, grace)

			old, oldRaw := ks.Create("old", "", nil, nil, nil)
			clock.advance(time.Second)
			edge, edgeRaw := ks.Create("at-the-grace", "", nil, nil, nil)
			clock.advance(time.Second)
			fresh, freshRaw := ks.Create("fresh", "", nil, nil, nil)
			// The pull starts when "edge" is exactly grace old.
			clock.advance(grace - time.Second)
			pull := ks.BeginKeySyncPull()
			clock.advance(time.Hour) // a slow response does not age the keys

			removed, kept, ok := ks.ApplyCompleteEmptyPull(pull)
			if !ok || removed != 2 || kept != 1 {
				t.Errorf("ApplyCompleteEmptyPull = removed %d, kept %d, ok %v; want 2, 1, true", removed, kept, ok)
			}
			assertGone(t, ks, oldRaw, old.ID, "key older than the grace")
			assertGone(t, ks, edgeRaw, edge.ID, "key exactly the grace old")
			assertLive(t, ks, freshRaw, fresh.ID, "key younger than the grace")
			assertConfigKeyKept(t, ks)
		})
	}
}

// With no grace, a key added before the pull started goes even at the same
// instant; a key added while the request was out still stays.
func TestApplyCompleteEmptyPull_ZeroGraceKeepsOnlyKeysAddedDuringThePull(t *testing.T) {
	ks := NewKeyStore(authCfg())
	withFakeClock(ks, 0)

	before, beforeRaw := ks.Create("before", "", nil, nil, nil)
	pull := ks.BeginKeySyncPull()
	during, duringRaw := ks.Create("during", "", nil, nil, nil)

	if _, _, ok := ks.ApplyCompleteEmptyPull(pull); !ok {
		t.Fatal("ApplyCompleteEmptyPull: the only pull was not applied")
	}
	assertGone(t, ks, beforeRaw, before.ID, "key added before the pull")
	assertLive(t, ks, duringRaw, during.ID, "key added during the pull")
}

// A revoked key goes through a complete, empty pull even when it was added
// during the pull or is within the grace.
func TestApplyCompleteEmptyPull_RevokedKeysAlwaysGo(t *testing.T) {
	ks := NewKeyStore(authCfg(config.AuthKeyConfig{Name: "config-key", Key: "sk-agentcc-config"}))
	withFakeClock(ks, time.Duration(config.MaxKeySyncNewKeyGraceSeconds)*time.Second)

	inGrace, inGraceRaw := ks.Create("in-grace", "", nil, nil, nil)
	pull := ks.BeginKeySyncPull()
	during, duringRaw := ks.Create("during", "", nil, nil, nil)
	live, liveRaw := ks.Create("live", "", nil, nil, nil)
	ks.Revoke(inGrace.ID)
	ks.Revoke(during.ID)

	removed, kept, ok := ks.ApplyCompleteEmptyPull(pull)
	if !ok || removed != 2 || kept != 1 {
		t.Errorf("ApplyCompleteEmptyPull = removed %d, kept %d, ok %v; want 2, 1, true", removed, kept, ok)
	}
	assertGone(t, ks, inGraceRaw, inGrace.ID, "revoked key within the grace")
	assertGone(t, ks, duringRaw, during.ID, "revoked key added during the pull")
	assertLive(t, ks, liveRaw, live.ID, "key added during the pull")
	assertConfigKeyKept(t, ks)
}

// The add mark is set once, when the key is added. A full sync that lists the
// key rebuilds it without one (the control plane holds it now), and neither a
// failed pull nor a repeat import of the same hash changes it, so none of them
// extends how long a later complete, empty pull keeps the key.
func TestApplyCompleteEmptyPull_SyncsDoNotRefreshTheAddMark(t *testing.T) {
	t.Run("full sync that lists the key", func(t *testing.T) {
		ks := NewKeyStore(authCfg())
		clock := withFakeClock(ks, 5*time.Second)
		minted, raw := ks.Create("minted", "", nil, nil, nil)

		clock.advance(time.Second)
		full := ks.BeginKeySyncPull()
		if n, ok := ks.ApplyPulledKeys(full, []SyncedKey{{ID: minted.ID, Name: "minted", KeyHash: minted.KeyHash}}); !ok || n != 1 {
			t.Fatalf("ApplyPulledKeys = %d, %v; want 1, true", n, ok)
		}
		assertLive(t, ks, raw, minted.ID, "key listed by the full sync")

		// One second after Create: well within the grace of the original add,
		// but the control plane has since listed the key and now holds none.
		empty := ks.BeginKeySyncPull()
		if _, _, ok := ks.ApplyCompleteEmptyPull(empty); !ok {
			t.Fatal("ApplyCompleteEmptyPull: the latest pull was not applied")
		}
		assertGone(t, ks, raw, minted.ID, "key the control plane listed and then dropped")
	})

	t.Run("failed pull", func(t *testing.T) {
		ks := NewKeyStore(authCfg())
		clock := withFakeClock(ks, 5*time.Second)
		minted, raw := ks.Create("minted", "", nil, nil, nil)

		clock.advance(3 * time.Second)
		failing := keySyncServer(t, http.StatusServiceUnavailable, ``)
		if err := SyncKeysFromControlPlane(context.Background(), failing.URL, "", ks); err == nil {
			t.Fatal("SyncKeysFromControlPlane: want an error for a 503")
		}

		// Six seconds after Create: past the grace. Had the failed pull
		// refreshed the mark, the key would be three seconds old.
		clock.advance(3 * time.Second)
		if _, _, ok := ks.ApplyCompleteEmptyPull(ks.BeginKeySyncPull()); !ok {
			t.Fatal("ApplyCompleteEmptyPull: the latest pull was not applied")
		}
		assertGone(t, ks, raw, minted.ID, "key past the grace")
	})

	t.Run("repeat import of a loaded hash", func(t *testing.T) {
		ks := NewKeyStore(authCfg())
		clock := withFakeClock(ks, 5*time.Second)
		imported := SyncedKey{ID: "key_imported", KeyHash: HashKey("sk-agentcc-imported")}
		if n := ks.LoadFromHashes([]SyncedKey{imported}); n != 1 {
			t.Fatalf("first LoadFromHashes loaded %d, want 1", n)
		}

		// Past the grace, the same key is pushed again: it is already
		// loaded, so it is left as it is and its add mark stays.
		clock.advance(time.Minute)
		if n := ks.LoadFromHashes([]SyncedKey{imported}); n != 0 {
			t.Fatalf("repeat LoadFromHashes loaded %d, want 0", n)
		}

		if _, _, ok := ks.ApplyCompleteEmptyPull(ks.BeginKeySyncPull()); !ok {
			t.Fatal("ApplyCompleteEmptyPull: the latest pull was not applied")
		}
		assertGone(t, ks, "sk-agentcc-imported", "key_imported", "key imported past the grace")
	})
}

// ---------- pull order ----------

// A response is applied only if no pull that started after it has been
// applied, whichever of a full set and a complete, empty set each one is.
func TestKeySyncPulls_OlderResponseArrivingLaterIsLeftOut(t *testing.T) {
	keyC := SyncedKey{ID: "key_c", Name: "synced-c", KeyHash: HashKey("sk-agentcc-synced-c")}

	t.Run("older complete empty after newer full set", func(t *testing.T) {
		ks := seededKeyStore(t)
		withFakeClock(ks, 0)
		older := ks.BeginKeySyncPull()
		newer := ks.BeginKeySyncPull()

		if _, ok := ks.ApplyPulledKeys(newer, []SyncedKey{keyC}); !ok {
			t.Fatal("ApplyPulledKeys(newer) was not applied")
		}
		if _, _, ok := ks.ApplyCompleteEmptyPull(older); ok {
			t.Error("ApplyCompleteEmptyPull(older) was applied after a newer pull")
		}
		assertLive(t, ks, "sk-agentcc-synced-c", "key_c", "key_c from the newer pull")
		assertConfigKeyKept(t, ks)
		if n := ks.Count(); n != 2 {
			t.Errorf("Count() = %d, want the config key and key_c", n)
		}
	})

	t.Run("older full set after newer complete empty", func(t *testing.T) {
		ks := seededKeyStore(t)
		withFakeClock(ks, 0)
		older := ks.BeginKeySyncPull()
		newer := ks.BeginKeySyncPull()

		if _, _, ok := ks.ApplyCompleteEmptyPull(newer); !ok {
			t.Fatal("ApplyCompleteEmptyPull(newer) was not applied")
		}
		if _, ok := ks.ApplyPulledKeys(older, []SyncedKey{keyC}); ok {
			t.Error("ApplyPulledKeys(older) was applied after a newer pull")
		}
		assertGone(t, ks, "sk-agentcc-synced-c", "key_c", "key_c from the older pull")
		assertGone(t, ks, "sk-agentcc-synced-a", "key_a", "key_a")
		assertConfigKeyKept(t, ks)
	})

	t.Run("older full set after newer full set", func(t *testing.T) {
		ks := seededKeyStore(t)
		older := ks.BeginKeySyncPull()
		newer := ks.BeginKeySyncPull()

		if _, ok := ks.ApplyPulledKeys(newer, []SyncedKey{keyC}); !ok {
			t.Fatal("ApplyPulledKeys(newer) was not applied")
		}
		if _, ok := ks.ApplyPulledKeys(older, []SyncedKey{{ID: "key_a", Name: "synced-a", KeyHash: HashKey("sk-agentcc-synced-a")}}); ok {
			t.Error("ApplyPulledKeys(older) was applied after a newer pull")
		}
		assertLive(t, ks, "sk-agentcc-synced-c", "key_c", "key_c from the newer pull")
		assertGone(t, ks, "sk-agentcc-synced-a", "key_a", "key_a from the older pull")
	})

	t.Run("same pull applied twice", func(t *testing.T) {
		ks := seededKeyStore(t)
		pull := ks.BeginKeySyncPull()
		if _, ok := ks.ApplyPulledKeys(pull, []SyncedKey{keyC}); !ok {
			t.Fatal("first apply was refused")
		}
		if _, _, ok := ks.ApplyCompleteEmptyPull(pull); ok {
			t.Error("the same pull was applied a second time")
		}
		assertLive(t, ks, "sk-agentcc-synced-c", "key_c", "key_c")
	})

	t.Run("a pull that was never started", func(t *testing.T) {
		ks := seededKeyStore(t)
		if _, _, ok := ks.ApplyCompleteEmptyPull(KeySyncPull{}); ok {
			t.Error("a zero KeySyncPull was applied")
		}
		if _, ok := ks.ApplyPulledKeys(KeySyncPull{}, []SyncedKey{keyC}); ok {
			t.Error("a zero KeySyncPull was applied")
		}
		assertSeededKeysKept(t, ks)
	})

	// An empty set without the marker that the guard refuses was not
	// applied, so an older pull's full set can still be.
	t.Run("guard-refused empty set does not count as applied", func(t *testing.T) {
		ks := seededKeyStore(t)
		older := ks.BeginKeySyncPull()
		newer := ks.BeginKeySyncPull()

		if n, ok := ks.ApplyPulledKeys(newer, nil); !ok || n != 0 {
			t.Fatalf("ApplyPulledKeys(newer, nil) = %d, %v; want 0, true", n, ok)
		}
		assertSeededKeysKept(t, ks)
		if _, ok := ks.ApplyPulledKeys(older, []SyncedKey{keyC}); !ok {
			t.Error("ApplyPulledKeys(older) was refused after a newer pull that applied nothing")
		}
		assertLive(t, ks, "sk-agentcc-synced-c", "key_c", "key_c")
	})
}

// A non-empty set replaces the synced keys exactly as before: a key created
// while the request was out and not listed goes. The grace and the
// during-pull mark apply to a complete, empty set only.
func TestApplyPulledKeys_NonEmptySetStillReplacesKeysItDoesNotList(t *testing.T) {
	ks := seededKeyStore(t)
	ks.syncGrace = 0
	withFakeClock(ks, time.Duration(config.MaxKeySyncNewKeyGraceSeconds)*time.Second)

	pull := ks.BeginKeySyncPull()
	minted, raw := ks.Create("minted", "", nil, nil, nil)

	n, ok := ks.ApplyPulledKeys(pull, []SyncedKey{{ID: "key_a", Name: "synced-a", KeyHash: HashKey("sk-agentcc-synced-a")}})
	if !ok || n != 1 {
		t.Fatalf("ApplyPulledKeys = %d, %v; want 1, true", n, ok)
	}
	assertGone(t, ks, raw, minted.ID, "unlisted key created during the pull")
	assertGone(t, ks, "sk-agentcc-synced-b", "key_b", "key_b")
	assertLive(t, ks, "sk-agentcc-synced-a", "key_a", "key_a")
	assertConfigKeyKept(t, ks)
}

// ---------- through SyncKeysFromControlPlane ----------

// blockingKeySyncServer answers the bulk key endpoint with body, holding the
// first request until release is called. arrived receives once the first
// request is in. Cleanup releases before it closes the server.
func blockingKeySyncServer(t *testing.T, first, later string) (srv *httptest.Server, arrived <-chan struct{}, release func()) {
	t.Helper()
	in := make(chan struct{}, 1)
	gate := make(chan struct{})
	var once sync.Once
	release = func() { once.Do(func() { close(gate) }) }
	var requests atomic.Int32
	srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/agentcc/api-keys/bulk/" {
			http.NotFound(w, r)
			return
		}
		body := later
		if requests.Add(1) == 1 {
			in <- struct{}{}
			<-gate
			body = first
		}
		w.Header().Set("Content-Type", "application/json")
		io.WriteString(w, body)
	}))
	t.Cleanup(srv.Close)
	t.Cleanup(release) // cleanups run last-in first-out: release, then close
	return srv, in, release
}

// startSync runs SyncKeysFromControlPlane in a goroutine and waits for its
// request to reach the server.
func startSync(t *testing.T, url string, ks *KeyStore, arrived <-chan struct{}) <-chan error {
	t.Helper()
	done := make(chan error, 1)
	go func() { done <- SyncKeysFromControlPlane(context.Background(), url, "", ks) }()
	select {
	case <-arrived:
	case err := <-done:
		t.Fatalf("SyncKeysFromControlPlane returned before its request arrived: %v", err)
	}
	return done
}

// A key created, or imported, while the bulk request is out survives the
// complete, empty response to that request. No grace is set, so the
// during-pull mark alone keeps them.
func TestSyncKeysFromControlPlane_KeyAddedWhileRequestIsOutSurvivesCompleteEmptySet(t *testing.T) {
	ks := seededKeyStore(t)
	withFakeClock(ks, 0)
	srv, arrived, release := blockingKeySyncServer(t, `{"status":true,"result":[],"complete":true}`, ``)

	done := startSync(t, srv.URL, ks, arrived)
	minted, mintedRaw := ks.Create("minted", "", nil, nil, nil)
	ks.LoadFromHashes([]SyncedKey{{ID: "key_imported", KeyHash: HashKey("sk-agentcc-imported")}})
	release()
	if err := <-done; err != nil {
		t.Fatalf("SyncKeysFromControlPlane: %v", err)
	}

	assertLive(t, ks, mintedRaw, minted.ID, "key created while the request was out")
	assertLive(t, ks, "sk-agentcc-imported", "key_imported", "key imported while the request was out")
	assertGone(t, ks, "sk-agentcc-synced-a", "key_a", "key_a")
	assertGone(t, ks, "sk-agentcc-synced-b", "key_b", "key_b")
	assertConfigKeyKept(t, ks)
}

// Through the client, with the default grace and a fake clock: a key created
// just before the pull stays; one created longer ago than the grace goes.
func TestSyncKeysFromControlPlane_CompleteEmptySetHonoursTheGrace(t *testing.T) {
	ks := NewKeyStore(authCfg(config.AuthKeyConfig{Name: "config-key", Key: "sk-agentcc-config"}))
	clock := withFakeClock(ks, config.DefaultKeySyncNewKeyGraceSeconds*time.Second)
	old, oldRaw := ks.Create("old", "", nil, nil, nil)
	clock.advance(10 * time.Second)
	fresh, freshRaw := ks.Create("fresh", "", nil, nil, nil)
	clock.advance(time.Second)
	srv := keySyncServer(t, http.StatusOK, `{"status":true,"result":[],"complete":true}`)

	if err := SyncKeysFromControlPlane(context.Background(), srv.URL, "", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane: %v", err)
	}

	assertGone(t, ks, oldRaw, old.ID, "key older than the grace")
	assertLive(t, ks, freshRaw, fresh.ID, "key within the grace")
	assertConfigKeyKept(t, ks)
}

// The startup and periodic syncs can overlap. When the earlier pull's
// response arrives after a later pull's was applied, it is left out.
func TestSyncKeysFromControlPlane_OlderResponseArrivingLaterIsLeftOut(t *testing.T) {
	newerSet, err := json.Marshal(map[string]any{
		"status":   true,
		"complete": true,
		"result": []map[string]any{
			{"id": "key_c", "name": "synced-c", "key_hash": HashKey("sk-agentcc-synced-c")},
		},
	})
	if err != nil {
		t.Fatal(err)
	}

	for name, older := range map[string]string{
		"older complete empty set": `{"status":true,"result":[],"complete":true}`,
		"older full set": `{"status":true,"complete":true,"result":[{"id":"key_a","key_hash":"` +
			HashKey("sk-agentcc-synced-a") + `"}]}`,
	} {
		t.Run(name, func(t *testing.T) {
			ks := seededKeyStore(t)
			withFakeClock(ks, 0)
			srv, arrived, release := blockingKeySyncServer(t, older, string(newerSet))

			first := startSync(t, srv.URL, ks, arrived)
			if err := SyncKeysFromControlPlane(context.Background(), srv.URL, "", ks); err != nil {
				t.Fatalf("second SyncKeysFromControlPlane: %v", err)
			}
			release()
			if err := <-first; err != nil {
				t.Fatalf("first SyncKeysFromControlPlane: %v", err)
			}

			assertLive(t, ks, "sk-agentcc-synced-c", "key_c", "key_c from the later pull")
			assertGone(t, ks, "sk-agentcc-synced-a", "key_a", "key_a")
			assertGone(t, ks, "sk-agentcc-synced-b", "key_b", "key_b")
			assertConfigKeyKept(t, ks)
			if n := ks.Count(); n != 2 {
				t.Errorf("Count() = %d, want the config key and key_c", n)
			}
		})
	}
}

// A redirect is not followed: the sync fails as for any status but 200, the
// keys stay, and the redirect target is never asked.
func TestSyncKeysFromControlPlane_DoesNotFollowRedirects(t *testing.T) {
	var targetHits atomic.Int32
	target := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		targetHits.Add(1)
		io.WriteString(w, `{"status":true,"result":[],"complete":true}`)
	}))
	t.Cleanup(target.Close)
	redirecting := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, target.URL+r.URL.Path, http.StatusFound)
	}))
	t.Cleanup(redirecting.Close)

	ks := seededKeyStore(t)
	if err := SyncKeysFromControlPlane(context.Background(), redirecting.URL, "", ks); err == nil {
		t.Fatal("SyncKeysFromControlPlane: want an error for a redirect")
	}
	if n := targetHits.Load(); n != 0 {
		t.Errorf("redirect target was asked %d times, want 0", n)
	}
	assertSeededKeysKept(t, ks)
}
