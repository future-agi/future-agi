package async

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"reflect"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

func TestRedisStore_ErrorSanitizationAndCircuitOpen(t *testing.T) {
	store := NewRedisStore(nil, "test:async:unavail:")
	if !store.Shared() {
		t.Fatal("expected Shared() == true")
	}

	const rawLeak = "dial tcp 10.0.0.5:6379: secret-job-key connection refused"
	store.redis.exec = func(func(rdb redis.UniversalClient) error) error {
		return errors.New(rawLeak)
	}

	err := store.PutErr(&Job{ID: "job-secret-1", Status: StatusQueued, ExpiresAt: time.Now().Add(time.Minute)})
	var se *StoreError
	if !errors.As(err, &se) {
		t.Fatalf("PutErr error = %T (%v), want *StoreError", err, err)
	}
	if se.CircuitOpen {
		t.Error("expected CircuitOpen == false for generic error")
	}
	if strings.Contains(se.Error(), "10.0.0.5") || strings.Contains(se.Error(), "secret-job-key") {
		t.Errorf("StoreError leaked backend detail: %q", se.Error())
	}

	store.redis.exec = func(func(rdb redis.UniversalClient) error) error {
		return redisstate.ErrCircuitOpen
	}
	_, err = store.GetForPrincipalErr("job-secret-1", "org:a")
	if !errors.As(err, &se) || !se.CircuitOpen {
		t.Fatalf("GetForPrincipalErr error = %v, want *StoreError with CircuitOpen=true", err)
	}
	if _, err = store.CancelForPrincipalErr("job-secret-1", "org:a"); !errors.As(err, &se) || !se.CircuitOpen {
		t.Fatalf("CancelForPrincipalErr error = %v, want *StoreError with CircuitOpen=true", err)
	}
}

func TestRedisStore_CrossReplicaLifecycleAndNoRawAuth(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}

	client, prefix := batchtest.RedisNamespace(t, addr)
	storeA := NewRedisStore(client, prefix+"async:v1:")
	storeB := NewRedisStore(client, prefix+"async:v1:")

	now := time.Now()
	job := &Job{
		ID:             GenerateJobID(),
		Status:         StatusQueued,
		OrgID:          "org-alpha",
		Principal:      "org:org-alpha",
		SubmitterKeyID: "key-1",
		SubmitterOrgID: "org-alpha",
		SubmitterHash:  "sha256-digest-only",
		EndpointType:   "chat",
		Request:        &models.ChatCompletionRequest{Model: "gpt-4o"},
		Metadata: map[string]string{
			"authorization": "Bearer sk-raw-secret-never-in-redis",
			"x-api-key":     "sk-raw-secret-never-in-redis",
			"org_id":        "org-alpha",
		},
		CreatedAt: now,
		TTL:       time.Hour,
		ExpiresAt: now.Add(2 * time.Hour),
	}

	if err := storeA.PutErr(job); err != nil {
		t.Fatalf("PutErr: %v", err)
	}

	// Verify raw bearer tokens never enter Redis.
	rawFields, err := client.Redis().HGetAll(context.Background(), storeA.redis.jobKey(job.ID)).Result()
	if err != nil {
		t.Fatalf("HGetAll: %v", err)
	}
	if strings.Contains(rawFields["payload"], "sk-raw-secret-never-in-redis") {
		t.Fatalf("raw bearer token persisted in Redis payload")
	}

	// Read from replica B with matching principal succeeds; foreign principal gets nil.
	got, err := storeB.GetForPrincipalErr(job.ID, "org:org-alpha")
	if err != nil || got == nil {
		t.Fatalf("replica B GetForPrincipalErr = (%v, %v), want job", got, err)
	}
	if got.SubmitterKeyID != "key-1" || got.SubmitterHash != "sha256-digest-only" {
		t.Errorf("submitter identity lost: key=%q hash=%q", got.SubmitterKeyID, got.SubmitterHash)
	}
	if foreign, err := storeB.GetForPrincipalErr(job.ID, "org:org-beta"); err != nil || foreign != nil {
		t.Fatalf("foreign principal read = (%v, %v), want (nil, nil)", foreign, err)
	}

	// Foreign principal cancel must not delete the job.
	if cancelled, err := storeB.CancelForPrincipalErr(job.ID, "org:org-beta"); err != nil || cancelled {
		t.Fatalf("foreign principal cancel = (%v, %v), want (false, nil)", cancelled, err)
	}

	// Owner cancel from replica B deletes the job on both replicas.
	if cancelled, err := storeB.CancelForPrincipalErr(job.ID, "org:org-alpha"); err != nil || !cancelled {
		t.Fatalf("owner cancel = (%v, %v), want (true, nil)", cancelled, err)
	}
	if after, err := storeA.GetForPrincipalErr(job.ID, "org:org-alpha"); err != nil || after != nil {
		t.Fatalf("replica A read after cancel = (%v, %v), want (nil, nil)", after, err)
	}
}

