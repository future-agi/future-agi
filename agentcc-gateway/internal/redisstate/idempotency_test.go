package redisstate

import (
	"context"
	"fmt"
	"net/http"
	"os"
	"strconv"
	"sync"
	"testing"
	"time"
)

func exerciseIdempotencyStore(t *testing.T, store IdempotencyStore) {
	t.Helper()
	ctx := context.Background()
	entry, claimed, err := store.Claim(ctx, "org-one", "dsx:one", "body-one", "owner-one")
	if err != nil || !claimed || entry.State != IdempotencyInProgress {
		t.Fatalf("claim: %+v %v %v", entry, claimed, err)
	}
	entry, claimed, err = store.Claim(ctx, "org-one", "dsx:one", "body-one", "owner-two")
	if err != nil || claimed || entry.Owner != "owner-one" {
		t.Fatal("duplicate claim was admitted")
	}
	entry, claimed, err = store.Claim(ctx, "org-one", "dsx:one", "body-two", "owner-three")
	if err != nil || claimed || entry.Fingerprint != "body-one" {
		t.Fatal("body conflict replaced the first fingerprint")
	}
	if err := store.Release(ctx, "org-one", "dsx:one", "owner-two"); err != nil {
		t.Fatal(err)
	}
	entry, claimed, err = store.Claim(ctx, "org-one", "dsx:one", "body-one", "owner-four")
	if err != nil || claimed || entry.Owner != "owner-one" {
		t.Fatal("non-owner released a claim")
	}
	response := IdempotencyEntry{Status: http.StatusBadGateway, Headers: http.Header{"Content-Type": {"application/json"}}, Body: []byte(`{"error":"upstream"}`)}
	if err := store.Finish(ctx, "org-one", "dsx:one", "owner-one", response); err != nil {
		t.Fatal(err)
	}
	entry, claimed, err = store.Claim(ctx, "org-one", "dsx:one", "body-one", "owner-five")
	if err != nil || claimed || entry.State != IdempotencyFinished || entry.Status != response.Status || string(entry.Body) != string(response.Body) || entry.Headers.Get("Content-Type") != "application/json" {
		t.Fatalf("outcome not preserved: %+v %v %v", entry, claimed, err)
	}
	entry.Body[0] = 'x'
	entry.Headers.Set("Content-Type", "wrong")
	entry, _, _ = store.Claim(ctx, "org-one", "dsx:one", "body-one", "owner-six")
	if string(entry.Body) != string(response.Body) || entry.Headers.Get("Content-Type") != "application/json" {
		t.Fatal("read mutated stored response")
	}
	if err := store.Release(ctx, "org-one", "dsx:one", "owner-one"); err != nil {
		t.Fatal(err)
	}
	_, claimed, err = store.Claim(ctx, "org-one", "dsx:one", "body-one", "owner-seven")
	if err != nil || claimed {
		t.Fatal("finished outcome was released")
	}
	_, claimed, err = store.Claim(ctx, "org-two", "dsx:one", "body-one", "other-org")
	if err != nil || !claimed {
		t.Fatal("scope is not per org")
	}
	if err := store.Release(ctx, "org-two", "dsx:one", "other-org"); err != nil {
		t.Fatal(err)
	}
	_, claimed, err = store.Claim(ctx, "org-two", "dsx:one", "body-two", "retry-owner")
	if err != nil || !claimed {
		t.Fatal("released request cannot be retried")
	}

	var wg sync.WaitGroup
	var mu sync.Mutex
	winners := 0
	for i := 0; i < 16; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			_, won, err := store.Claim(ctx, "org-race", "dsx:race", "body", fmt.Sprint(i))
			if err != nil {
				t.Error(err)
			}
			if won {
				mu.Lock()
				winners++
				mu.Unlock()
			}
		}(i)
	}
	wg.Wait()
	if winners != 1 {
		t.Fatalf("atomic claim admitted %d owners", winners)
	}
}

func TestMemoryIdempotencyParity(t *testing.T) {
	exerciseIdempotencyStore(t, NewMemoryIdempotencyStore(32, time.Now))
}

