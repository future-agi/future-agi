package server

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A select between two ready cases picks either at random, so each case runs
// many times: a start that depends on the pick fails within a few rounds.
const streamStartCancelRounds = 200

// A chunk already queued when the client cancels starts the stream, with its
// output and usage, whichever of the two the start gate sees first.
func TestStreamStartPrefersAQueuedChunkOverACancel(t *testing.T) {
	for i := 0; i < streamStartCancelRounds; i++ {
		content := "hello"
		chunks := make(chan models.StreamChunk, 1)
		chunks <- models.StreamChunk{
			ID:      "chatcmpl-queued",
			Choices: []models.StreamChoice{{Delta: models.Delta{Content: &content}}},
			Usage:   &models.Usage{PromptTokens: 3, CompletionTokens: 1},
		}
		errs := make(chan error, 1)
		ctx, cancel := context.WithCancel(context.Background())
		cancel()

		got, _, err := waitForManagedStreamStart(ctx, chunks, errs, false)

		if err != nil || got == nil || len(got.Choices) == 0 || got.Usage == nil || got.Usage.PromptTokens != 3 {
			t.Fatalf("round %d: queued output lost to the cancel: chunk=%+v err=%v", i, got, err)
		}
	}
}

// A stream the adapter closed because the client left reads as the cancel,
// never as an upstream failure, whichever the start gate sees first.
func TestStreamStartClosedOnCancelIsTheCancel(t *testing.T) {
	for i := 0; i < streamStartCancelRounds; i++ {
		chunks := make(chan models.StreamChunk)
		close(chunks)
		errs := make(chan error, 1)
		ctx, cancel := context.WithCancel(context.Background())
		cancel()

		_, _, err := waitForManagedStreamStart(ctx, chunks, errs, false)

		if !errors.Is(err, context.Canceled) {
			t.Fatalf("round %d: a close after the cancel read as %v, want context.Canceled", i, err)
		}
	}
}

// As closedStreamOutcome rules: a client who left is the cancel even with a
// provider error queued, and a deadline keeps the provider's queued error.
func TestStreamStartClosedWithAQueuedErrorFollowsTheOutcomeRule(t *testing.T) {
	upstream := errors.New("upstream refused before output")
	for _, tc := range []struct {
		name string
		ctx  func() context.Context
		want error
	}{
		{"client cancel", func() context.Context {
			ctx, cancel := context.WithCancel(context.Background())
			cancel()
			return ctx
		}, context.Canceled},
		{"deadline", func() context.Context {
			ctx, cancel := context.WithDeadline(context.Background(), time.Unix(0, 0))
			t.Cleanup(cancel)
			return ctx
		}, upstream},
	} {
		t.Run(tc.name, func(t *testing.T) {
			for i := 0; i < streamStartCancelRounds; i++ {
				chunks := make(chan models.StreamChunk)
				close(chunks)
				errs := make(chan error, 1)
				errs <- upstream

				_, _, err := waitForManagedStreamStart(tc.ctx(), chunks, errs, false)

				if !errors.Is(err, tc.want) {
					t.Fatalf("round %d: got %v, want %v", i, err, tc.want)
				}
			}
		})
	}
}
