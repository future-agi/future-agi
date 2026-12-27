package server

import (
	"context"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/batch"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// batchItem is one request of a submitted batch, nil for a null, with what it takes in
// memory.
type batchItem struct {
	request *models.ChatCompletionRequest
	size    middleware.BatchItemSize
}

func (i *batchItem) UnmarshalJSON(raw []byte) error {
	*i = batchItem{}
	if string(raw) == "null" {
		return nil
	}
	i.size = middleware.SizeOfBatchItem(raw)
	i.request = new(models.ChatCompletionRequest)
	return i.request.UnmarshalJSON(raw) // not json.Unmarshal, which would read the text once more
}

// roomForBatch gets the room that the batch of items holds until it ends. The submit of
// the caller it returns takes care of it from then on. A refusal is the answer. A submit
// that repeats the batch of idempotencyKey starts none and needs no room.
func (s *Server) roomForBatch(ctx context.Context, caller batch.Caller, id auth.Identity, idempotencyKey string, items []batchItem, maxConc int) (batch.Caller, []*models.ChatCompletionRequest, *models.APIError) {
	requests := make([]*models.ChatCompletionRequest, len(items))
	sizes := make([]middleware.BatchItemSize, len(items))
	for i, item := range items {
		requests[i], sizes[i] = item.request, item.size
	}
	if s.batchProcessor.Repeats(caller, idempotencyKey) {
		return caller, requests, nil
	}
	room, refusal := s.bodyBudget.RoomForBatch(ctx, id, checksOfKey(ctx, s.engine, id), sizes, batch.AtOnce(maxConc, len(items)))
	if room != nil {
		caller = caller.WithRoom(room)
	}
	return caller, requests, refusal
}
