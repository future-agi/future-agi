package files

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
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
	now := time.Now()
	exp := now.Add(time.Hour).Unix()
	meta, err := json.Marshal(models.FileObject{
		ID: "file-" + strings.Repeat("0", 24), Object: "file", Bytes: n,
		CreatedAt: now.Unix(), ExpiresAt: &exp, Filename: filename, Purpose: "batch", Status: "uploaded",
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

func TestRedisStore_ContentEvictionHiddenFromListAndCount(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}

	client, prefix := batchtest.RedisNamespace(t, addr)
	store := NewRedisStoreWithTTL(client, prefix+"files-evict:v1:", 2*time.Hour)

	meta, err := store.UploadErr("org-alpha", "evict.txt", "batch", []byte("payload"))
	if err != nil || meta == nil {
		t.Fatalf("UploadErr = (%v, %v)", meta, err)
	}
	if meta.ExpiresAt == nil {
		t.Fatal("expected ExpiresAt to be populated for Redis-backed file")
	}
	delta := *meta.ExpiresAt - meta.CreatedAt
	if delta < int64((2*time.Hour-5*time.Second)/time.Second) || delta > int64((2*time.Hour+5*time.Second)/time.Second) {
		t.Fatalf("ExpiresAt delta = %ds, want ~7200s", delta)
	}
	rawJSON, err := json.Marshal(meta)
	if err != nil || !strings.Contains(string(rawJSON), `"expires_at":`) {
		t.Fatalf("serialized FileObject missing expires_at: %s (err=%v)", rawJSON, err)
	}

	// Evict only the content key while leaving metadata intact.
	ctx := context.Background()
	if err := client.Redis().Del(ctx, store.redis.dataKey(meta.ID)).Err(); err != nil {
		t.Fatalf("Del dataKey: %v", err)
	}

	if got, err := store.GetErr(meta.ID, "org-alpha"); err != nil || got != nil {
		t.Fatalf("GetErr after content eviction = (%v, %v), want (nil, nil)", got, err)
	}
	if list, err := store.ListErr("org-alpha", ""); err != nil || len(list) != 0 {
		t.Fatalf("ListErr after content eviction = (%+v, %v), want empty", list, err)
	}
	if c := store.Count(); c != 0 {
		t.Fatalf("Count after content eviction = %d, want 0", c)
	}
	if exists, err := client.Redis().Exists(ctx, store.redis.metaKey(meta.ID)).Result(); err != nil || exists != 0 {
		t.Fatalf("orphaned metaKey still exists (%d, %v), want 0", exists, err)
	}
}

func TestRedisStore_IndexBoundedAcrossTTLCyclesWithoutListOrCount(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}

	client, prefix := batchtest.RedisNamespace(t, addr)
	store := NewRedisStoreWithTTL(client, prefix+"files-prune:v1:", 35*time.Millisecond)

	const cycles = 4
	const perCycle = 10
	for cycle := 0; cycle < cycles; cycle++ {
		for i := 0; i < perCycle; i++ {
			if _, err := store.UploadErr("org-alpha", "chunk.bin", "batch", []byte("x")); err != nil {
				t.Fatalf("UploadErr cycle %d/%d: %v", cycle, i, err)
			}
		}
		if cycle < cycles-1 {
			time.Sleep(60 * time.Millisecond)
		}
	}

	ctx := context.Background()
	allCard, err := client.Redis().ZCard(ctx, store.redis.allIndexKey()).Result()
	if err != nil {
		t.Fatalf("ZCard allIndexKey: %v", err)
	}
	orgCard, err := client.Redis().ZCard(ctx, store.redis.orgIndexKey("org-alpha")).Result()
	if err != nil {
		t.Fatalf("ZCard orgIndexKey: %v", err)
	}
	expCard, err := client.Redis().ZCard(ctx, store.redis.expIndexKey()).Result()
	if err != nil {
		t.Fatalf("ZCard expIndexKey: %v", err)
	}
	// Only the latest cycle (10 files) should remain in the indexes despite 40 uploads and zero List/Count calls.
	if allCard > perCycle || orgCard > perCycle || expCard > perCycle {
		t.Fatalf("index cards grew unbounded: all=%d org=%d exp=%d, want <= %d", allCard, orgCard, expCard, perCycle)
	}
}

