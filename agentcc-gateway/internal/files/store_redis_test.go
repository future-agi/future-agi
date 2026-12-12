package files

import (
	"bytes"
	"encoding/json"
	"errors"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
	"github.com/futureagi/agentcc-gateway/internal/models"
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

// A shared store refuses a file over its per-file limit before touching Redis,
// so the default limit holds even with no Redis behind the store.
func TestRedisStore_DefaultLimitRefusesLargeFileWithoutRedis(t *testing.T) {
	store := NewRedisStore(nil, "test:files:limit:")
	if got := store.Limits(); got != DefaultSharedLimits {
		t.Fatalf("Limits() = %+v, want %+v", got, DefaultSharedLimits)
	}
	if DefaultSharedLimits.MaxFileBytes <= 0 || DefaultSharedLimits.MaxFileBytes > 16<<20 {
		t.Fatalf("default per-file limit %d is not a few MB", DefaultSharedLimits.MaxFileBytes)
	}
	calls := 0
	store.redis.exec = func(func(rdb redis.UniversalClient) error) error {
		calls++
		return nil
	}
	_, err := store.UploadErr("org-1", "big.bin", "batch", make([]byte, DefaultSharedLimits.MaxFileBytes+1))
	if !errors.Is(err, ErrFileTooLarge) {
		t.Fatalf("UploadErr over the limit = %v, want ErrFileTooLarge", err)
	}
	if calls != 0 {
		t.Fatalf("an oversized upload made %d Redis calls, want 0", calls)
	}
	if got := NewStore().Limits(); got != (SharedLimits{}) {
		t.Fatalf("in-memory store Limits() = %+v, want none", got)
	}
}

func TestRedisStore_SharedLimitsCapFileSizeAndOrgBytes(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}

	client, prefix := batchtest.RedisNamespace(t, addr)
	// A file counts its content and the metadata stored with it. Every file
	// below has a 5-character name (6 in the expiry part) and purpose "batch".
	s10, s5 := storedSize(t, 10, "a.bin"), storedSize(t, 5, "a.bin")
	store := NewRedisStoreWithLimits(client, prefix+"files:v1:", time.Hour, SharedLimits{MaxFileBytes: 10, MaxOrgBytes: 2*s10 + s5})
	listCount := func(org string) int {
		t.Helper()
		list, err := store.ListErr(org, "")
		if err != nil {
			t.Fatalf("ListErr(%s): %v", org, err)
		}
		return len(list)
	}

	if _, err := store.UploadErr("org-a", "big.bin", "batch", make([]byte, 11)); !errors.Is(err, ErrFileTooLarge) {
		t.Fatalf("11-byte upload = %v, want ErrFileTooLarge", err)
	}
	first, err := store.UploadErr("org-a", "a.bin", "batch", make([]byte, 10))
	if err != nil {
		t.Fatalf("first upload: %v", err)
	}
	if _, err := store.UploadErr("org-a", "b.bin", "batch", make([]byte, 10)); err != nil {
		t.Fatalf("second upload: %v", err)
	}
	// Two 10-byte files counted: a third does not fit, and nothing is stored.
	if _, err := store.UploadErr("org-a", "c.bin", "batch", make([]byte, 10)); !errors.Is(err, ErrOrgStorageFull) {
		t.Fatalf("upload over the org quota = %v, want ErrOrgStorageFull", err)
	}
	if n := listCount("org-a"); n != 2 {
		t.Fatalf("org-a has %d files after a refused upload, want 2", n)
	}
	// Each organization has its own quota.
	if _, err := store.UploadErr("org-b", "c.bin", "batch", make([]byte, 10)); err != nil {
		t.Fatalf("org-b upload: %v", err)
	}
	// Exactly filling the quota is allowed.
	if _, err := store.UploadErr("org-a", "d.bin", "batch", make([]byte, 5)); err != nil {
		t.Fatalf("upload that fills the quota exactly: %v", err)
	}
	// Deleting a file gives its bytes back.
	if deleted, err := store.DeleteErr(first.ID, "org-a"); err != nil || !deleted {
		t.Fatalf("DeleteErr = (%v, %v), want (true, nil)", deleted, err)
	}
	if _, err := store.UploadErr("org-a", "e.bin", "batch", make([]byte, 10)); err != nil {
		t.Fatalf("upload after a delete: %v", err)
	}

	// An expired file stops counting even while the org's usage keys live on.
	// t2 is uploaded half-way through t1's TTL, which keeps the usage keys
	// alive past t1's expiry, so only pruning t1 can make room for t4.
	const ttl = 3 * time.Second
	short := NewRedisStoreWithLimits(client, prefix+"files-quota-ttl:v1:", ttl,
		SharedLimits{MaxFileBytes: 10, MaxOrgBytes: storedSize(t, 10, "t1.bin") + storedSize(t, 5, "t1.bin")})
	if _, err := short.UploadErr("org-a", "t1.bin", "batch", make([]byte, 10)); err != nil {
		t.Fatalf("t1 upload: %v", err)
	}
	time.Sleep(ttl / 2)
	if _, err := short.UploadErr("org-a", "t2.bin", "batch", make([]byte, 5)); err != nil {
		t.Fatalf("t2 upload: %v", err)
	}
	if _, err := short.UploadErr("org-a", "t3.bin", "batch", make([]byte, 10)); !errors.Is(err, ErrOrgStorageFull) {
		t.Fatalf("t3 upload with t1 and t2 counted = %v, want ErrOrgStorageFull", err)
	}
	time.Sleep(ttl * 3 / 4) // t1 has expired; t2 and the usage keys have not.
	if _, err := short.UploadErr("org-a", "t4.bin", "batch", make([]byte, 10)); err != nil {
		t.Fatalf("t4 upload after t1 expired = %v, want room from t1's bytes", err)
	}
}

