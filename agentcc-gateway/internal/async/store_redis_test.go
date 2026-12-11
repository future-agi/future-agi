package async

import (
	"context"
	"errors"
	"os"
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
	workerB := NewWorker(storeB, func(ctx context.Context, req *models.ChatCompletionRequest, meta map[string]string) (*models.ChatCompletionResponse, map[string]string, error) {
		runs.Add(1)
		keyID, orgID, hash, ok := SubmitterFromContext(ctx)
		if !ok || keyID != "k-1" || orgID != "org-a" || hash != "h-1" {
			return nil, nil, errors.New("missing submitter identity")
		}
		return &models.ChatCompletionResponse{ID: "resp-b", Model: req.Model}, nil, nil
	}, 2)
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