// An org id of "" is the no-org tenant, not a wildcard: in the Redis backend
// it reaches only files stored with no org, and an org never reads, lists, or
// deletes another org's files or no-org files.
func TestRedisStore_OrgScopeIsStrict(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}

	client, prefix := batchtest.RedisNamespace(t, addr)
	store := NewRedisStore(client, prefix+"files-org-scope:v1:")

	ids := map[string]string{}
	for _, org := range []string{"org-a", "org-b", ""} {
		meta, err := store.UploadErr(org, org+".txt", "batch", []byte("body-"+org))
		if err != nil || meta == nil {
			t.Fatalf("UploadErr(%q) = (%v, %v)", org, meta, err)
		}
		ids[org] = meta.ID
	}

	for _, org := range []string{"org-a", "org-b", ""} {
		list, err := store.ListErr(org, "")
		if err != nil {
			t.Fatalf("ListErr(%q): %v", org, err)
		}
		if len(list) != 1 || list[0].ID != ids[org] {
			t.Errorf("ListErr(%q) returned %d files (%+v), want only %s", org, len(list), list, ids[org])
		}
	}

	cases := []struct {
		owner, caller string
		ok            bool
	}{
		{"org-a", "org-a", true},
		{"", "", true},
		{"org-a", "org-b", false},
		{"org-a", "", false},
		{"", "org-a", false},
	}
	for _, tc := range cases {
		id := ids[tc.owner]
		got, err := store.GetErr(id, tc.caller)
		if err != nil {
			t.Fatalf("GetErr(%s owned by %q, caller %q): %v", id, tc.owner, tc.caller, err)
		}
		if (got != nil) != tc.ok {
			t.Errorf("GetErr(%s owned by %q, caller %q) found=%v, want %v", id, tc.owner, tc.caller, got != nil, tc.ok)
		}
		if !tc.ok {
			deleted, err := store.DeleteErr(id, tc.caller)
			if err != nil {
				t.Fatalf("DeleteErr(%s owned by %q, caller %q): %v", id, tc.owner, tc.caller, err)
			}
			if deleted {
				t.Errorf("DeleteErr(%s owned by %q, caller %q) succeeded, want refused", id, tc.owner, tc.caller)
			}
		}
	}
	if store.Count() != 3 {
		t.Fatalf("Count = %d after refused deletes, want 3", store.Count())
	}
	for _, org := range []string{"", "org-a"} {
		deleted, err := store.DeleteErr(ids[org], org)
		if err != nil || !deleted {
			t.Fatalf("owner DeleteErr(%s, %q) = (%v, %v), want (true, nil)", ids[org], org, deleted, err)
		}
	}
}

// While one replica removes an organization's files, the others go on taking
// uploads. None of them may stay.
func TestRedisStore_NoReplicaTakesFilesOfARemovedOrganization(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	client, prefix := batchtest.RedisNamespace(t, addr)
	a, b := NewRedisStore(client, prefix+"files:v1:"), NewRedisStore(client, prefix+"files:v1:")

	stop := make(chan struct{})
	var writers sync.WaitGroup
	for range 4 {
		writers.Go(func() {
			for {
				select {
				case <-stop:
					return
				default:
					_, _ = b.UploadErr("acme", "f.txt", "batch", []byte("words"))
				}
			}
		})
	}
	waitForFiles := time.Now().Add(10 * time.Second)
	for len(a.List("acme", "")) < 20 && time.Now().Before(waitForFiles) {
		time.Sleep(time.Millisecond)
	}
	if err := a.RefuseOrg("acme", true); err != nil {
		t.Fatal(err)
	}
	ends := client.Redis().PTTL(t.Context(), a.redis.refusedKey("acme")).Val()
	if ends <= statedir.RefuseFor-time.Minute || ends > statedir.RefuseFor {
		t.Errorf("the refusal ends in %v, want %v", ends, statedir.RefuseFor)
	}
	removed, _, err := a.RemoveOrg("acme")
	if err != nil || removed == 0 {
		t.Fatalf("removed %d, %v", removed, err)
	}
	time.Sleep(50 * time.Millisecond) // the writers go on
	close(stop)
	writers.Wait()
	if left := a.List("acme", ""); len(left) != 0 {
		t.Fatalf("%d files are left", len(left))
	}
	if _, err := b.UploadErr("acme", "f.txt", "batch", nil); !errors.Is(err, statedir.ErrOwnerRemoved) {
		t.Fatalf("an upload on the other replica: %v, want ErrOwnerRemoved", err)
	}
	if err := a.RefuseOrg("acme", false); err != nil {
		t.Fatal(err)
	}
	if _, err := b.UploadErr("acme", "f.txt", "batch", []byte("words")); err != nil {
		t.Fatalf("after the refusal has ended: %v", err)
	}
}

