package main

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	gatewayadmin "github.com/futureagi/agentcc-gateway/internal/contracts/generated"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/server"
	"github.com/redis/go-redis/v9"
)

// replicaBus carries key notices between test replicas as the Redis
// broadcaster does: a disable as JSON on the versioned channel and as the
// bare id, an update as JSON. With old set it publishes the bare id only, as
// a replica that predates versions.
type replicaBus struct {
	subscribers []redisstate.KeyNoticeHandlers
	old         bool
}

func (b *replicaBus) PublishDisable(_ context.Context, keyID string, version int64) error {
	if version >= 1 && !b.old {
		payload, err := redisstate.KeyDisableMessage(keyID, version)
		if err != nil {
			return err
		}
		b.deliver(redisstate.KeyVersionedChannel, payload)
	}
	b.deliver(redisstate.KeyRevocationChannel, keyID)
	return nil
}

func (b *replicaBus) PublishUpdate(_ context.Context, keyID string, version int64, update gatewayadmin.UpdateKeyRequest) error {
	if b.old {
		return nil
	}
	payload, err := redisstate.KeyUpdateMessage(keyID, version, update)
	if err != nil {
		return err
	}
	b.deliver(redisstate.KeyVersionedChannel, payload)
	return nil
}

func (b *replicaBus) deliver(channel, payload string) {
	for _, h := range b.subscribers {
		h.Deliver(channel, payload)
	}
}

// replicaPair is replica A, whose admin API takes the control plane's
// notices and broadcasts them on bus, and replica B, which only hears the
// broadcasts. Both walk the control plane at url.
type replicaPair struct {
	a, b     *auth.KeyStore
	handlers *server.KeyHandlers
	bus      *replicaBus
	url      string
	serve    func(rows ...map[string]any)
	// duringWalk sets a function the control plane runs once, as it answers
	// the next page request and before it reads the rows it serves: what the
	// function applies reaches a replica after its walk began and before the
	// walk loads. It runs on the server's goroutine, so it reports with
	// t.Error, not t.Fatal.
	duringWalk func(run func())
}

func newReplicaPair(t *testing.T) *replicaPair {
	t.Helper()
	var mu sync.Mutex
	rows := []map[string]any{}
	var hook func()
	controlPlane := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		run := hook
		hook = nil
		mu.Unlock()
		if run != nil {
			run()
		}

		mu.Lock()
		defer mu.Unlock()
		json.NewEncoder(w).Encode(map[string]any{"status": true, "versioned": true, "result": rows})
	}))
	t.Cleanup(controlPlane.Close)

	p := &replicaPair{
		a:   auth.NewKeyStore(config.AuthConfig{}),
		b:   auth.NewKeyStore(config.AuthConfig{}),
		url: controlPlane.URL,
		serve: func(served ...map[string]any) {
			mu.Lock()
			defer mu.Unlock()
			rows = append([]map[string]any{}, served...)
		},
		duringWalk: func(run func()) {
			mu.Lock()
			defer mu.Unlock()
			hook = run
		},
	}
	p.bus = &replicaBus{subscribers: []redisstate.KeyNoticeHandlers{keyNoticeHandlers(p.b, nil)}}
	p.handlers = server.NewKeyHandlers(p.a, func(header string) (bool, bool) { return true, header == "Bearer admin-secret" })
	p.handlers.SetRevocationPublisher(p.bus)
	return p
}

// walk runs one key walk of the control plane into ks.
func (p *replicaPair) walk(t *testing.T, ks *auth.KeyStore) {
	t.Helper()
	if err := auth.SyncKeysFromControlPlane(context.Background(), p.url, "", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane: %v", err)
	}
}

// send sends a notice to replica A's admin API and returns the answer. It
// reports nothing itself, so a duringWalk function can call it.
func (p *replicaPair) send(handle func(http.ResponseWriter, *http.Request), method, query, body string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(method, "/-/keys", strings.NewReader(body))
	req.URL.RawQuery = query
	req.Header.Set("Authorization", "Bearer admin-secret")
	rec := httptest.NewRecorder()
	handle(rec, req)
	return rec
}

