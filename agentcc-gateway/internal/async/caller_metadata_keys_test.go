package async

import (
	"context"
	"encoding/json"
	"slices"
	"testing"
	"time"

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

func TestWorkerPassesCallerMetadataKeysInContext(t *testing.T) {
	store := NewStore()
	gotCh := make(chan []string, 2)
	execFn := func(ctx context.Context) (*Execution, error) {
		keys := CallerMetadataKeysFromContext(ctx)
		gotCh <- slices.Clone(keys)
		if len(keys) > 0 {
			// Mutating the returned slice must not affect subsequent reads.
			keys[0] = "mutated"
			if reRead := CallerMetadataKeysFromContext(ctx); len(reRead) == 0 || reRead[0] == "mutated" {
				t.Errorf("CallerMetadataKeysFromContext aliased backing slice: %v", reRead)
			}
		}
		return &Execution{Response: &models.ChatCompletionResponse{ID: "resp-1", Model: "synthetic-model"}}, nil
	}
	worker := NewWorker(store, WorkerConfig{MaxWorkers: 1})
	worker.Start()
	defer worker.Stop()

	worker.Submit(&Job{
		ID:                 "job-with-keys",
		Status:             StatusQueued,
		EndpointType:       "chat",
		Request:            &models.ChatCompletionRequest{Model: "synthetic-model"},
		Metadata:           map[string]string{"tenant": "acme", "env": "prod"},
		CallerMetadataKeys: []string{"tenant", "env"},
		Exec:               execFn,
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
		Exec:         execFn,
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
