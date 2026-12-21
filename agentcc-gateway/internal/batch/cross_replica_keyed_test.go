package batch

import (
	"context"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestKeyedBatchCrossReplicaDeduplicatesAndExecutesOnce(t *testing.T) {
	store := newRepMemStore()
	var upstreamCalls atomic.Int32
	handler := func(_ context.Context, _ *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		upstreamCalls.Add(1)
		return &models.ChatCompletionResponse{ID: "chatcmpl-1"}, nil, nil
	}

	replicaA := NewSharedProcessor(handler, store)
	defer replicaA.Stop()
	replicaB := NewSharedProcessor(handler, store)
	defer replicaB.Stop()

	reqs := []*models.ChatCompletionRequest{{Model: "openai/gpt-4o-mini"}}
	first, err := replicaA.SubmitWithKey(context.Background(), "org-1", "idem-key-cross-replica", reqs, 1)
	if err != nil {
		t.Fatalf("replicaA.SubmitWithKey: %v", err)
	}

	// Before retry, replicaB can read the keyed batch via GetFor.
	foundOnB, err := replicaB.GetFor(first.ID, "org-1")
	if err != nil {
		t.Fatalf("replicaB.GetFor: %v", err)
	}
	if foundOnB.ID != first.ID || foundOnB.OrgID != "org-1" {
		t.Fatalf("replicaB.GetFor = %+v, want id=%q org=org-1", foundOnB, first.ID)
	}

	// Retry on replicaB returns the exact first batch without creating a second execution.
	retry, err := replicaB.SubmitWithKey(context.Background(), "org-1", "idem-key-cross-replica", reqs, 1)
	if err != nil {
		t.Fatalf("replicaB.SubmitWithKey retry: %v", err)
	}
	if retry.ID != first.ID {
		t.Fatalf("retry id = %q, want %q", retry.ID, first.ID)
	}

	// Wait for execution to complete and verify upstream ran exactly once.
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		cur, err := replicaB.GetFor(first.ID, "org-1")
		if err == nil && cur.GetStatus() == "completed" {
			break
		}
		time.Sleep(15 * time.Millisecond)
	}
	if got := upstreamCalls.Load(); got != 1 {
		t.Fatalf("upstream calls = %d, want 1 (cross-replica retry must not re-run)", got)
	}

	// Unkeyed batch created on replicaA is readable and cancellable on replicaB.
	unkeyed, err := replicaA.SubmitWithKey(context.Background(), "org-1", "", reqs, 1)
	if err != nil {
		t.Fatalf("replicaA unkeyed submit: %v", err)
	}
	if !strings.HasPrefix(unkeyed.ID, "batch-") {
		t.Fatalf("unexpected batch id %q", unkeyed.ID)
	}
	if _, err := replicaB.GetFor(unkeyed.ID, "org-1"); err != nil {
		t.Fatalf("replicaB.GetFor unkeyed: %v", err)
	}
}
