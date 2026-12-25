package redisstate

import (
	"context"
	"errors"
	"slices"
	"testing"
	"time"

	triggers "github.com/futureagi/agentcc-gateway/internal/connectortriggers"
)

var (
	_ triggers.BodyStore  = (*ConnectorTriggerStore)(nil)
	_ triggers.OrgRemover = (*ConnectorTriggerStore)(nil)
)

// An organization that is erased leaves nothing: no event that waits, no
// trigger, no address of one and no entry in the list of organizations.
func TestTriggerRedisRemoveOrg(t *testing.T) {
	store, rdb := triggerRedisFixture(t)
	ctx := context.Background()
	service, endpoint := triggerRedisService(t, store)
	keep := func(org, id string) {
		t.Helper()
		if err := service.Update(ctx, org, func(state *triggers.State) error {
			state.Jobs[id] = triggers.Job{ID: id, Org: org, SubscriptionID: "sub-0"}
			return nil
		}); err != nil {
			t.Fatal(err)
		}
		if err := store.PutBody(ctx, org, id, "sealed", time.Hour); err != nil {
			t.Fatal(err)
		}
	}
	keep(endpoint.Org, "event-1")
	keep(endpoint.Org, "event-2")
	keep("org-b", "event-1")
	for _, id := range []string{endpoint.ID, "endpoint-b"} {
		if err := store.PutEndpoint(ctx, id, []byte("{}")); err != nil {
			t.Fatal(err)
		}
	}
	t.Cleanup(func() {
		rdb.Del(ctx, store.orgsKey(), store.endpointKey(endpoint.ID), store.endpointKey("endpoint-b"), store.bodyKey("org-b", "event-1"))
	})
	left := func() (keys []string) {
		t.Helper()
		all := []string{store.key("org-a"), store.endpointKey(endpoint.ID)}
		for _, id := range []string{"event-1", "event-2", "event-3"} {
			all = append(all, store.bodyKey("org-a", id))
		}
		for _, key := range all {
			if rdb.Exists(ctx, key).Val() != 0 {
				keys = append(keys, key)
			}
		}
		return keys
	}

	// A call that fails leaves what is needed to repeat it.
	if err := store.RemoveOrg(ctx, "org-a", func([]byte) (jobs, endpoints []string, err error) { return nil, nil, errors.New("unreadable") }); err == nil || len(left()) != 4 {
		t.Fatalf("a snapshot that cannot be read: %v, left %d", err, len(left()))
	}
	// An event that comes in during the call goes as well.
	added := false
	interrupted := &triggers.Service{Store: removeHook{store, func() {
		if !added {
			added = true
			keep("org-a", "event-3")
		}
	}}}
	if n, err := interrupted.RemoveOrg(ctx, "org-a"); err != nil || n != 3 || !added || len(left()) != 0 {
		t.Fatalf("removed %d, %v, left %v", n, err, left())
	}
	if orgs, err := store.ListOrgs(ctx); err != nil || !slices.Equal(orgs, []string{"org-b"}) {
		t.Fatalf("organizations=%v %v", orgs, err)
	}
	// The other organization keeps its own.
	state, err := service.Snapshot(ctx, "org-b")
	if err != nil || len(state.Jobs) != 1 || rdb.Exists(ctx, store.bodyKey("org-b", "event-1"), store.endpointKey("endpoint-b")).Val() != 2 {
		t.Fatalf("the other organization: %+v %v", state, err)
	}
	// Again, and for one that never had a trigger.
	for _, org := range []string{"org-a", "org-never"} {
		if n, err := service.RemoveOrg(ctx, org); err != nil || n != 0 {
			t.Fatalf("%s: %d %v", org, n, err)
		}
	}
	// Without Redis nothing is kept, so there is nothing to remove.
	if n, err := (&triggers.Service{Store: NewConnectorTriggerStore(nil, "")}).RemoveOrg(ctx, "org-a"); err != nil || n != 0 {
		t.Fatalf("without Redis: %d %v", n, err)
	}
}

// removeHook runs before the ids of a snapshot are given.
type removeHook struct {
	*ConnectorTriggerStore
	before func()
}

func (h removeHook) RemoveOrg(ctx context.Context, org string, ids func([]byte) (jobs, endpoints []string, err error)) error {
	return h.ConnectorTriggerStore.RemoveOrg(ctx, org, func(snapshot []byte) ([]string, []string, error) {
		h.before()
		return ids(snapshot)
	})
}

func TestTriggerRedisWaitingBodies(t *testing.T) {
	store, rdb := triggerRedisFixture(t)
	ctx := context.Background()
	if body, err := store.GetBody(ctx, "org-a", "event-1"); err != nil || body != "" {
		t.Fatalf("missing body=%q %v", body, err)
	}
	for org, body := range map[string]string{"org-a": "sealed-a", "org-b": "sealed-b"} {
		if err := store.PutBody(ctx, org, "event-1", body, time.Hour); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { rdb.Del(ctx, store.bodyKey(org, "event-1")) })
	}
	if ttl := rdb.PTTL(ctx, store.bodyKey("org-a", "event-1")).Val(); ttl <= 0 || ttl > time.Hour {
		t.Fatalf("a body is kept for %v", ttl)
	}
	if body, err := store.GetBody(ctx, "org-a", "event-1"); err != nil || body != "sealed-a" {
		t.Fatalf("body=%q %v", body, err)
	}
	if err := store.DeleteBodies(ctx, "org-a", "event-1", "event-2"); err != nil {
		t.Fatal(err)
	}
	if body, _ := store.GetBody(ctx, "org-a", "event-1"); body != "" {
		t.Fatal("a deleted body is still there")
	}
	if body, _ := store.GetBody(ctx, "org-b", "event-1"); body != "sealed-b" {
		t.Fatal("the body of another organization is gone")
	}
	if err := store.PutBody(ctx, "org-a", "event-1", "sealed", 0); err == nil {
		t.Fatal("a body without an end was kept")
	}
}