// A removal before each step of an upload, which may end at any step: the keys
// agree afterwards.
func TestRedisStore_RemovalAtEachStepOfAnUpload(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	client, prefix := batchtest.RedisNamespace(t, addr)
	const steps = 5 // count, store, list, look at the refusal, prune
	for removeAt := 0; removeAt <= steps; removeAt++ {
		for endAt := 0; endAt <= steps; endAt++ {
			t.Run(fmt.Sprintf("removal at %d, end at %d", removeAt, endAt), func(t *testing.T) {
				ns := fmt.Sprintf("%s%d:%d:", prefix, removeAt, endAt)
				a, b := NewRedisStore(client, ns), NewRedisStore(client, ns)
				if _, err := a.UploadErr("other", "f.txt", "batch", []byte("theirs")); err != nil {
					t.Fatal(err)
				}
				removed := -1
				remove := func() {
					t.Helper()
					a.List("acme", "") // a look at the list changes nothing
					if err := a.RefuseOrg("acme", true); err != nil {
						t.Fatal(err)
					}
					var err error
					if removed, _, err = a.RemoveOrg("acme"); err != nil {
						t.Fatal(err)
					}
				}
				step := 0
				b.redis.exec = func(fn func(redis.UniversalClient) error) error {
					if step == removeAt {
						remove()
					}
					if step == endAt {
						panic("the upload ends here")
					}
					step++
					return client.Do(fn)
				}
				var err error
				func() {
					defer func() { _ = recover() }()
					_, err = b.UploadErr("acme", "f.txt", "batch", []byte("words"))
				}()
				if removed < 0 {
					remove()
				}
				if endAt == steps && (removeAt < 4) != errors.Is(err, statedir.ErrOwnerRemoved) {
					t.Errorf("the upload: %v", err)
				}
				want := 0
				if min(removeAt, endAt) >= 2 {
					want = 1
				}
				if removed != want {
					t.Errorf("removed %d files, want %d", removed, want)
				}
				for _, key := range client.Redis().Keys(t.Context(), ns+"*").Val() {
					if owner := client.Redis().HGet(t.Context(), key, "org_id").Val(); strings.HasSuffix(key, ":meta") && owner != "other" ||
						strings.HasSuffix(key, ":data") && client.Redis().Get(t.Context(), key).Val() != "theirs" {
						t.Errorf("unexpected key %s", key)
					}
				}
				if left := client.Redis().Exists(t.Context(), a.redis.usageKeys("acme")...).Val(); left != 0 {
					t.Errorf("%d keys still count files of the organization", left)
				}
				listed := func() int64 { return client.Redis().ZCard(t.Context(), a.redis.orgIndexKey("acme")).Val() }
				// Only an upload that ends right after it was listed leaves its id.
				if left := listed(); left != 0 && (removeAt != 2 || endAt != 3) {
					t.Errorf("%d ids are still listed", left)
				}
				if remove(); listed() != 0 {
					t.Error("the next removal leaves an id listed")
				}
				if got := a.List("other", ""); len(got) != 1 {
					t.Errorf("the other organization has %d files, want 1", len(got))
				}
			})
		}
	}
}