func TestRedisWorker_SingleLeaseCrossReplicaCancelAndReap(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}

	client, prefix := batchtest.RedisNamespace(t, addr)
	storeA := NewRedisStore(client, prefix+"async:v1:")
	storeB := NewRedisStore(client, prefix+"async:v1:")

	// 1. Submit on storeA without a running worker on A; worker B claims and runs once.
	var runs atomic.Int32
	workerB := NewWorker(storeB, WorkerConfig{
		MaxWorkers: 2,
		ProviderFn: func(ctx context.Context, req *models.ChatCompletionRequest, meta map[string]string) (*models.ChatCompletionResponse, map[string]string, error) {
			runs.Add(1)
			keyID, orgID, hash, ok := SubmitterFromContext(ctx)
			if !ok || keyID != "k-1" || orgID != "org-a" || hash != "h-1" {
				return nil, nil, errors.New("missing submitter identity")
			}
			return &models.ChatCompletionResponse{ID: "resp-b", Model: req.Model}, nil, nil
		},
	})
	workerB.SetLeaseTiming(300*time.Millisecond, 25*time.Millisecond, 50*time.Millisecond)
	workerB.Start()
	defer workerB.Drain(context.Background())

	now := time.Now()
	job := &Job{
		ID:             GenerateJobID(),
		Status:         StatusQueued,
		OrgID:          "org-a",
		Principal:      "org:org-a",
		SubmitterKeyID: "k-1",
		SubmitterOrgID: "org-a",
		SubmitterHash:  "h-1",
		EndpointType:   "chat",
		Request:        &models.ChatCompletionRequest{Model: "gpt-4o"},
		CreatedAt:      now,
		TTL:            time.Hour,
		ExpiresAt:      now.Add(2 * time.Hour),
	}
	if err := storeA.PutErr(job); err != nil {
		t.Fatalf("PutErr: %v", err)
	}

	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		got, err := storeA.GetForPrincipalErr(job.ID, "org:org-a")
		if err != nil {
			t.Fatalf("GetForPrincipalErr: %v", err)
		}
		if got != nil && got.Status == StatusCompleted {
			if got.Response == nil || got.Response.ID != "resp-b" {
				t.Fatalf("unexpected response: %+v", got.Response)
			}
			break
		}
		time.Sleep(20 * time.Millisecond)
	}
	if runs.Load() != 1 {
		t.Fatalf("provider runs = %d, want 1", runs.Load())
	}

	// 2. Expired lease reaping marks an abandoned in-flight job as failed (never runs twice).
	abandoned := &Job{
		ID:           GenerateJobID(),
		Status:       StatusQueued,
		OrgID:        "org-a",
		Principal:    "org:org-a",
		EndpointType: "chat",
		Request:      &models.ChatCompletionRequest{Model: "gpt-4o"},
		CreatedAt:    time.Now(),
		TTL:          time.Hour,
		ExpiresAt:    time.Now().Add(2 * time.Hour),
	}
	if err := storeA.PutErr(abandoned); err != nil {
		t.Fatalf("PutErr abandoned: %v", err)
	}
	// Claim directly with a short lease on a separate namespace so workerB does not race it.
	storeR := NewRedisStore(client, prefix+"reap:v1:")
	if err := storeR.PutErr(abandoned); err != nil {
		t.Fatalf("PutErr storeR: %v", err)
	}
	lease, claimed, err := storeR.redis.claimLease(abandoned.ID, "dead-replica", 60*time.Millisecond)
	if err != nil || claimed == nil || lease.Fence != 1 {
		t.Fatalf("claimLease = (%+v, %v, %v)", lease, claimed, err)
	}
	// Second claim attempt while leased returns nil.
	if _, dup, err := storeR.redis.claimLease(abandoned.ID, "other-replica", 60*time.Millisecond); err != nil || dup != nil {
		t.Fatalf("duplicate claim = (%v, %v), want (nil, nil)", dup, err)
	}
	time.Sleep(100 * time.Millisecond)
	reaped, err := storeR.ReapExpiredLeases()
	if err != nil || reaped != 1 {
		t.Fatalf("ReapExpiredLeases = (%d, %v), want (1, nil)", reaped, err)
	}
	got, err := storeR.GetForPrincipalErr(abandoned.ID, "org:org-a")
	if err != nil || got == nil || got.Status != StatusFailed || got.Error == nil || got.Error.Code != "job_interrupted" {
		t.Fatalf("reaped job = %+v (err=%v), want failed job_interrupted", got, err)
	}
}

