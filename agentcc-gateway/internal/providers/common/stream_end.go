package common

import (
	"context"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// StreamEnd tells a stream that a provider broke off from one that has ended. It sees each
// chunk before it is sent.
type StreamEnd struct{ output, finished bool }

// Sees notes what chunk brings: a part of the answer, or its finish_reason.
func (e *StreamEnd) Sees(chunk *models.StreamChunk) {
	for i := range chunk.Choices {
		c := &chunk.Choices[i]
		e.finished = e.finished || c.FinishReason != nil && *c.FinishReason != ""
		e.output = e.output || c.Delta.Content != nil && *c.Delta.Content != "" ||
			c.Delta.ReasoningContent != nil && *c.Delta.ReasoningContent != "" || c.Delta.CallBytes() > 0
	}
}

// Err is the error of a stream whose connection is closed: one that brought a part of an
// answer and no finish_reason is broken. One without any output is the server's to judge,
// and one that the caller left is no failure of the provider.
func (e *StreamEnd) Err(ctx context.Context) *models.APIError {
	if ctx.Err() != nil || !e.output || e.finished {
		return nil
	}
	return models.ErrStreamEnded("upstream stream ended before completing")
}