// notice sends a notice to replica A's admin API and wants 200.
func (p *replicaPair) notice(t *testing.T, handle func(http.ResponseWriter, *http.Request), method, query, body string) {
	t.Helper()
	if rec := p.send(handle, method, query, body); rec.Code != http.StatusOK {
		t.Fatalf("%s %s = %d %s, want 200", method, query, rec.Code, rec.Body.String())
	}
}

// versionedRow is key_k as the control plane serves it at version v.
func versionedRow(raw string, v int64, models ...string) map[string]any {
	row := map[string]any{"id": "key_k", "key_hash": auth.HashKey(raw), "sync_version": v}
	if models != nil {
		row["models"] = models
	}
	return row
}

// otherKeyRow is a second key the control plane serves at version 1, so a
// set that leaves key_k out is not empty (an empty set changes nothing).
func otherKeyRow() map[string]any {
	return map[string]any{"id": "key_other", "key_hash": auth.HashKey("sk-agentcc-other"), "sync_version": 1}
}

// B1': a disable broadcast with its version keeps a replica that heard it
// from loading the key's older row, whether the replica had the key or not.
// The row is above the version the replica had: an update it missed, read
// before the revoke.
func TestSubscriberVersionedDisableRefusesOlderWalkRow(t *testing.T) {
	const raw = "sk-agentcc-b1-broadcast"
	for name, held := range map[string]bool{"key held": true, "key not held": false} {
		t.Run(name, func(t *testing.T) {
			p := newReplicaPair(t)
			p.serve(versionedRow(raw, 1))
			p.walk(t, p.a)
			if held {
				p.walk(t, p.b)
			}

			p.notice(t, p.handlers.RevokeKey, http.MethodDelete, "key_id=key_k&sync_version=3", "")

			p.serve(versionedRow(raw, 2))
			p.walk(t, p.b)
			if k := p.b.Authenticate(raw); k != nil {
				t.Fatalf("replica B served the key disabled at 3 as %+v after a row at 2", k)
			}
		})
	}
}

// A replica that predates versions broadcasts a disable as the bare id only.
// A new replica still applies it. It keeps the version it had with the
// disable, so a row above that version, read before the revoke, could load
// it again until every replica broadcasts versions; that is accepted for the
// rollout and not asserted here.
func TestBareChannelDisableStillApplies(t *testing.T) {
	const raw = "sk-agentcc-bare"
	p := newReplicaPair(t)
	p.bus.old = true
	p.serve(versionedRow(raw, 1))
	p.walk(t, p.a)
	p.walk(t, p.b)

	p.notice(t, p.handlers.RevokeKey, http.MethodDelete, "key_id=key_k&sync_version=2", "")

	if k := p.b.Authenticate(raw); k != nil {
		t.Fatalf("replica B served the key as %+v after a bare-id disable", k)
	}
	if k := p.b.Get("key_k"); k == nil || k.Status != "revoked" {
		t.Errorf("key_k on replica B = %+v, want it kept, revoked", k)
	}
	p.serve(versionedRow(raw, 1))
	p.walk(t, p.b)
	if k := p.b.Authenticate(raw); k != nil {
		t.Errorf("replica B served the key as %+v after a row at the version it had", k)
	}
}

