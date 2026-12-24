package responses

import (
	"context"
	"errors"
	"maps"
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

func TestRedisStore_ContinuationAndDeleteAreShared(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	client, prefix := batchtest.RedisNamespace(t, addr)
	a := NewRedisStore(client, prefix+"responses:v1:", time.Hour)
	b := NewRedisStore(client, prefix+"responses:v1:", time.Hour)

	// A stream's id authorizes a continuation before its answer can be read.
	a.PutBound("resp", "org-a", "binding-a", nil)
	if !b.CanContinue("resp", "org-a", "binding-a") || b.Get("resp", "org-a") != nil {
		t.Fatal("another replica must continue a streamed response, and must not read its unchecked answer")
	}
	expiresNs := func() string {
		return client.Redis().HGet(t.Context(), a.redis.respKey("org-a", "resp"), "expires_ns").Val()
	}
	if got := expiresNs(); got != "1" {
		t.Errorf("expires_ns %q: an earlier gateway would serve the empty body", got)
	}
	if !b.Delete("resp", "org-a") || a.CanContinue("resp", "org-a", "binding-a") {
		t.Error("a streamed response cannot be deleted before it ends")
	}
	if got := expiresNs(); got != "1" {
		t.Errorf("expires_ns %q: an earlier gateway would serve the mark of a deleted response", got)
	}
	client.Redis().Del(t.Context(), a.redis.respKey("org-a", "resp"))
	a.PutBound("resp", "org-a", "binding-a", []byte(`{"id":"resp"}`))
	if a.PutBound("resp", "org-a", "binding-late", nil) || b.Get("resp", "org-a") == nil {
		t.Error("a late write of a stream's id replaced the answer")
	}
	for _, tc := range []struct{ id, org, binding string }{
		{"resp", "org-b", "binding-a"}, {"resp", "", "binding-a"}, {"resp", "org-a", "binding-b"}, {"resp", "org-a", ""}, {"missing", "org-a", "binding-a"},
	} {
		if b.CanContinue(tc.id, tc.org, tc.binding) {
			t.Errorf("CanContinue(%q, %q, %q) = true", tc.id, tc.org, tc.binding)
		}
	}
	if len(a.responses) != 0 {
		t.Error("a store with Redis keeps responses in process memory")
	}

	if !b.Delete("resp", "org-a") || b.Delete("resp", "org-a") {
		t.Fatal("a response is deleted once")
	}
	if a.PutBound("resp", "org-a", "binding-a", []byte(`{"id":"resp"}`)) {
		t.Error("a late write restored a deleted response")
	}
	for name, s := range map[string]*Store{"a": a, "b": b} {
		if s.CanContinue("resp", "org-a", "binding-a") || s.Get("resp", "org-a") != nil {
			t.Errorf("replica %s uses a deleted response", name)
		}
	}
}

func TestRedisStore_UpdateWritesOnlyOverTheSnapshotRead(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	client, prefix := batchtest.RedisNamespace(t, addr)
	s := NewRedisStore(client, prefix+"responses:v1:", time.Hour)
	refresh := func(context.Context) ([]byte, error) { return nil, nil }
	if _, err := s.PutWithRefreshErr("resp", "org", "binding", "openai", []byte("queued"), refresh); err != nil {
		t.Fatal(err)
	}
	queued := s.Get("resp", "org")
	if !queued.Pending || queued.ProviderID != "openai" || queued.ContinuationBinding != "binding" {
		t.Fatalf("stored = %+v, want a pending response of openai", queued)
	}
	done := s.Update(queued, []byte("completed"), false)
	if done == nil || done.Pending || string(done.Body) != "completed" || !done.ExpiresAt.Equal(queued.ExpiresAt) {
		t.Fatalf("updated = %+v, want the final answer with the first expiry", done)
	}
	if got := s.Update(queued, []byte("in_progress"), true); got == nil || got.Pending || string(got.Body) != "completed" {
		t.Fatalf("a stale poll gives %+v, want the final answer", got)
	}
	s.Delete("resp", "org")
	if got := s.Update(done, []byte("late"), false); got != nil || s.Get("resp", "org") != nil {
		t.Fatalf("an update restored a deleted response: %+v", got)
	}
}

// A record written by an earlier version has none of the newer fields.
func TestRedisStore_ReadsAnEarlierRecord(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	client, prefix := batchtest.RedisNamespace(t, addr)
	s := NewRedisStore(client, prefix+"responses:v1:", time.Hour)
	if err := client.Redis().HSet(t.Context(), s.redis.respKey("org", "resp"),
		"org_id", "org", "body", `{"status":"completed"}`, "created_ns", time.Now().UnixNano(), "expires_ns", time.Now().Add(time.Hour).UnixNano()).Err(); err != nil {
		t.Fatal(err)
	}
	got, err := s.GetErr("resp", "org")
	if err != nil || got == nil || got.Pending || string(got.Body) != `{"status":"completed"}` {
		t.Fatalf("GetErr = (%+v, %v), want the earlier record", got, err)
	}
	if s.CanContinue("resp", "org", "binding") {
		t.Error("a record without a binding authorizes a continuation")
	}
	if !s.Delete("resp", "org") || s.Get("resp", "org") != nil {
		t.Error("an earlier record cannot be deleted")
	}
}

// A stream's id is written in the background, so it can arrive after the final
// answer or after a delete.
func TestRedisStore_StreamIDNeverReplacesARecord(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	client, prefix := batchtest.RedisNamespace(t, addr)
	s := NewRedisStore(client, prefix+"responses:v1:", time.Hour)
	answer := []byte(`{"id":"resp"}`)
	streamID := func(id string) bool { return s.PutBound(id, "org", "binding-stream", nil) }
	record := func(id string) map[string]string {
		return client.Redis().HGetAll(t.Context(), s.redis.respKey("org", id)).Val()
	}

	if !streamID("first") || !s.PutBound("first", "org", "binding", answer) {
		t.Fatal("the answer must replace the stream's id")
	}
	if got := s.Get("first", "org"); got == nil || string(got.Body) != string(answer) || !s.CanContinue("first", "org", "binding") {
		t.Errorf("after the id and the answer: %+v", got)
	}

	s.PutBound("late", "org", "binding", answer)
	before := record("late")
	if streamID("late") || !maps.Equal(record("late"), before) {
		t.Errorf("a late id changed the answer: %v, was %v", record("late"), before)
	}

	s.Delete("late", "org")
	before = record("late")
	if streamID("late") || !maps.Equal(record("late"), before) || s.CanContinue("late", "org", "binding-stream") {
		t.Errorf("a late id changed the mark of a deleted response: %v, was %v", record("late"), before)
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
	if ok, err := store.PutWithRefreshErr("resp-big-2", "org-1", "bind", "openai", oversized, nil); ok || !errors.Is(err, ErrPayloadTooLarge) {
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

func TestRedisStore_RemoveOrgLeavesNoCopyInMemory(t *testing.T) {
	s := NewRedisStore(nil, "test:responses:remove:", time.Minute)
	s.redis.exec = func(func(rdb redis.UniversalClient) error) error { return nil }
	s.PutBound("resp_1", "acme", "account", nil)
	s.PutBound("resp_2", "acme", "account", []byte(`{"id":"resp_2"}`))
	if removed, _, err := s.RemoveOrg("acme"); removed != 0 || err != nil {
		t.Fatalf("removed %d, %v; want 0, for the responses stay in Redis", removed, err)
	}
	if len(s.responses) != 0 {
		t.Fatal("a copy of the organization is left in memory")
	}
}
