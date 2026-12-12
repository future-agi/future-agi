package files

import (
	"bytes"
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
	store := NewRedisStore(nil, "test:files:unavail:")
	if !store.Shared() {
		t.Fatal("expected Shared() == true")
	}

	store.redis.exec = func(func(rdb redis.UniversalClient) error) error {
		return errors.New("dial tcp 10.0.0.5:6379: secret-file-id")
	}
	_, err := store.UploadErr("org-1", "data.jsonl", "batch", []byte("line1"))
	var se *StoreError
	if !errors.As(err, &se) {
		t.Fatalf("UploadErr error = %T (%v), want *StoreError", err, err)
	}
	if strings.Contains(se.Error(), "10.0.0.5") || strings.Contains(se.Error(), "secret-file-id") {
		t.Errorf("StoreError leaked backend detail: %q", se.Error())
	}

	store.redis.exec = func(func(rdb redis.UniversalClient) error) error {
		return redisstate.ErrCircuitOpen
	}
	if _, err = store.GetErr("file-1", "org-1"); !errors.As(err, &se) || !se.CircuitOpen {
		t.Fatalf("GetErr error = %v, want *StoreError with CircuitOpen=true", err)
	}
	if _, err = store.ListErr("org-1", ""); !errors.As(err, &se) || !se.CircuitOpen {
		t.Fatalf("ListErr error = %v, want *StoreError with CircuitOpen=true", err)
	}
	if _, err = store.DeleteErr("file-1", "org-1"); !errors.As(err, &se) || !se.CircuitOpen {
		t.Fatalf("DeleteErr error = %v, want *StoreError with CircuitOpen=true", err)
	}
}

func TestRedisStore_CrossReplicaCRUDOrgIsolationAndTTL(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}

	client, prefix := batchtest.RedisNamespace(t, addr)
	storeA := NewRedisStore(client, prefix+"files:v1:")
	storeB := NewRedisStore(client, prefix+"files:v1:")

	payload := []byte{0x00, 0x01, 'h', 'e', 'l', 'l', 'o', 0xff}
	meta, err := storeA.UploadErr("org-alpha", "input.bin", "batch", payload)
	if err != nil || meta == nil {
		t.Fatalf("UploadErr = (%v, %v)", meta, err)
	}

	// Read from replica B (same org).
	got, err := storeB.GetErr(meta.ID, "org-alpha")
	if err != nil || got == nil {
		t.Fatalf("replica B GetErr = (%v, %v)", got, err)
	}
	if !bytes.Equal(got.Content, payload) || got.Meta.Filename != "input.bin" {
		t.Errorf("content/meta mismatch: %+v", got)
	}

	// Foreign org cannot read, list, or delete.
	if foreign, err := storeB.GetErr(meta.ID, "org-beta"); err != nil || foreign != nil {
		t.Fatalf("foreign GetErr = (%v, %v), want (nil, nil)", foreign, err)
	}
	if foreignList, err := storeB.ListErr("org-beta", ""); err != nil || len(foreignList) != 0 {
		t.Fatalf("foreign ListErr = (%v, %v), want empty", foreignList, err)
	}
	if deleted, err := storeB.DeleteErr(meta.ID, "org-beta"); err != nil || deleted {
		t.Fatalf("foreign DeleteErr = (%v, %v), want (false, nil)", deleted, err)
	}

	// Replica B lists and filters by purpose.
	list, err := storeB.ListErr("org-alpha", "batch")
	if err != nil || len(list) != 1 || list[0].ID != meta.ID {
		t.Fatalf("ListErr(org-alpha, batch) = (%+v, %v)", list, err)
	}
	if otherPurpose, err := storeB.ListErr("org-alpha", "assistants"); err != nil || len(otherPurpose) != 0 {
		t.Fatalf("ListErr(org-alpha, assistants) = (%+v, %v), want empty", otherPurpose, err)
	}

	// Replica C (restarted replica) still sees file, then deletes it.
	storeC := NewRedisStore(client, prefix+"files:v1:")
	if storeC.Count() != 1 {
		t.Fatalf("storeC.Count() = %d, want 1", storeC.Count())
	}
	if deleted, err := storeC.DeleteErr(meta.ID, "org-alpha"); err != nil || !deleted {
		t.Fatalf("storeC DeleteErr = (%v, %v), want (true, nil)", deleted, err)
	}
	if after, err := storeA.GetErr(meta.ID, "org-alpha"); err != nil || after != nil {
		t.Fatalf("storeA GetErr after delete = (%v, %v), want (nil, nil)", after, err)
	}

	// Short TTL expiry + stale index pruning.
	shortStore := NewRedisStoreWithTTL(client, prefix+"files-ttl:v1:", 40*time.Millisecond)
	expMeta, err := shortStore.UploadErr("org-alpha", "temp.txt", "batch", []byte("temp"))
	if err != nil {
		t.Fatalf("UploadErr short TTL: %v", err)
	}
	time.Sleep(80 * time.Millisecond)
	if got, err := shortStore.GetErr(expMeta.ID, "org-alpha"); err != nil || got != nil {
		t.Fatalf("expired GetErr = (%v, %v), want (nil, nil)", got, err)
	}
	if list, err := shortStore.ListErr("org-alpha", ""); err != nil || len(list) != 0 {
		t.Fatalf("expired ListErr = (%+v, %v), want empty", list, err)
	}
}