// P1: a versioned update one replica takes reaches the others. A replica that
// has the key takes the five fields when the update is newer, an empty list
// included; one that does not records a pending floor, so the key's older,
// wider row does not load there, and the row at the update's version does.
func TestSubscriberVersionedUpdateReachesOtherReplica(t *testing.T) {
	const raw = "sk-agentcc-p1"
	body := `{"name":"k","owner":"","models":["gpt-4o-mini"],"providers":[],"metadata":{"org_id":"org-1"}}`
	wide := func(v int64) map[string]any {
		row := versionedRow(raw, v, "gpt-4o", "o1")
		row["providers"] = []string{"openai"}
		row["metadata"] = map[string]string{"org_id": "org-1", "team": "search"}
		return row
	}
	narrowed := func(k *auth.APIKey) bool {
		return k != nil && k.Name == "k" && slices.Equal(k.AllowedModels, []string{"gpt-4o-mini"}) &&
			len(k.AllowedProviders) == 0 && len(k.Metadata) == 1 && k.Metadata["org_id"] == "org-1"
	}

	t.Run("key held", func(t *testing.T) {
		p := newReplicaPair(t)
		p.serve(wide(1))
		p.walk(t, p.a)
		p.walk(t, p.b)

		p.notice(t, p.handlers.UpdateKey, http.MethodPut, "key_id=key_k&sync_version=2", body)

		if k := p.b.Authenticate(raw); !narrowed(k) {
			t.Errorf("key_k on replica B = %+v, want the update's five fields", k)
		}
	})

	t.Run("key not held", func(t *testing.T) {
		p := newReplicaPair(t)
		p.serve(wide(1))
		p.walk(t, p.a)

		p.notice(t, p.handlers.UpdateKey, http.MethodPut, "key_id=key_k&sync_version=2", body)

		p.walk(t, p.b)
		if k := p.b.Lookup(raw); k != nil {
			t.Fatalf("replica B loaded the row below the update as %+v", k)
		}
		row := versionedRow(raw, 2, "gpt-4o-mini")
		row["name"] = "k"
		row["providers"] = []string{}
		row["metadata"] = map[string]string{"org_id": "org-1"}
		p.serve(row)
		p.walk(t, p.b)
		if k := p.b.Authenticate(raw); !narrowed(k) {
			t.Errorf("key_k on replica B = %+v, want the row at the update's version loaded", k)
		}
	})
}

// A replica loading its first key set, as at boot, hears an update broadcast
// for a key while its walk reads the page. It does not have the key yet, so it
// records a pending floor at the update's version. The walk's row at that
// version loads the key with the update's fields; a row below it, read before
// the update, does not.
func TestUpdateBroadcastDuringTheFirstWalkLetsTheRowAtItsVersionLoad(t *testing.T) {
	const raw = "sk-agentcc-first-walk"
	body := `{"name":"k","owner":"","models":["gpt-4o-mini"],"providers":[],"metadata":{"org_id":"org-1"}}`
	narrowedRow := versionedRow(raw, 5, "gpt-4o-mini")
	narrowedRow["name"] = "k"
	narrowedRow["providers"] = []string{}
	narrowedRow["metadata"] = map[string]string{"org_id": "org-1"}

	for _, tc := range []struct {
		name  string
		row   map[string]any
		loads bool
	}{
		{"row at the update's version", narrowedRow, true},
		{"row below the update's version", versionedRow(raw, 4, "gpt-4o", "o1"), false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := newReplicaPair(t)
			p.serve(versionedRow(raw, 4, "gpt-4o", "o1"))
			p.walk(t, p.a)
			p.serve(tc.row, otherKeyRow())

			var ran atomic.Bool
			p.duringWalk(func() {
				ran.Store(true)
				if rec := p.send(p.handlers.UpdateKey, http.MethodPut, "key_id=key_k&sync_version=5", body); rec.Code != http.StatusOK {
					t.Errorf("PUT sync_version=5 on replica A = %d %s, want 200", rec.Code, rec.Body.String())
				}
			})
			p.walk(t, p.b)
			if !ran.Load() {
				t.Fatal("the walk read no page")
			}

			k := p.b.Authenticate(raw)
			if !tc.loads {
				if k != nil {
					t.Errorf("replica B loaded the row below the update as %+v", k)
				}
				return
			}
			if k == nil || k.Name != "k" || !slices.Equal(k.AllowedModels, []string{"gpt-4o-mini"}) {
				t.Errorf("key_k on replica B = %+v, want the row at the update's version loaded", k)
			}
		})
	}
}