func TestRedisStore_ClaimCrashAndLateFinishKeepJobRecoverable(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	client, prefix := batchtest.RedisNamespace(t, addr)
	store := NewRedisStore(client, prefix+"crashrec:v1:")
	ctx := t.Context()

	// Case 1: Worker crashes immediately after asyncClaimScript flips status to
	// processing, before ZRem(queued) / SAdd(running) runs. Next claim attempt
	// must repair runningKey instead of pruning the job out of crash recovery.
	job1 := &Job{
		ID:           GenerateJobID(),
		Status:       StatusQueued,
		OrgID:        "org-a",
		Principal:    "org:org-a",
		EndpointType: "chat",
		Request:      &models.ChatCompletionRequest{Model: "gpt-4o"},
		CreatedAt:    time.Now(),
		TTL:          time.Hour,
		ExpiresAt:    time.Now().Add(2 * time.Hour),
	}
	if err := store.PutErr(job1); err != nil {
		t.Fatalf("PutErr job1: %v", err)
	}
	// Simulate crash right after asyncClaimScript without SAdd(running).
	if err := asyncClaimScript.Run(ctx, client.Redis(),
		[]string{store.redis.jobKey(job1.ID), store.redis.leaseKey(job1.ID)},
		"crashed-replica", int64(50), time.Now().UnixNano(),
	).Err(); err != nil {
		t.Fatalf("simulate claim script: %v", err)
	}
	// Another replica tries to claim the stale queued entry.
	if _, got, err := store.redis.claimLease(job1.ID, "peer-replica", 60*time.Millisecond); err != nil || got != nil {
		t.Fatalf("peer claim = (%v, %v), want (nil, nil)", got, err)
	}
	// Wait for lease to expire, then verify reaper recovers job1 to failed.
	time.Sleep(100 * time.Millisecond)
	reaped, err := store.ReapExpiredLeases()
	if err != nil || reaped != 1 {
		t.Fatalf("ReapExpiredLeases case 1 = (%d, %v), want (1, nil)", reaped, err)
	}
	got1, err := store.GetForPrincipalErr(job1.ID, "org:org-a")
	if err != nil || got1 == nil || got1.Status != StatusFailed || got1.Error == nil || got1.Error.Code != "job_interrupted" {
		t.Fatalf("recovered job1 = %+v (err=%v), want failed job_interrupted", got1, err)
	}

	// Case 2: Worker finishes right after its lease expires. finishLease returns
	// ErrLeaseLost and must NOT remove job2 from runningKey so the reaper can
	// still mark it failed.
	job2 := &Job{
		ID:           GenerateJobID(),
		Status:       StatusQueued,
		OrgID:        "org-a",
		Principal:    "org:org-a",
		EndpointType: "chat",
		Request:      &models.ChatCompletionRequest{Model: "gpt-4o"},
		CreatedAt:    time.Now(),
		TTL:          time.Hour,
		ExpiresAt:    time.Now().Add(2 * time.Hour),
	}
	if err := store.PutErr(job2); err != nil {
		t.Fatalf("PutErr job2: %v", err)
	}
	lease, claimed, err := store.redis.claimLease(job2.ID, "slow-replica", 60*time.Millisecond)
	if err != nil || claimed == nil {
		t.Fatalf("claimLease job2 = (%+v, %v, %v)", lease, claimed, err)
	}
	time.Sleep(100 * time.Millisecond)
	claimed.Status = StatusCompleted
	if err := store.redis.finishLease(lease, claimed); err != ErrLeaseLost {
		t.Fatalf("late finishLease err = %v, want ErrLeaseLost", err)
	}
	reaped, err = store.ReapExpiredLeases()
	if err != nil || reaped != 1 {
		t.Fatalf("ReapExpiredLeases case 2 = (%d, %v), want (1, nil)", reaped, err)
	}
	got2, err := store.GetForPrincipalErr(job2.ID, "org:org-a")
	if err != nil || got2 == nil || got2.Status != StatusFailed || got2.Error == nil || got2.Error.Code != "job_interrupted" {
		t.Fatalf("recovered job2 = %+v (err=%v), want failed job_interrupted", got2, err)
	}
}

