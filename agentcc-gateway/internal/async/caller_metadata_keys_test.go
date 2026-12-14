package async

import (
	"context"
	"encoding/json"
	"os"
	"slices"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestJobSnapshotAndJSONPreserveCallerMetadataKeys(t *testing.T) {
	store := NewStore()
	origKeys := []string{"tenant", "workflow"}
	job := &Job{
		ID:                 "job-caller-meta",
		Status:             StatusQueued,
		EndpointType:       "chat",
		Metadata:           map[string]string{"tenant": "acme", "workflow": "billing", "org_id": "org-1"},
		CallerMetadataKeys: origKeys,
		CreatedAt:          time.Now().UTC(),
		ExpiresAt:          time.Now().UTC().Add(time.Hour),
	}
	store.Put(job)

	snap := store.Get(job.ID)
	if snap == nil {
		t.Fatal("expected job snapshot")
	}
	if !slices.Equal(snap.CallerMetadataKeys, []string{"tenant", "workflow"}) {
		t.Fatalf("snapshot CallerMetadataKeys = %v, want [tenant workflow]", snap.CallerMetadataKeys)
	}

	// Mutating the snapshot slice must not alias the stored job's keys.
	snap.CallerMetadataKeys[0] = "mutated"
	snap2 := store.Get(job.ID)
	if !slices.Equal(snap2.CallerMetadataKeys, []string{"tenant", "workflow"}) {
		t.Fatalf("stored CallerMetadataKeys mutated via snapshot: %v", snap2.CallerMetadataKeys)
	}

	// JSON round-trip preserves caller_metadata_keys for cross-replica stores.
	encoded, err := json.Marshal(snap2)
	if err != nil {
		t.Fatalf("marshal job: %v", err)
	}
	var decoded Job
	if err := json.Unmarshal(encoded, &decoded); err != nil {
		t.Fatalf("unmarshal job: %v", err)
	}
	if !slices.Equal(decoded.CallerMetadataKeys, []string{"tenant", "workflow"}) {
		t.Fatalf("decoded CallerMetadataKeys = %v, want [tenant workflow]", decoded.CallerMetadataKeys)
	}
}

// The Redis record a replica claims carries the caller's metadata keys.
func TestStoredJobRoundTripKeepsCallerMetadataKeys(t *testing.T) {
	raw, err := encodeStoredJob(&Job{
		ID:                 "job-stored-keys",
		Status:             StatusQueued,
		EndpointType:       "chat",
		Metadata:           map[string]string{"tenant": "acme", "env": "prod"},
		CallerMetadataKeys: []string{"tenant", "env"},
	})
	if err != nil {
		t.Fatalf("encodeStoredJob: %v", err)
	}
	job, err := decodeStoredJob(string(raw))
	if err != nil {
		t.Fatalf("decodeStoredJob: %v", err)
	}
	if !slices.Equal(job.CallerMetadataKeys, []string{"tenant", "env"}) {
		t.Fatalf("decoded CallerMetadataKeys = %v, want [tenant env]", job.CallerMetadataKeys)
	}
}

// A job a replica claims from the shared store runs its ProviderFn with the
// caller's metadata keys on the context (local jobs carry their own executor,
// built from the request's context).
func TestWorkerPassesCallerMetadataKeysInContext(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	client, prefix := batchtest.RedisNamespace(t, addr)
	store := NewRedisStore(client, prefix+"async:v1:")
	gotCh := make(chan []string, 2)
	worker := NewWorker(store, WorkerConfig{MaxWorkers: 1, ProviderFn: func(ctx context.Context, req *models.ChatCompletionRequest, metadata map[string]string) (*models.ChatCompletionResponse, map[string]string, error) {
		keys := CallerMetadataKeysFromContext(ctx)
		gotCh <- slices.Clone(keys)
		if len(keys) > 0 {
			// Mutating the returned slice must not affect subsequent reads.
			keys[0] = "mutated"
			if reRead := CallerMetadataKeysFromContext(ctx); len(reRead) == 0 || reRead[0] == "mutated" {
				t.Errorf("CallerMetadataKeysFromContext aliased backing slice: %v", reRead)
			}
		}
		return &models.ChatCompletionResponse{ID: "resp-1", Model: req.Model}, nil, nil
	}})
	worker.SetLeaseTiming(300*time.Millisecond, 25*time.Millisecond, 50*time.Millisecond)
	worker.Start()
	defer worker.Drain(context.Background())

	worker.Submit(&Job{
		ID:                 "job-with-keys",
		Status:             StatusQueued,
		EndpointType:       "chat",
		Request:            &models.ChatCompletionRequest{Model: "synthetic-model"},
		Metadata:           map[string]string{"tenant": "acme", "env": "prod"},
		CallerMetadataKeys: []string{"tenant", "env"},
		CreatedAt:          time.Now(),
		ExpiresAt:          time.Now().Add(time.Hour),
	})

	select {
	case got := <-gotCh:
		if !slices.Equal(got, []string{"tenant", "env"}) {
			t.Fatalf("providerFn caller metadata keys = %v, want [tenant env]", got)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for job with caller metadata keys")
	}

	worker.Submit(&Job{
		ID:           "job-no-keys",
		Status:       StatusQueued,
		EndpointType: "chat",
		Request:      &models.ChatCompletionRequest{Model: "synthetic-model"},
		Metadata:     map[string]string{"org_id": "org-1"},
		CreatedAt:    time.Now(),
		ExpiresAt:    time.Now().Add(time.Hour),
	})

	select {
	case got := <-gotCh:
		if len(got) != 0 {
			t.Fatalf("providerFn caller metadata keys = %v, want empty", got)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for job without caller metadata keys")
	}
}
