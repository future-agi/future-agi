package redisstate

import (
	"context"
	"errors"
	"fmt"
	"os"
	"testing"
	"time"
)

func testMCPBillingRedis(t *testing.T) (*Client, string) {
	t.Helper()
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		addr = "127.0.0.1:6379"
	}
	client, err := NewClient(Config{Address: addr, Timeout: 2 * time.Second})
	if err != nil {
		t.Skipf("skipping: Redis unavailable at %s: %v", addr, err)
	}
	prefix := fmt.Sprintf("test:mcpbill:%d:", time.Now().UnixNano())
	rdb := client.Redis()
	t.Cleanup(func() {
		ctx := context.Background()
		for _, k := range []string{
			prefix + "mcp:pending_settlements",
			prefix + "mcp:dead_settlements",
		} {
			rdb.Del(ctx, k)
		}
		client.Close()
	})
	return client, prefix
}

func TestMCPPendingSettlementStore_SaveDeadLetterAndOpenBreaker(t *testing.T) {
	client, prefix := testMCPBillingRedis(t)
	store := NewMCPPendingSettlementStore(client, prefix)
	ctx := context.Background()

	if err := store.Save(ctx, "org1\x00hold1", []byte(`{"hold_id":"hold1"}`)); err != nil {
		t.Fatalf("Save: %v", err)
	}
	n, err := store.Len(ctx)
	if err != nil || n != 1 {
		t.Fatalf("Len = (%d, %v), want (1, nil)", n, err)
	}
	if err := store.DeadLetter(ctx, "org1\x00hold1", []byte(`{"hold_id":"hold1","reason":"max_attempts"}`)); err != nil {
		t.Fatalf("DeadLetter: %v", err)
	}
	if err := store.Delete(ctx, "org1\x00hold1"); err != nil {
		t.Fatalf("Delete: %v", err)
	}
	n, err = store.Len(ctx)
	if err != nil || n != 0 {
		t.Fatalf("Len after delete = (%d, %v), want (0, nil)", n, err)
	}
	dn, err := store.DeadLetterLen(ctx)
	if err != nil || dn != 1 {
		t.Fatalf("DeadLetterLen = (%d, %v), want (1, nil)", dn, err)
	}
	dls, err := store.DeadLetters(ctx)
	if err != nil || len(dls) != 1 || dls["org1\x00hold1"] == "" {
		t.Fatalf("DeadLetters = (%+v, %v)", dls, err)
	}
	// Dead-letter key must have no TTL (TTL == -1).
	ttl, err := client.Redis().TTL(ctx, prefix+"mcp:dead_settlements").Result()
	if err != nil || ttl != -1 {
		t.Fatalf("dead-letter TTL = (%v, %v), want (-1, nil)", ttl, err)
	}

	// Open breaker must fail Len/DeadLetter with ErrCircuitOpen rather than returning 0, nil.
	closedStore := NewMCPPendingSettlementStore(openBreakerClient(t), prefix)
	if _, err := closedStore.Len(ctx); !errors.Is(err, ErrCircuitOpen) {
		t.Fatalf("closedStore.Len err = %v, want ErrCircuitOpen", err)
	}
	if err := closedStore.DeadLetter(ctx, "k", []byte(`{}`)); !errors.Is(err, ErrCircuitOpen) {
		t.Fatalf("closedStore.DeadLetter err = %v, want ErrCircuitOpen", err)
	}
}
