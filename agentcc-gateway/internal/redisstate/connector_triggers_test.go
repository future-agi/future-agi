package redisstate

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	triggers "github.com/futureagi/agentcc-gateway/internal/connectortriggers"
	"github.com/redis/go-redis/v9"
)

func triggerRedisFixture(t *testing.T) (*ConnectorTriggerStore, redis.UniversalClient) {
	t.Helper()
	shared, rdb, prefix := managedTestStore(t)
	store := NewConnectorTriggerStore(shared.client, prefix)
	t.Cleanup(func() { rdb.Del(context.Background(), store.key("org-a"), store.key("org-b")) })
	return store, rdb
}

type triggerTestCodec struct{}

func (triggerTestCodec) Seal(purpose string, raw []byte, ttl time.Duration) (string, error) {
	if purpose != "connector_trigger" || ttl <= 0 {
		return "", errors.New("wrong state purpose or TTL")
	}
	return string(raw), nil // synthetic test double, not encryption
}
func (triggerTestCodec) Open(_ string, token string) ([]byte, error) { return []byte(token), nil }

func triggerRedisService(t *testing.T, store *ConnectorTriggerStore) (*triggers.Service, triggers.Endpoint) {
	t.Helper()
	s := &triggers.Service{Store: store, Codec: triggerTestCodec{}, Now: func() time.Time { return time.Date(2026, 1, 2, 3, 4, 5, 0, time.UTC) }}
	ep := triggers.Endpoint{Org: "org-a", Account: "account", ConnectorID: "connection", ProviderID: "fixture", ID: "endpoint", KeyEpoch: "epoch", Event: "issue.created"}
	err := s.Update(context.Background(), ep.Org, func(state *triggers.State) error {
		state.Endpoints[ep.ID] = ep
		for i := range 3 {
			id := fmt.Sprintf("sub-%d", i)
			state.Subscriptions[id] = triggers.SubscriptionRecord{DTO: triggers.Subscription{ID: id, ConnectorID: ep.ConnectorID, Event: ep.Event, Enabled: i != 2, CreatedAt: s.Now()},
				Scope: triggers.Scope{Org: ep.Org, Agent: "agent", Actor: "user"}, Binding: triggers.Binding{Endpoint: ep, Agent: "agent", Active: true}, Version: 1}
		}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	return s, ep
}
func triggerRedisEvent(id, data string) triggers.VerifiedEvent {
	hash := sha256.Sum256([]byte(data))
	return triggers.VerifiedEvent{ID: id, Digest: hex.EncodeToString(hash[:]), Envelope: []byte(`{"event":"issue.created","connectorId":"connection","occurredAt":"2026-01-02T03:04:05Z","data":` + data + `}`)}
}

func TestTriggerRedisAcceptOnce(t *testing.T) {
	store, _ := triggerRedisFixture(t)
	s, endpoint := triggerRedisService(t, store)
	ctx := context.Background()
	event := triggerRedisEvent("delivery-1", `{"team":"alpha"}`)
	var accepted, duplicates atomic.Int32
	var wg sync.WaitGroup
	for range 32 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			ids, duplicate, err := s.Accept(ctx, endpoint, event)
			if err != nil {
				t.Error(err)
				return
			}
			if duplicate {
				duplicates.Add(1)
				if len(ids) != 0 {
					t.Error("duplicate returned fresh delivery IDs")
				}
			} else {
				accepted.Add(1)
				if len(ids) != 2 {
					t.Errorf("fanout=%d, want two enabled subscribers", len(ids))
				}
			}
		}()
	}
	wg.Wait()
	if accepted.Load() != 1 || duplicates.Load() != 31 {
		t.Fatalf("accepted=%d duplicates=%d", accepted.Load(), duplicates.Load())
	}
	reopened := &triggers.Service{Store: NewConnectorTriggerStore(store.client, store.prefix), Codec: triggerTestCodec{}, Now: s.Now}
	ids, duplicate, err := reopened.Accept(ctx, endpoint, event)
	if err != nil || !duplicate || len(ids) != 0 {
		t.Fatalf("reopened duplicate=%v %v %v", ids, duplicate, err)
	}
	state, err := reopened.Snapshot(ctx, endpoint.Org)
	if err != nil || len(state.Jobs) != 2 || len(state.Replays) != 1 {
		t.Fatalf("atomic state=%+v %v", state, err)
	}
	seen := map[string]bool{}
	for _, job := range state.Jobs {
		if seen[job.SubscriptionID] {
			t.Fatal("multiple jobs for one subscriber")
		}
		seen[job.SubscriptionID] = true
		if body, err := reopened.OpenJob(job); err != nil || !bytes.Equal(body, event.Envelope) {
			t.Fatalf("pending payload lost after reopen: %s %v", body, err)
		}
	}
	_, _, err = reopened.Accept(ctx, endpoint, triggerRedisEvent(event.ID, `{"team":"beta"}`))
	var conflict *triggers.Error
	if !errors.As(err, &conflict) || conflict.Status != 409 || conflict.Code != "event_conflict" {
		t.Fatalf("changed bytes error=%v", err)
	}
}

