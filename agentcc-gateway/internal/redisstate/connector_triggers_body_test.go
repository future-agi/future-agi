package redisstate

import (
	"context"
	"testing"
	"time"

	triggers "github.com/futureagi/agentcc-gateway/internal/connectortriggers"
)

var _ triggers.BodyStore = (*ConnectorTriggerStore)(nil)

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
