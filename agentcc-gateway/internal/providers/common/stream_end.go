package common

import (
	"context"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// StreamEnd tells a stream that a provider broke off from one that has ended. It sees each
// chunk before it is sent.
type StreamEnd struct {
	// output is set by a part of an answer, finished by the finish_reason of any choice.
	output, finished bool
	// choices has every choice that began, and whether its finish_reason has come.
	choices map[int]bool
}

// Sees notes what chunk brings: a part of the answer, or its finish_reason.
func (e *StreamEnd) Sees(chunk *models.StreamChunk) {
	for i := range chunk.Choices {
		c := &chunk.Choices[i]
		finished := c.FinishReason != nil && *c.FinishReason != ""
		if e.choices == nil {
			e.choices = make(map[int]bool, 1)
		}
		e.choices[c.Index] = e.choices[c.Index] || finished
		e.finished = e.finished || finished
		e.output = e.output || c.Delta.Content != nil && *c.Delta.Content != "" ||
			c.Delta.ReasoningContent != nil && *c.Delta.ReasoningContent != "" || c.Delta.CallBytes() > 0
	}
}

// Complete reports whether the answer is whole: a choice began, and every choice that began
// has its finish_reason.
func (e *StreamEnd) Complete() bool {
	for _, finished := range e.choices {
		if !finished {
			return false
		}
	}
	return len(e.choices) > 0
}

// Err is the error of a stream whose connection is closed: one that brought a part of an
// answer, and not the finish_reason of every choice that began, is broken. One without any
// output is the server's to judge, and one that the caller left is no failure of the provider.
func (e *StreamEnd) Err(ctx context.Context) *models.APIError {
	if ctx.Err() != nil || !e.output && !e.finished || e.Complete() {
		return nil
	}
	return models.ErrStreamEnded("upstream stream ended before completing")
}

// ReadFailed reports whether err, of a read that failed, is the stream's error. It is not
// once the answer is Complete, however its connection closes. A stream that is still open
// when its time is over is a timeout all the same, and one that the caller left is no
// failure of the provider.
func (e *StreamEnd) ReadFailed(ctx context.Context, err error) bool {
	return ctx.Err() == nil && (!e.Complete() || ReadTimedOut(err))
}
