package responses

import (
	"errors"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

func TestRedisStore_ErrorSanitizationAndCircuitOpen(t *testing.T) {
	store := NewRedisStore(nil, "test:responses:unavail:", time.Minute)
	if !store.Shared() {
		t.Fatal("expected Shared() == true")
	}

	store.redis.exec = func(func(rdb redis.UniversalClient) error) error {
		return errors.New("dial tcp 10.0.0.5:6379: resp-secret-body")
	}
	err := store.PutErr("resp_1", "org-1", []byte(`{"id":"resp_1"}`))
	var se *StoreError
	if !errors.As(err, &se) {
		t.Fatalf("PutErr error = %T (%v), want *StoreError", err, err)
	}
	if strings.Contains(se.Error(), "10.0.0.5") || strings.Contains(se.Error(), "resp-secret-body") {
		t.Errorf("StoreError leaked backend detail: %q", se.Error())
	}

	store.redis.exec = func(func(rdb redis.UniversalClient) error) error {
		return redisstate.ErrCircuitOpen
	}
	if _, err = store.GetErr("resp_1", "org-1"); !errors.As(err, &se) || !se.CircuitOpen {
		t.Fatalf("GetErr error = %v, want *StoreError with CircuitOpen=true", err)
	}
	if _, err = store.DeleteErr("resp_1", "org-1"); !errors.As(err, &se) || !se.CircuitOpen {
		t.Fatalf("DeleteErr error = %v, want *StoreError with CircuitOpen=true", err)
	}
}

func TestRedisStore_CrossReplicaOrgIsolationAndTTL(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}

	client, prefix := batchtest.RedisNamespace(t, addr)
	storeA := NewRedisStore(client, prefix+"responses:v1:", time.Hour)
	storeB := NewRedisStore(client, prefix+"responses:v1:", time.Hour)

	body := []byte(`{"id":"resp_shared","object":"response","status":"completed"}`)
	if err := storeA.PutErr("resp_shared", "org-alpha", body); err != nil {
		t.Fatalf("PutErr: %v", err)
	}

	// Replica B reads with matching org; foreign org gets nil and cannot delete.
	got, err := storeB.GetErr("resp_shared", "org-alpha")
	if err != nil || got == nil || string(got.Body) != string(body) {
		t.Fatalf("replica B GetErr = (%+v, %v)", got, err)
	}
	if foreign, err := storeB.GetErr("resp_shared", "org-beta"); err != nil || foreign != nil {
		t.Fatalf("foreign GetErr = (%v, %v), want (nil, nil)", foreign, err)
	}
	if deleted, err := storeB.DeleteErr("resp_shared", "org-beta"); err != nil || deleted {
		t.Fatalf("foreign DeleteErr = (%v, %v), want (false, nil)", deleted, err)
	}

	// Restarted replica C reads and deletes.
	storeC := NewRedisStore(client, prefix+"responses:v1:", time.Hour)
	if gotC, err := storeC.GetErr("resp_shared", "org-alpha"); err != nil || gotC == nil {
		t.Fatalf("replica C GetErr = (%v, %v)", gotC, err)
	}
	if deleted, err := storeC.DeleteErr("resp_shared", "org-alpha"); err != nil || !deleted {
		t.Fatalf("replica C DeleteErr = (%v, %v), want (true, nil)", deleted, err)
	}
	if after, err := storeA.GetErr("resp_shared", "org-alpha"); err != nil || after != nil {
		t.Fatalf("replica A GetErr after delete = (%v, %v), want (nil, nil)", after, err)
	}

	// Short TTL expiry.
	shortStore := NewRedisStore(client, prefix+"responses-ttl:v1:", 40*time.Millisecond)
	if err := shortStore.PutErr("resp_exp", "org-alpha", body); err != nil {
		t.Fatalf("PutErr short TTL: %v", err)
	}
	time.Sleep(80 * time.Millisecond)
	if expired, err := shortStore.GetErr("resp_exp", "org-alpha"); err != nil || expired != nil {
		t.Fatalf("expired GetErr = (%v, %v), want (nil, nil)", expired, err)
	}
}
