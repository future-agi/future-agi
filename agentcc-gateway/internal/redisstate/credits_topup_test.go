package redisstate

import (
	"context"
	"errors"
	"testing"
)

func TestCreditStore_TopUpMicros_NilClient(t *testing.T) {
	cs := NewCreditStore(nil, "test:credits:topup:")
	if _, err := cs.TopUpMicros(context.Background(), "k1", 500_000, "req-1"); !errors.Is(err, ErrCreditStoreUnavailable) {
		t.Fatalf("TopUpMicros err = %v, want ErrCreditStoreUnavailable", err)
	}
	if _, err := cs.TopUpMicros(context.Background(), "k1", 0, "req-1"); err == nil {
		t.Fatal("expected error for non-positive amount")
	}
}

func TestCreditStore_Redis_TopUpMicros_IdempotentAndRefusesAbsent(t *testing.T) {
	client := skipIfNoRedis(t)
	defer client.Close()

	ctx, rdb := context.Background(), client.Redis()
	cs := NewCreditStore(client, "test:credits:topup:")
	balKey := cs.prefix + "key1"
	idemKey := balKey + ":topup:idem-1"
	rdb.Del(ctx, balKey, idemKey)
	defer rdb.Del(ctx, balKey, idemKey)

	// Absent balance must fail with ErrBalanceAbsent and must NOT create a key.
	if _, err := cs.TopUpMicros(ctx, "key1", 2_000_000, "idem-1"); !errors.Is(err, ErrBalanceAbsent) {
		t.Fatalf("TopUpMicros(absent) err = %v, want ErrBalanceAbsent", err)
	}
	if exists := rdb.Exists(ctx, balKey).Val(); exists != 0 {
		t.Fatalf("TopUpMicros(absent) created balance key in Redis")
	}

	// Seed balance and top up once.
	if !cs.SetBalance("key1", 1_000_000) {
		t.Fatal("SetBalance failed")
	}
	bal, err := cs.TopUpMicros(ctx, "key1", 2_500_000, "idem-1")
	if err != nil {
		t.Fatalf("TopUpMicros error: %v", err)
	}
	if bal != 3_500_000 {
		t.Fatalf("TopUpMicros balance = %d, want 3500000", bal)
	}

	// Repeat with the same idempotency key must NOT add twice.
	bal2, err := cs.TopUpMicros(ctx, "key1", 2_500_000, "idem-1")
	if err != nil {
		t.Fatalf("TopUpMicros retry error: %v", err)
	}
	if bal2 != 3_500_000 {
		t.Fatalf("TopUpMicros retry balance = %d, want 3500000", bal2)
	}
	if stored, ok := cs.GetBalance("key1"); !ok || stored != 3_500_000 {
		t.Fatalf("Redis stored balance = (%d, %v), want (3500000, true)", stored, ok)
	}
}