func TestTriggerRedisFailureCommitsNeitherReplayNorJobs(t *testing.T) {
	store, rdb := triggerRedisFixture(t)
	s, endpoint := triggerRedisService(t, store)
	ctx := context.Background()
	before, err := store.Load(ctx, endpoint.Org)
	if err != nil {
		t.Fatal(err)
	}
	// Redis wrong-type errors must occur before the single snapshot replacement.
	if err := rdb.Del(ctx, store.key(endpoint.Org)).Err(); err != nil {
		t.Fatal(err)
	}
	if err := rdb.LPush(ctx, store.key(endpoint.Org), "synthetic wrong type").Err(); err != nil {
		t.Fatal(err)
	}
	if _, _, err := s.Accept(ctx, endpoint, triggerRedisEvent("id", `{}`)); err == nil {
		t.Fatal("storage failure was acknowledged")
	}
	if got := rdb.Type(ctx, store.key(endpoint.Org)).Val(); got != "list" {
		t.Fatalf("failed transaction changed key type to %s", got)
	}
	if err := rdb.Del(ctx, store.key(endpoint.Org)).Err(); err != nil {
		t.Fatal(err)
	}
	if err := rdb.Set(ctx, store.key(endpoint.Org), before, 0).Err(); err != nil {
		t.Fatal(err)
	}
	ids, duplicate, err := s.Accept(ctx, endpoint, triggerRedisEvent("id", `{}`))
	if err != nil || duplicate || len(ids) != 2 {
		t.Fatalf("failed event consumed: %v %v %v", ids, duplicate, err)
	}
	raw, err := store.Load(ctx, endpoint.Org)
	if err != nil {
		t.Fatal(err)
	}
	if changed, err := store.CompareSwap(ctx, endpoint.Org, raw, bytes.Repeat([]byte("x"), triggers.MaxStateBytes+1)); err == nil || changed {
		t.Fatal("oversized state committed")
	}
	after, err := store.Load(ctx, endpoint.Org)
	if err != nil || !bytes.Equal(raw, after) {
		t.Fatal("size refusal changed state", err)
	}
	if changed, err := store.CompareSwap(ctx, endpoint.Org, before, []byte(`{}`)); err != nil || changed {
		t.Fatal("stale writer replaced state", err)
	}
}