// A replica that missed a disable broadcast, as in a reconnect gap, walks
// again. While its walk reads the page, a notice for an older update of the
// key, sent before the revoke and delayed, reaches the other replica. That
// replica has the disable and changes nothing, but broadcasts the update
// (P1), and the replica that missed the disable applies it, as it is newer
// than the version it has. The walk's set no longer serves the key, so the
// walk drops it: only a create after the walk began keeps a key the set
// leaves out.
func TestWalkDropsAKeyItLeavesOutThoughAnOlderUpdateReachedItDuringTheWalk(t *testing.T) {
	const raw = "sk-agentcc-missed-disable"
	body := `{"name":"late","owner":"","models":["gpt-4o"],"providers":[],"metadata":{"org_id":"org-1"}}`
	p := newReplicaPair(t)
	p.serve(versionedRow(raw, 4, "gpt-4o"), otherKeyRow())
	p.walk(t, p.a)
	p.walk(t, p.b)

	// The control plane revokes key_k at 6. Replica A takes the disable; its
	// broadcast does not reach replica B.
	if !p.a.RevokeVersioned("key_k", 6) {
		t.Fatal("RevokeVersioned(key_k, 6) on replica A = false, want the revoke taken")
	}
	p.serve(otherKeyRow())

	var ran atomic.Bool
	p.duringWalk(func() {
		ran.Store(true)
		if rec := p.send(p.handlers.UpdateKey, http.MethodPut, "key_id=key_k&sync_version=5", body); rec.Code != http.StatusOK {
			t.Errorf("PUT sync_version=5 on replica A = %d %s, want 200", rec.Code, rec.Body.String())
		}
		if k := p.b.Get("key_k"); k == nil || k.Name != "late" {
			t.Errorf("key_k on replica B = %+v during the walk, want the update broadcast at 5 applied", k)
		}
	})
	p.walk(t, p.b)
	if !ran.Load() {
		t.Fatal("the walk read no page")
	}

	if k := p.b.Lookup(raw); k != nil {
		t.Errorf("replica B kept key_k as %+v after a walk that no longer serves it", k)
	}
	if p.b.Authenticate("sk-agentcc-other") == nil {
		t.Error("the other key in the set did not load on replica B")
	}
}

// P3: every (re)subscribe asks for one key walk, whichever order the client
// confirms the two channels in; a message is not a subscribe.
func TestResubscribeRunsOneKeyWalk(t *testing.T) {
	var walks atomic.Int32
	controlPlane := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		walks.Add(1)
		json.NewEncoder(w).Encode(map[string]any{
			"status":    true,
			"versioned": true,
			"result": []map[string]any{
				{"id": "key_a", "key_hash": auth.HashKey("sk-agentcc-a"), "sync_version": 1},
			},
		})
	}))
	t.Cleanup(controlPlane.Close)
	ks := auth.NewKeyStore(config.AuthConfig{})
	keyWalks := auth.NewKeyWalks(controlPlane.URL, "", ks)
	go keyWalks.Run(t.Context())
	h := keyNoticeHandlers(ks, keyWalks)

	subscribe := func(first, second string) {
		h.Receive(&redis.Subscription{Kind: "subscribe", Channel: first, Count: 1})
		h.Receive(&redis.Subscription{Kind: "subscribe", Channel: second, Count: 2})
	}
	expectWalks := func(want int32) {
		t.Helper()
		deadline := time.Now().Add(5 * time.Second)
		for walks.Load() < want && time.Now().Before(deadline) {
			time.Sleep(10 * time.Millisecond)
		}
		time.Sleep(150 * time.Millisecond)
		if n := walks.Load(); n != want {
			t.Fatalf("key walks = %d, want %d", n, want)
		}
	}

	subscribe(redisstate.KeyRevocationChannel, redisstate.KeyVersionedChannel)
	expectWalks(1)
	if ks.Authenticate("sk-agentcc-a") == nil {
		t.Error("the walk after subscribe did not load the key set")
	}

	subscribe(redisstate.KeyVersionedChannel, redisstate.KeyRevocationChannel)
	expectWalks(2)

	h.Receive(&redis.Message{Channel: redisstate.KeyRevocationChannel, Payload: "key_other"})
	expectWalks(2)
}
