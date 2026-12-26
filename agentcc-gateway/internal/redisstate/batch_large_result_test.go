package redisstate

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/batch"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A batch with answers larger than DefaultBatchMaxCallBytes ends, and every
// replica reads them whole. A provider's answer is read up to 10 MiB.
func TestABatchWithLargeAnswersEnds(t *testing.T) {
	store, _, _ := newTestBatchStore(t)
	sizes := map[string]int{"small": 10, "under one call": 900 << 10, "over one call": 1536 << 10, "largest": 10 << 20}
	runs := batch.NewProcessor(func(_ context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		content, err := json.Marshal(strings.Repeat("a", sizes[req.Model]))
		return &models.ChatCompletionResponse{Model: req.Model, Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: content}}}}, nil, err
	}, batch.WithSharedStore(store, "replica-a"))
	t.Cleanup(runs.Stop)
	other := batch.NewProcessor(nil, batch.WithSharedStore(store, "replica-b"))
	t.Cleanup(other.Stop)

	var requests []*models.ChatCompletionRequest
	for model := range sizes {
		requests = append(requests, &models.ChatCompletionRequest{Model: model})
	}
	b, err := runs.SubmitFor(requests, len(requests), "", batch.Caller{OrgID: testBatchOrg})
	if err != nil {
		t.Fatal(err)
	}
	for name, replica := range map[string]*batch.Processor{"its own": runs, "another": other} {
		var read *batch.Batch
		for deadline := time.Now().Add(time.Minute); time.Now().Before(deadline); time.Sleep(50 * time.Millisecond) {
			// A slow machine can miss the time of one read.
			if read, err = replica.GetFor(b.ID, testBatchOrg); err == nil && read.GetStatus() != "processing" {
				break
			}
		}
		if err != nil {
			t.Fatal(err)
		}
		if status := read.GetStatus(); status != "completed" {
			t.Fatalf("on %s replica the batch reads %q, want completed", name, status)
		}
		for _, result := range read.GetResults() {
			if result.Status != "success" || result.Response == nil {
				t.Fatalf("on %s replica item %d reads %q", name, result.Index, result.Status)
			}
			if got, want := len(result.Response.Choices[0].Message.Content), sizes[result.Response.Model]+2; got != want {
				t.Errorf("on %s replica the answer of %q has %d bytes, want %d", name, result.Response.Model, got, want)
			}
		}
	}
}