type fakeJobHashRedis struct {
	redis.UniversalClient
	hashes map[string]map[string]string
}

func (f *fakeJobHashRedis) HGetAll(_ context.Context, key string) *redis.MapStringStringCmd {
	return redis.NewMapStringStringResult(f.hashes[key], nil)
}

func TestRedisStore_GetForOrgExactOrgMatch(t *testing.T) {
	store := NewRedisStore(nil, "test:async:orgmatch:")
	now := time.Now()
	orgJob := &Job{
		ID:        "job-org-a",
		Status:    StatusQueued,
		OrgID:     "org-a",
		CreatedAt: now,
		TTL:       time.Hour,
		ExpiresAt: now.Add(time.Hour),
	}
	noOrgJob := &Job{
		ID:        "job-no-org",
		Status:    StatusQueued,
		OrgID:     "",
		CreatedAt: now,
		TTL:       time.Hour,
		ExpiresAt: now.Add(time.Hour),
	}
	orgPayload, err := encodeStoredJob(orgJob)
	if err != nil {
		t.Fatalf("encodeStoredJob orgJob: %v", err)
	}
	noOrgPayload, err := encodeStoredJob(noOrgJob)
	if err != nil {
		t.Fatalf("encodeStoredJob noOrgJob: %v", err)
	}

	fake := &fakeJobHashRedis{
		hashes: map[string]map[string]string{
			store.redis.jobKey(orgJob.ID):   {"payload": string(orgPayload), "status": string(orgJob.Status)},
			store.redis.jobKey(noOrgJob.ID): {"payload": string(noOrgPayload), "status": string(noOrgJob.Status)},
		},
	}
	store.redis.exec = func(fn func(rdb redis.UniversalClient) error) error {
		return fn(fake)
	}

	if got, err := store.GetForOrgErr(orgJob.ID, ""); err != nil || got != nil {
		t.Fatalf("GetForOrgErr(org-a job, \"\") = (%+v, %v), want (nil, nil)", got, err)
	}
	if got, err := store.GetForOrgErr(orgJob.ID, "org-b"); err != nil || got != nil {
		t.Fatalf("GetForOrgErr(org-a job, \"org-b\") = (%+v, %v), want (nil, nil)", got, err)
	}
	if got, err := store.GetForOrgErr(orgJob.ID, "org-a"); err != nil || got == nil || got.ID != orgJob.ID {
		t.Fatalf("GetForOrgErr(org-a job, \"org-a\") = (%+v, %v), want %q", got, err, orgJob.ID)
	}
	if got, err := store.GetForOrgErr(noOrgJob.ID, "org-a"); err != nil || got != nil {
		t.Fatalf("GetForOrgErr(no-org job, \"org-a\") = (%+v, %v), want (nil, nil)", got, err)
	}
	if got, err := store.GetForOrgErr(noOrgJob.ID, ""); err != nil || got == nil || got.ID != noOrgJob.ID {
		t.Fatalf("GetForOrgErr(no-org job, \"\") = (%+v, %v), want %q", got, err, noOrgJob.ID)
	}
}