// A gateway before the limits listed its files and did not count them.
func TestRedisStore_RemovalFindsAFileThatIsNotCounted(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	client, prefix := batchtest.RedisNamespace(t, addr)
	store := NewRedisStore(client, prefix)
	meta, err := store.UploadErr("acme", "f.txt", "batch", []byte("words"))
	if err != nil {
		t.Fatal(err)
	}
	if err := client.Redis().Del(t.Context(), store.redis.usageKeys("acme")...).Err(); err != nil {
		t.Fatal(err)
	}
	if removed, _, err := store.RemoveOrg("acme"); err != nil || removed != 1 {
		t.Fatalf("removed %d files, %v, want 1", removed, err)
	}
	if left := client.Redis().Exists(t.Context(), store.redis.metaKey(meta.ID), store.redis.dataKey(meta.ID)).Val(); left != 0 {
		t.Errorf("%d keys of the file, want none", left)
	}
}

// An upload gives up while Redis stands still. Its store command waits there and
// runs after the rollback.
func TestRedisStore_AStoreCommandAfterTheRollbackLeavesNothing(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	client, prefix := batchtest.RedisNamespace(t, addr)
	b := NewRedisStore(client, prefix).redis
	f := &StoredFile{Meta: models.FileObject{ID: "file-late"}, OrgID: "acme", Content: []byte("words")}
	keys := []string{b.metaKey(f.Meta.ID), b.dataKey(f.Meta.ID), b.removedKey(f.Meta.ID)}
	step := 0
	b.exec = func(fn func(redis.UniversalClient) error) error {
		if step++; step == 2 { // the store command
			return errors.New("no answer")
		}
		return client.Do(fn)
	}
	if err := b.upload(f, 0); err == nil {
		t.Fatal("the upload was answered as stored")
	}
	if stored, err := fileUploadScript.Run(t.Context(), client.Redis(), keys, f.OrgID, "{}", f.Content, 60_000).Int(); err != nil || stored != 0 {
		t.Errorf("the late store command: %d, %v, want 0", stored, err)
	}
	if left := client.Redis().Exists(t.Context(), append(b.usageKeys("acme"), keys[:2]...)...).Val(); left != 0 {
		t.Errorf("%d keys are left of the file and its count, want none", left)
	}
}

func TestRedisStore_AFileThatTheRollbackCannotRemoveStaysCounted(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	client, prefix := batchtest.RedisNamespace(t, addr)
	b := NewRedisStore(client, prefix).redis
	b.client = nil // so that the rollback takes b.exec too
	f := &StoredFile{Meta: models.FileObject{ID: "file-kept"}, OrgID: "acme", Content: []byte("words")}
	step := 0
	b.exec = func(fn func(redis.UniversalClient) error) error {
		switch step++; step {
		case 2: // stored, and the answer is lost
			_ = client.Do(fn)
			return errors.New("no answer")
		case 3: // the rollback
			return errors.New("no answer")
		}
		return client.Do(fn)
	}
	if err := b.upload(f, 0); err == nil {
		t.Fatal("the upload was answered as stored")
	}
	if !client.Redis().HExists(t.Context(), b.usageKeys("acme")[0], f.Meta.ID).Val() {
		t.Error("the file is there and not counted")
	}
	if removed, err := b.removeOrg("acme"); err != nil || removed != 1 {
		t.Errorf("removed %d files, %v, want 1", removed, err)
	}
	if left := client.Redis().Exists(t.Context(), append(b.usageKeys("acme"), b.metaKey(f.Meta.ID), b.dataKey(f.Meta.ID))...).Val(); left != 0 {
		t.Errorf("%d keys are left of the file and its count, want none", left)
	}
}

// cutOff lets that many commands reach Redis and fails the others.
type cutOff struct{ left int }

func (c *cutOff) DialHook(next redis.DialHook) redis.DialHook { return next }

func (c *cutOff) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		if c.left--; c.left < 0 {
			cmd.SetErr(context.Canceled)
			return context.Canceled
		}
		return next(ctx, cmd)
	}
}

func (c *cutOff) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return func(ctx context.Context, cmds []redis.Cmder) error {
		if c.left--; c.left < 0 {
			return context.Canceled
		}
		return next(ctx, cmds)
	}
}