func TestTriggerRedisDigestReplayAndTenantIsolation(t *testing.T) {
	store, _ := triggerRedisFixture(t)
	s, ep := triggerRedisService(t, store)
	ctx := context.Background()
	event := triggerRedisEvent("github-header-1", `{"payload":"same bytes"}`)
	event.DigestReplay = true
	if ids, duplicate, err := s.Accept(ctx, ep, event); err != nil || duplicate || len(ids) != 2 {
		t.Fatalf("first=%v %v %v", ids, duplicate, err)
	}
	event.ID = "github-header-2"
	if ids, duplicate, err := s.Accept(ctx, ep, event); err != nil || !duplicate || len(ids) != 0 {
		t.Fatalf("altered header replay=%v %v %v", ids, duplicate, err)
	}
	reopened := &triggers.Service{Store: NewConnectorTriggerStore(store.client, store.prefix), Codec: triggerTestCodec{}, Now: s.Now}
	conflicting := triggerRedisEvent(event.ID, `{"payload":"different bytes"}`)
	conflicting.DigestReplay = true
	if ids, duplicate, err := reopened.Accept(ctx, ep, conflicting); err == nil || duplicate || len(ids) != 0 {
		t.Fatalf("acknowledged alias accepted changed bytes after reopen: %v %v %v", ids, duplicate, err)
	} else {
		var conflict *triggers.Error
		if !errors.As(err, &conflict) || conflict.Status != 409 || conflict.Code != "event_conflict" {
			t.Fatalf("alias conflict=%v", err)
		}
	}
	state, err := reopened.Snapshot(ctx, ep.Org)
	if err != nil || len(state.Jobs) != 2 || len(state.Replays) != 3 {
		t.Fatalf("alias changed fanout or lost reservation: %+v %v", state, err)
	}
	if err := s.Update(ctx, "org-b", func(state *triggers.State) error {
		other := ep
		other.Org = "org-b"
		state.Endpoints[other.ID] = other
		state.Subscriptions["sub-0"] = triggers.SubscriptionRecord{DTO: triggers.Subscription{ID: "sub-0", ConnectorID: other.ConnectorID, Event: other.Event, Enabled: true}, Scope: triggers.Scope{Org: other.Org, Agent: "agent"}, Binding: triggers.Binding{Endpoint: other, Active: true}, Version: 1}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	other := ep
	other.Org = "org-b"
	ids, duplicate, err := s.Accept(ctx, other, event)
	if err != nil || duplicate || len(ids) != 1 {
		t.Fatalf("org B collided with A: %v %v %v", ids, duplicate, err)
	}
	for _, mutate := range []func(*triggers.Endpoint){func(e *triggers.Endpoint) { e.Account = "other" }, func(e *triggers.Endpoint) { e.KeyEpoch = "other" }, func(e *triggers.Endpoint) { e.ID = "missing" }} {
		bad := ep
		mutate(&bad)
		if _, _, err := s.Accept(ctx, bad, triggerRedisEvent("fresh", `{}`)); err == nil {
			t.Fatal("unbound endpoint accepted")
		}
	}
	for _, pair := range [][2]string{{"a:b", "a"}, {"{org-a}", "org-a"}, {"org-a", "org-b"}} {
		if store.key(pair[0]) == store.key(pair[1]) {
			t.Fatal("tenant key collision")
		}
	}
	key := store.key("org-a")
	if strings.Count(key, "{") != 1 || strings.Count(key, "}") != 1 {
		t.Fatalf("not a single hash-tagged key: %s", key)
	}
}

func TestTriggerRedisCASPreservesConcurrentState(t *testing.T) {
	store, _ := triggerRedisFixture(t)
	s, ep := triggerRedisService(t, store)
	ctx := context.Background()
	var wg sync.WaitGroup
	for i := range 24 {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			if _, _, err := s.Accept(ctx, ep, triggerRedisEvent(fmt.Sprint(i), fmt.Sprintf(`{"n":%d}`, i))); err != nil {
				t.Error(err)
			}
		}(i)
	}
	wg.Wait()
	raw, err := store.Load(ctx, ep.Org)
	if err != nil {
		t.Fatal(err)
	}
	var state triggers.State
	if err := json.Unmarshal(raw, &state); err != nil {
		t.Fatal(err)
	}
	if len(state.Replays) != 24 || len(state.Jobs) != 48 {
		t.Fatalf("lost updates: replays=%d jobs=%d", len(state.Replays), len(state.Jobs))
	}
}