func TestMemoryIdempotencyExpiryCapacityAndStaleOwner(t *testing.T) {
	now := time.Now()
	store := NewMemoryIdempotencyStore(1, func() time.Time { return now })
	ctx := context.Background()
	_, _, _ = store.Claim(ctx, "org", "dsx:a", "body", "old")
	if _, _, err := store.Claim(ctx, "org", "dsx:b", "body", "other"); err == nil {
		t.Fatal("capacity evicted an unexpired record")
	}
	now = now.Add(24*time.Hour - time.Millisecond)
	_, claimed, err := store.Claim(ctx, "org", "dsx:a", "body", "early")
	if err != nil || claimed {
		t.Fatal("claim expired early")
	}
	now = now.Add(time.Millisecond)
	_, claimed, err = store.Claim(ctx, "org", "dsx:a", "body", "new")
	if err != nil || !claimed {
		t.Fatal("claim did not expire at 24 hours")
	}
	_ = store.Release(ctx, "org", "dsx:a", "old")
	_ = store.Finish(ctx, "org", "dsx:a", "old", IdempotencyEntry{Status: 200, Body: []byte("stale")})
	entry, claimed, err := store.Claim(ctx, "org", "dsx:a", "body", "last")
	if err != nil || claimed || entry.Owner != "new" || entry.State != IdempotencyInProgress {
		t.Fatal("expired owner overwrote or deleted new claim")
	}
	store.maxBytes = 1
	_ = store.Finish(ctx, "org", "dsx:a", "new", IdempotencyEntry{Status: 200, Body: []byte("too large")})
	entry, claimed, err = store.Claim(ctx, "org", "dsx:a", "body", "last")
	if err != nil || claimed || entry.NonReplayable != "idempotency_response_not_replayable" || len(entry.Body) != 0 {
		t.Fatal("memory bound must retain a tombstone, never re-execute")
	}
}

func TestRedisIdempotencyParityAndTTL(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR is not set")
	}
	db := 0
	if value := os.Getenv("TEST_REDIS_DB"); value != "" {
		var err error
		db, err = strconv.Atoi(value)
		if err != nil || db < 0 {
			t.Fatal("invalid test Redis database")
		}
	}
	client, err := NewClient(Config{Address: addr, DB: db, Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	prefix := fmt.Sprintf("test:idem:%d:", time.Now().UnixNano())
	store := NewRedisIdempotencyStore(client, prefix)
	ctx := context.Background()
	t.Cleanup(func() {
		iter := client.Redis().Scan(ctx, 0, prefix+"*", 100).Iterator()
		for iter.Next(ctx) {
			client.Redis().Del(ctx, iter.Val())
		}
		client.Close()
	})
	exerciseIdempotencyStore(t, store)
	_, _, err = store.Claim(ctx, "ttl-org", "dsx:ttl", "body", "first")
	if err != nil {
		t.Fatal(err)
	}
	key := store.storageKey("ttl-org", "dsx:ttl")
	ttl, err := client.Redis().PTTL(ctx, key).Result()
	if err != nil || ttl > 24*time.Hour || ttl < 24*time.Hour-time.Minute {
		t.Fatalf("wrong claim TTL: %s %v", ttl, err)
	}
	// Use Redis's expiry mechanism, not a sleep, to exercise the absent path.
	if err := client.Redis().PExpire(ctx, key, -time.Millisecond).Err(); err != nil {
		t.Fatal(err)
	}
	_, won, err := store.Claim(ctx, "ttl-org", "dsx:ttl", "body", "new")
	if err != nil || !won {
		t.Fatal("expired Redis claim did not become available")
	}
	if err := client.Redis().PExpire(ctx, key, time.Hour).Err(); err != nil {
		t.Fatal(err)
	}
	_ = store.Finish(ctx, "ttl-org", "dsx:ttl", "first", IdempotencyEntry{Status: 200})
	entry, _, _ := store.Claim(ctx, "ttl-org", "dsx:ttl", "body", "third")
	if entry.Owner != "new" || entry.State != IdempotencyInProgress {
		t.Fatal("stale Redis owner replaced a newer claim")
	}
	if err := store.Finish(ctx, "ttl-org", "dsx:ttl", "new", IdempotencyEntry{Status: 200}); err != nil {
		t.Fatal(err)
	}
	ttl, err = client.Redis().PTTL(ctx, key).Result()
	if err != nil || ttl > time.Hour || ttl < time.Hour-time.Minute {
		t.Fatal("finish extended the original TTL")
	}
}
