package batch

import (
	"context"
	"errors"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestLocalKeyedBatchRefusesRetryAfterExpiry(t *testing.T) {
	var calls atomic.Int32
	handler := func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		calls.Add(1)
		return &models.ChatCompletionResponse{ID: "resp-1"}, nil, nil
	}
	p := NewProcessor(handler)
	p.retention = 20 * time.Millisecond
	defer p.Stop()

	reqs := []*models.ChatCompletionRequest{{Model: "gpt-4o"}}
	b, err := p.SubmitWithKey(context.Background(), "org-local", "idem-expire-local", reqs, 1)
	if err != nil {
		t.Fatalf("first SubmitWithKey: %v", err)
	}

	deadline := time.Now().Add(2 * time.Second)
	for b.GetCompletedAt() == nil && time.Now().Before(deadline) {
		time.Sleep(5 * time.Millisecond)
	}
	if b.GetCompletedAt() == nil {
		t.Fatalf("batch did not complete in time")
	}

	// Advance past retention and evict.
	p.evictExpiredLocal(b.GetCompletedAt().Add(time.Second))

	if _, err := p.SubmitWithKey(context.Background(), "org-local", "idem-expire-local", reqs, 1); !errors.Is(err, ErrIdempotencyKeyExpired) {
		t.Fatalf("retry after local expiry = %v, want ErrIdempotencyKeyExpired", err)
	}
	if got := calls.Load(); got != 1 {
		t.Fatalf("handler calls = %d, want 1 (expired key must not re-run)", got)
	}
}
