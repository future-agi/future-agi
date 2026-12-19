package redisstate

import (
	"bytes"
	"context"
	"reflect"
	"testing"
)

func TestTriggerRedisOrgAndEndpointIndexes(t *testing.T) {
	store, rdb := triggerRedisFixture(t)
	ctx := context.Background()
	t.Cleanup(func() {
		rdb.Del(ctx, store.orgsKey(), store.endpointKey("EP1"), store.endpointKey("EP2"))
	})

	// CompareSwap records the org durably in the org index.
	ok, err := store.CompareSwap(ctx, "org-b", nil, []byte(`{"state":1}`))
	if err != nil || !ok {
		t.Fatalf("CompareSwap org-b failed: ok=%v err=%v", ok, err)
	}
	if err := store.RecordOrg(ctx, "org-a"); err != nil {
		t.Fatalf("RecordOrg org-a failed: %v", err)
	}

	reopened := NewConnectorTriggerStore(store.client, store.prefix)
	orgs, err := reopened.ListOrgs(ctx)
	if err != nil {
		t.Fatalf("ListOrgs failed: %v", err)
	}
	wantOrgs := []string{"org-a", "org-b"}
	if !reflect.DeepEqual(orgs, wantOrgs) {
		t.Fatalf("ListOrgs = %v, want %v", orgs, wantOrgs)
	}

	// Missing endpoint returns (nil, nil).
	got, err := reopened.GetEndpoint(ctx, "EP1")
	if err != nil || got != nil {
		t.Fatalf("missing GetEndpoint = (%q, %v), want (nil, nil)", got, err)
	}

	// PutEndpoint / GetEndpoint round-trip across store instances.
	payload := []byte(`{"org":"org-a","connector_id":"gh"}`)
	if err := store.PutEndpoint(ctx, "EP1", payload); err != nil {
		t.Fatalf("PutEndpoint failed: %v", err)
	}
	got, err = reopened.GetEndpoint(ctx, "EP1")
	if err != nil || !bytes.Equal(got, payload) {
		t.Fatalf("GetEndpoint = (%q, %v), want (%q, nil)", got, err, payload)
	}

	// Oversized endpoint record is refused.
	if err := store.PutEndpoint(ctx, "EP2", bytes.Repeat([]byte("a"), maxTriggerEndpointRecordBytes+1)); err == nil {
		t.Fatal("oversized PutEndpoint unexpectedly succeeded")
	}
	if err := store.PutEndpoint(ctx, "EP2", nil); err == nil {
		t.Fatal("empty PutEndpoint unexpectedly succeeded")
	}

	// DeleteEndpoint removes record.
	if err := store.DeleteEndpoint(ctx, "EP1"); err != nil {
		t.Fatalf("DeleteEndpoint failed: %v", err)
	}
	got, err = reopened.GetEndpoint(ctx, "EP1")
	if err != nil || got != nil {
		t.Fatalf("deleted GetEndpoint = (%q, %v), want (nil, nil)", got, err)
	}

	// Nil client fails closed.
	var nilStore *ConnectorTriggerStore
	if _, err := nilStore.ListOrgs(ctx); err == nil {
		t.Fatal("nilStore.ListOrgs succeeded")
	}
	if err := nilStore.PutEndpoint(ctx, "EP1", payload); err == nil {
		t.Fatal("nilStore.PutEndpoint succeeded")
	}
}