func TestRedisStore_RejectsOversizedPayloadBeforeRedisWrite(t *testing.T) {
	if DefaultMaxPayloadBytes <= 0 || DefaultMaxPayloadBytes >= 50<<20 {
		t.Fatalf("DefaultMaxPayloadBytes = %d, want positive and well below 50 MiB", DefaultMaxPayloadBytes)
	}

	store := NewRedisStore(nil, "test:async:limit:")
	store.SetMaxPayloadBytes(256)

	redisCalls := 0
	store.redis.exec = func(func(rdb redis.UniversalClient) error) error {
		redisCalls++
		return nil
	}

	oversized := &Job{
		ID:        "job-oversized-1",
		Status:    StatusQueued,
		OrgID:     "org-1",
		Metadata:  map[string]string{"blob": strings.Repeat("x", 300)},
		ExpiresAt: time.Now().Add(time.Minute),
	}
	if err := store.PutErr(oversized); !errors.Is(err, ErrPayloadTooLarge) {
		t.Fatalf("PutErr oversized = %v, want ErrPayloadTooLarge", err)
	}
	if err := store.redis.finishLease(Lease{JobID: oversized.ID, Owner: "w1", Fence: 1}, oversized); !errors.Is(err, ErrPayloadTooLarge) {
		t.Fatalf("finishLease oversized = %v, want ErrPayloadTooLarge", err)
	}
	if redisCalls != 0 {
		t.Fatalf("oversized async payloads made %d Redis calls, want 0", redisCalls)
	}

	small := &Job{
		ID:        "job-small-1",
		Status:    StatusQueued,
		OrgID:     "org-1",
		ExpiresAt: time.Now().Add(time.Minute),
	}
	if err := store.PutErr(small); err != nil {
		t.Fatalf("PutErr small = %v, want nil", err)
	}
	if redisCalls != 3 {
		t.Fatalf("in-limit async payload made %d Redis calls, want 3", redisCalls)
	}
}

// A job whose expiry has passed is not stored, so its submission must fail.
func TestRedisStore_RefusesExpiredJob(t *testing.T) {
	store := NewRedisStore(nil, "test:async:expired:")
	redisCalls := 0
	store.redis.exec = func(func(rdb redis.UniversalClient) error) error {
		redisCalls++
		return nil
	}
	expired := &Job{ID: "job-expired-1", Status: StatusQueued, ExpiresAt: time.Now().Add(-time.Hour)}

	if err := store.PutErr(expired); !errors.Is(err, ErrJobExpired) {
		t.Fatalf("PutErr expired = %v, want ErrJobExpired", err)
	}
	worker := NewWorker(store, WorkerConfig{MaxWorkers: 1})
	if err := worker.SubmitErr(expired); !errors.Is(err, ErrJobExpired) {
		t.Fatalf("SubmitErr expired = %v, want ErrJobExpired", err)
	}
	if redisCalls != 0 {
		t.Fatalf("expired jobs made %d Redis calls, want 0", redisCalls)
	}
}