// The file is counted and not listed, as an upload leaves it that ends before it
// is listed: the count alone leads to it.
func TestRedisStore_ARemovalThatIsCutOffIsFinishedByTheNext(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	client, prefix := batchtest.RedisNamespace(t, addr)
	plain, ok := client.Redis().(*redis.Client)
	if !ok {
		t.Fatalf("the test client is a %T", client.Redis())
	}
	for after, done := 0, false; !done; after++ {
		ns := fmt.Sprintf("%s%d:", prefix, after)
		store, cut := NewRedisStore(client, ns), NewRedisStore(client, ns)
		meta, err := store.UploadErr("acme", "f.txt", "batch", []byte("words"))
		if err != nil {
			t.Fatal(err)
		}
		if err := client.Redis().ZRem(t.Context(), store.redis.orgIndexKey("acme"), meta.ID).Err(); err != nil {
			t.Fatal(err)
		}
		options := *plain.Options()
		limited := redis.NewClient(&options)
		limited.AddHook(&cutOff{left: after})
		cut.redis.exec = func(fn func(redis.UniversalClient) error) error { return fn(limited) }
		_, _, err = cut.RemoveOrg("acme")
		done = err == nil
		_ = limited.Close()
		if _, _, err := store.RemoveOrg("acme"); err != nil {
			t.Fatal(err)
		}
		if left := client.Redis().Exists(t.Context(), append(store.redis.usageKeys("acme"), store.redis.metaKey(meta.ID), store.redis.dataKey(meta.ID))...).Val(); left != 0 {
			t.Errorf("a removal cut off after %d commands, then another: %d keys are left, want none", after, left)
		}
		if after > 50 {
			t.Fatal("the removal does not end")
		}
	}
}

func TestRedisStore_RemovalLeavesAnotherOrganizationsFile(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	client, prefix := batchtest.RedisNamespace(t, addr)
	store := NewRedisStore(client, prefix)
	theirs, err := store.UploadErr("other", "f.txt", "batch", []byte("theirs"))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := store.UploadErr("acme", "f.txt", "batch", []byte("words")); err != nil {
		t.Fatal(err)
	}
	// Its id is in the wrong list and in the wrong count.
	pipe := client.Redis().Pipeline()
	pipe.ZAdd(t.Context(), store.redis.orgIndexKey("acme"), redis.Z{Score: 1, Member: theirs.ID})
	pipe.HSet(t.Context(), store.redis.usageKeys("acme")[0], theirs.ID, 6)
	if _, err := pipe.Exec(t.Context()); err != nil {
		t.Fatal(err)
	}
	if removed, _, err := store.RemoveOrg("acme"); err != nil || removed != 1 {
		t.Errorf("removed %d files, %v, want 1", removed, err)
	}
	if got, err := store.GetErr(theirs.ID, "other"); err != nil || got == nil || string(got.Content) != "theirs" {
		t.Errorf("the other organization's file: %v, %v", got, err)
	}
	if n := store.Count(); n != 1 {
		t.Errorf("%d files are counted in all, want 1", n)
	}
	if left := client.Redis().Exists(t.Context(), append(store.redis.usageKeys("acme"), store.redis.orgIndexKey("acme"))...).Val(); left != 0 {
		t.Errorf("%d keys still name files of the removed organization, want none", left)
	}
}

// The client sends a command again when the answer is late.
func TestRedisStore_AFileIsCountedOnce(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	client, prefix := batchtest.RedisNamespace(t, addr)
	b := NewRedisStore(client, prefix).redis
	f := &StoredFile{Meta: models.FileObject{ID: "file-twice"}, OrgID: "acme"}
	for range 2 {
		if err := b.reserve(t.Context(), f, 5, 8, 60_000); err != nil {
			t.Fatalf("counting 5 of 8 bytes: %v", err)
		}
	}
	if total := client.Redis().Get(t.Context(), b.usageKeys("acme")[2]).Val(); total != "5" {
		t.Errorf("%s bytes are counted, want 5", total)
	}
	b.release("acme", f.Meta.ID)
	if left := client.Redis().Exists(t.Context(), b.usageKeys("acme")...).Val(); left != 0 {
		t.Errorf("%d keys still count the file, want none", left)
	}
}
