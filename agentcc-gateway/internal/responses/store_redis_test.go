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

func TestRedisStore_SameIDAcrossOrgsIndependent(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}

	client, prefix := batchtest.RedisNamespace(t, addr)
	store := NewRedisStore(client, prefix+"responses-iso:v1:", time.Hour)

	bodyA := []byte(`{"id":"resp_same","org":"alpha"}`)
	bodyB := []byte(`{"id":"resp_same","org":"beta"}`)
	if err := store.PutErr("resp_same", "org-alpha", bodyA); err != nil {
		t.Fatalf("PutErr alpha: %v", err)
	}
	if err := store.PutErr("resp_same", "org-beta", bodyB); err != nil {
		t.Fatalf("PutErr beta: %v", err)
	}

	gotA, err := store.GetErr("resp_same", "org-alpha")
	if err != nil || gotA == nil || string(gotA.Body) != string(bodyA) {
		t.Fatalf("GetErr alpha = (%+v, %v), want %s", gotA, err, bodyA)
	}
	gotB, err := store.GetErr("resp_same", "org-beta")
	if err != nil || gotB == nil || string(gotB.Body) != string(bodyB) {
		t.Fatalf("GetErr beta = (%+v, %v), want %s", gotB, err, bodyB)
	}
	if unscoped, err := store.GetErr("resp_same", ""); err != nil || unscoped != nil {
		t.Fatalf("GetErr unscoped = (%v, %v), want (nil, nil)", unscoped, err)
	}

	// Deleting org-beta leaves org-alpha intact.
	if deleted, err := store.DeleteErr("resp_same", "org-beta"); err != nil || !deleted {
		t.Fatalf("DeleteErr beta = (%v, %v), want (true, nil)", deleted, err)
	}
	if afterB, err := store.GetErr("resp_same", "org-beta"); err != nil || afterB != nil {
		t.Fatalf("GetErr beta after delete = (%v, %v), want (nil, nil)", afterB, err)
	}
	stillA, err := store.GetErr("resp_same", "org-alpha")
	if err != nil || stillA == nil || string(stillA.Body) != string(bodyA) {
		t.Fatalf("GetErr alpha after beta delete = (%+v, %v), want %s", stillA, err, bodyA)
	}
}

func TestRedisStore_RejectsOversizedPayloadBeforeRedisWrite(t *testing.T) {
	if DefaultMaxPayloadBytes <= 0 || DefaultMaxPayloadBytes >= 50<<20 {
		t.Fatalf("DefaultMaxPayloadBytes = %d, want positive and well below 50 MiB", DefaultMaxPayloadBytes)
	}

	store := NewRedisStore(nil, "test:responses:limit:", time.Minute)
	store.SetMaxPayloadBytes(64)

	redisCalls := 0
	store.redis.exec = func(func(rdb redis.UniversalClient) error) error {
		redisCalls++
		return nil
	}

	oversized := make([]byte, 65)
	if err := store.PutErr("resp-big", "org-1", oversized); !errors.Is(err, ErrPayloadTooLarge) {
		t.Fatalf("PutErr oversized = %v, want ErrPayloadTooLarge", err)
	}
	if ok, err := store.PutWithRefreshErr("resp-big-2", "org-1", "bind", oversized, nil); ok || !errors.Is(err, ErrPayloadTooLarge) {
		t.Fatalf("PutWithRefreshErr oversized = (%v, %v), want (false, ErrPayloadTooLarge)", ok, err)
	}
	if redisCalls != 0 {
		t.Fatalf("oversized payloads made %d Redis calls, want 0", redisCalls)
	}

	if err := store.PutErr("resp-ok", "org-1", make([]byte, 64)); err != nil {
		t.Fatalf("PutErr at exact limit = %v, want nil", err)
	}
	if redisCalls != 1 {
		t.Fatalf("in-limit payload made %d Redis calls, want 1", redisCalls)
	}
}

func TestRedisStore_RemoveOrgDropsTheCopiesInMemory(t *testing.T) {
	s := NewRedisStore(nil, "test:responses:remove:", time.Minute)
	for _, orgID := range []string{"acme", "beta"} {
		s.PutBound("resp_1", orgID, "account", nil) // no body: not sent to Redis
	}
	if removed, _, err := s.RemoveOrg("acme"); removed != 0 || err != nil {
		t.Fatalf("removed %d, %v; want 0, for the responses stay in Redis", removed, err)
	}
	if s.CanContinue("resp_1", "acme", "account") || !s.CanContinue("resp_1", "beta", "account") {
		t.Fatal("a copy of the organization is left, or another organization's is gone")
	}
}