// The delete that removes a job reports the status Redis had for it then, so
// a job claimed after it was last read is not taken for a queued one.
func TestRedisStore_DeleteForOwnerReturnsTheJobItRemoved(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	client, prefix := batchtest.RedisNamespace(t, addr)
	store := NewRedisStore(client, prefix+"async:v1:")

	for _, want := range []JobStatus{StatusQueued, StatusProcessing} {
		now := time.Now()
		job := &Job{
			ID:        GenerateJobID(),
			Status:    StatusQueued,
			OrgID:     "org-a",
			Principal: "org:org-a",
			Metadata:  map[string]string{"hold": "h-1"},
			CreatedAt: now,
			ExpiresAt: now.Add(time.Hour),
		}
		if err := store.PutErr(job); err != nil {
			t.Fatalf("PutErr: %v", err)
		}
		if want == StatusProcessing {
			if _, claimed, err := store.redis.claimLease(job.ID, "worker-1", time.Minute); err != nil || claimed == nil {
				t.Fatalf("claimLease = (%+v, %v), want the job", claimed, err)
			}
		}
		if other, err := store.DeleteForOwnerErr(job.ID, "org-b", "org:org-b"); err != nil || other != nil {
			t.Fatalf("another org's delete = (%+v, %v), want (nil, nil)", other, err)
		}
		removed, err := store.DeleteForOwnerErr(job.ID, "org-a", "org:org-a")
		if err != nil || removed == nil || removed.Status != want || removed.Metadata["hold"] != "h-1" {
			t.Fatalf("delete = (%+v, %v), want the job with status %q", removed, err, want)
		}
		if _, claimed, err := store.redis.claimLease(job.ID, "worker-2", time.Minute); err != nil || claimed != nil {
			t.Fatalf("claim after the delete = (%+v, %v), want (nil, nil)", claimed, err)
		}
		if again, err := store.DeleteForOwnerErr(job.ID, "org-a", "org:org-a"); err != nil || again != nil {
			t.Fatalf("second delete = (%+v, %v), want (nil, nil)", again, err)
		}
	}
}

// callerRouting returns new routing options with pointers, lists and raw JSON
// set, so that a test can change one copy and compare it with another.
func callerRouting() *models.RoutingOptions {
	fallbacks, maxPrompt := false, 2.5
	return &models.RoutingOptions{
		Provider: &models.ProviderPrefs{
			Order:          []string{"openai", "azure"},
			Only:           []string{"openai", "azure"},
			AllowFallbacks: &fallbacks,
			Sort:           &models.ProviderSort{By: "price"},
			MaxPrice:       &models.ProviderMaxPrice{Prompt: &maxPrompt},
		},
		Gateway:    &models.GatewayOptions{Tags: []string{"batch"}},
		Models:     []string{"gpt-4o", "gpt-4o-mini"},
		Route:      "fallback",
		Plugins:    json.RawMessage(`[{"id":"web"}]`),
		Transforms: json.RawMessage(`["middle-out"]`),
		SessionID:  "session-1",
		Effective:  models.EffectiveDataPolicy{ZDR: true, DataCollection: "deny"},
	}
}

func TestStoredJob_KeepsRoutingAndCallerMetadataKeys(t *testing.T) {
	const secret = "sk-raw-secret-never-in-redis"
	job := &Job{
		ID:     "job-routed",
		Status: StatusQueued,
		Metadata: map[string]string{
			"authorization": "Bearer " + secret,
			"X-Api-Key":     secret,
			"tenant":        "acme",
		},
		CallerMetadataKeys: []string{"tenant", "workflow"},
		Routing:            callerRouting(),
	}
	payload, err := encodeStoredJob(job)
	if err != nil {
		t.Fatalf("encodeStoredJob: %v", err)
	}
	if strings.Contains(string(payload), secret) {
		t.Fatalf("payload holds a caller credential: %s", payload)
	}
	if !reflect.DeepEqual(job.Routing, callerRouting()) || !slices.Equal(job.CallerMetadataKeys, []string{"tenant", "workflow"}) {
		t.Fatalf("encoding changed the job: routing %+v, keys %v", job.Routing, job.CallerMetadataKeys)
	}

	// The stored record is independent of the job it was made from.
	job.Routing.Provider.Only[0] = "changed"
	job.Routing.Plugins[0] = ' '
	job.CallerMetadataKeys[0] = "changed"

	got, err := decodeStoredJob(string(payload))
	if err != nil {
		t.Fatalf("decodeStoredJob: %v", err)
	}
	if !reflect.DeepEqual(got.Routing, callerRouting()) {
		t.Errorf("routing = %+v, want %+v", got.Routing, callerRouting())
	}
	if !slices.Equal(got.CallerMetadataKeys, []string{"tenant", "workflow"}) {
		t.Errorf("caller metadata keys = %v, want [tenant workflow]", got.CallerMetadataKeys)
	}
	if want := map[string]string{"tenant": "acme"}; !reflect.DeepEqual(got.Metadata, want) {
		t.Errorf("metadata = %v, want %v", got.Metadata, want)
	}
}