// storedSize is what a shared store counts for a file of n bytes named
// filename with purpose "batch": its content and its metadata as stored.
func storedSize(t *testing.T, n int, filename string) int64 {
	t.Helper()
	meta, err := json.Marshal(models.FileObject{
		ID: "file-" + strings.Repeat("0", 24), Object: "file", Bytes: n,
		CreatedAt: time.Now().Unix(), Filename: filename, Purpose: "batch", Status: "uploaded",
	})
	if err != nil {
		t.Fatal(err)
	}
	return int64(n + len(meta))
}

// The metadata stored with a file reaches Redis only within its bound, and
// the quota counts it: an upload whose filename and purpose are too long is
// refused before any Redis call, and a file whose metadata alone is over the
// quota is not stored.
func TestRedisStore_MetadataIsBoundedAndCounted(t *testing.T) {
	store := NewRedisStore(nil, "test:files:meta:")
	calls := 0
	store.redis.exec = func(func(rdb redis.UniversalClient) error) error {
		calls++
		return nil
	}
	if _, err := store.UploadErr("org-1", strings.Repeat("n", maxSharedMetadataBytes), "batch", nil); !errors.Is(err, ErrFileTooLarge) {
		t.Fatalf("upload with an oversized filename = %v, want ErrFileTooLarge", err)
	}
	if _, err := store.UploadErr("org-1", "a.bin", strings.Repeat("p", maxSharedMetadataBytes), nil); !errors.Is(err, ErrFileTooLarge) {
		t.Fatalf("upload with an oversized purpose = %v, want ErrFileTooLarge", err)
	}
	if calls != 0 {
		t.Fatalf("oversized metadata made %d Redis calls, want 0", calls)
	}

	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	client, prefix := batchtest.RedisNamespace(t, addr)
	// A quota one byte short of an empty file's metadata: counting content
	// alone would store it.
	quota := storedSize(t, 0, "empty.bin") - 1
	shared := NewRedisStoreWithLimits(client, prefix+"files-meta:v1:", time.Hour, SharedLimits{MaxFileBytes: 10, MaxOrgBytes: quota})
	if _, err := shared.UploadErr("org-a", "empty.bin", "batch", nil); !errors.Is(err, ErrOrgStorageFull) {
		t.Fatalf("empty file whose metadata exceeds the quota = %v, want ErrOrgStorageFull", err)
	}
	if list, err := shared.ListErr("org-a", ""); err != nil || len(list) != 0 {
		t.Fatalf("ListErr after the refused upload = (%v, %v), want empty", list, err)
	}
}

// A write that fails after its bytes were reserved gives them back: with a
// quota for exactly one file, a failed upload leaves room for the next one.
func TestRedisStore_FailedWriteReleasesItsReservation(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	client, prefix := batchtest.RedisNamespace(t, addr)
	store := NewRedisStoreWithLimits(client, prefix+"files-fail:v1:", time.Hour, SharedLimits{MaxFileBytes: 10, MaxOrgBytes: storedSize(t, 10, "a.bin")})

	// Fail the write that follows the reservation; everything else (the
	// reservation, the release and the rollback) reaches Redis.
	calls := 0
	store.redis.exec = func(fn func(rdb redis.UniversalClient) error) error {
		calls++
		if calls == 2 {
			return errors.New("injected write failure")
		}
		return client.Do(fn)
	}
	if _, err := store.UploadErr("org-a", "a.bin", "batch", make([]byte, 10)); err == nil {
		t.Fatal("upload with a failing write succeeded")
	}
	store.redis.exec = client.Do
	if _, err := store.UploadErr("org-a", "b.bin", "batch", make([]byte, 10)); err != nil {
		t.Fatalf("upload after a failed one = %v, want the failed upload's bytes given back", err)
	}

	// A reservation whose reply is lost: the script runs in Redis but the
	// call reports an error. Its bytes are given back too.
	lost := NewRedisStoreWithLimits(client, prefix+"files-lost:v1:", time.Hour, SharedLimits{MaxFileBytes: 10, MaxOrgBytes: storedSize(t, 10, "a.bin")})
	calls = 0
	lost.redis.exec = func(fn func(rdb redis.UniversalClient) error) error {
		calls++
		if calls == 1 {
			_ = client.Do(fn)
			return errors.New("injected lost reply")
		}
		return client.Do(fn)
	}
	if _, err := lost.UploadErr("org-a", "a.bin", "batch", make([]byte, 10)); err == nil {
		t.Fatal("upload with a lost reservation reply succeeded")
	}
	lost.redis.exec = client.Do
	if _, err := lost.UploadErr("org-a", "b.bin", "batch", make([]byte, 10)); err != nil {
		t.Fatalf("upload after a lost reservation reply = %v, want its bytes given back", err)
	}
}