// Readers tell an unset raw JSON field from one the caller sent by comparing it
// with nil, so a field the request did not set must still be nil when it is read.
func TestStoredJob_UnsetRoutingFieldsStayUnset(t *testing.T) {
	want := &models.RoutingOptions{Models: []string{"gpt-4o-mini"}, Route: "fallback"}
	payload, err := encodeStoredJob(&Job{ID: "job-models", Status: StatusQueued, Routing: want})
	if err != nil {
		t.Fatalf("encodeStoredJob: %v", err)
	}
	got, err := decodeStoredJob(string(payload))
	if err != nil {
		t.Fatalf("decodeStoredJob: %v", err)
	}
	if !reflect.DeepEqual(got.Routing, want) {
		t.Errorf("stored routing = %#v, want %#v", got.Routing, want)
	}
	if carried := RoutingOptionsFromContext(WithRoutingOptions(context.Background(), got.Routing)); !reflect.DeepEqual(carried, want) {
		t.Errorf("routing on the context = %#v, want %#v", carried, want)
	}
}

func TestStoredJob_ReadsARecordWithoutRoutingOrCallerKeys(t *testing.T) {
	const record = `{"id":"job-queued","status":"queued","org_id":"org-a","principal":"org:org-a","endpoint_type":"chat",` +
		`"request":{"model":"gpt-4o","messages":[]},"metadata":{"tenant":"acme"},` +
		`"created_at":"2026-01-02T03:04:05Z","ttl_ns":3600000000000,"expires_at":"2026-01-03T04:04:05Z"}`
	job, err := decodeStoredJob(record)
	if err != nil {
		t.Fatalf("decodeStoredJob: %v", err)
	}
	if job.ID != "job-queued" || job.OrgID != "org-a" || job.TTL != time.Hour || job.Request == nil || job.Request.Model != "gpt-4o" || job.Metadata["tenant"] != "acme" {
		t.Fatalf("job = %+v, want the record's fields", job)
	}
	if job.Routing != nil || job.CallerMetadataKeys != nil {
		t.Fatalf("routing = %+v, caller metadata keys = %v, want neither", job.Routing, job.CallerMetadataKeys)
	}

	payload, err := encodeStoredJob(job)
	if err != nil {
		t.Fatalf("encodeStoredJob: %v", err)
	}
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(payload, &fields); err != nil {
		t.Fatalf("decode the payload: %v", err)
	}
	for _, name := range []string{"routing", "caller_metadata_keys"} {
		if _, ok := fields[name]; ok {
			t.Errorf("a job without %s stores the field: %s", name, payload)
		}
	}
}

func TestRedisStore_ClaimReturnsRoutingAndCallerMetadataKeys(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	client, prefix := batchtest.RedisNamespace(t, addr)
	submitted := NewRedisStore(client, prefix+"async:v1:")
	claiming := NewRedisStore(client, prefix+"async:v1:")

	now := time.Now()
	job := &Job{
		ID:        GenerateJobID(),
		Status:    StatusQueued,
		CreatedAt: now,
		ExpiresAt: now.Add(time.Hour),

		CallerMetadataKeys: []string{"tenant", "workflow"},
		Routing:            callerRouting(),
	}
	if err := submitted.PutErr(job); err != nil {
		t.Fatalf("PutErr: %v", err)
	}
	_, claimed, err := claiming.redis.claimLease(job.ID, "worker-1", time.Minute)
	if err != nil || claimed == nil {
		t.Fatalf("claimLease = (%+v, %v), want the job", claimed, err)
	}
	if !reflect.DeepEqual(claimed.Routing, callerRouting()) {
		t.Errorf("claimed routing = %+v, want %+v", claimed.Routing, callerRouting())
	}
	if !slices.Equal(claimed.CallerMetadataKeys, []string{"tenant", "workflow"}) {
		t.Errorf("claimed caller metadata keys = %v, want [tenant workflow]", claimed.CallerMetadataKeys)
	}
}
