package server

import (
	"context"
	"encoding/json"
	"net/http"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// retryConsumesHold reports whether the attempt a retry follows (the latest
// one not skipped) is charged against the hold it reserved, so the retry must
// take its own (ReserveAdd): a managed attempt that is inclusive, reported
// usage or a charge, or was sent and left without usage
// (models.Attempt.DispatchedWithoutUsage: the credits plugin charges it at
// that hold). A retry that reused such a hold would be billed on top of it.
func retryConsumesHold(rc *models.RequestContext) bool {
	attempts := rc.AttemptsSnapshot()
	for i := len(attempts) - 1; i >= 0; i-- {
		a := attempts[i]
		if a.Outcome == models.OutcomeSkipped {
			continue
		}
		inclusive := a.Pricing != nil && a.Pricing.ReservePrice != nil && a.Pricing.ReservePrice.Inclusive != nil
		return a.BilledByUsage() || a.CredentialType == models.CredentialManaged && (inclusive || a.DispatchedWithoutUsage)
	}
	return false
}

// waitForStreamStart is waitForManagedStreamStart for a call that began at started, whose
// stream runs in live. Limits that only begin has, like that of the model, do not count
// the time for which the gateway let the stream wait for memory, and once real model
// activity is reported (models.StreamActivity, e.g. extended-thinking deltas) the attempt
// timeout runs as an idle limit from the latest activity rather than from started, while
// never exceeding live so a stalled or ping-only stream still fails over. longer reports
// that begin had ended before the stream began or failed.
func waitForStreamStart(begin, live context.Context, started time.Time, chunks <-chan models.StreamChunk, errs <-chan error, anyForm bool, received ...models.StreamChunk) (chunk *models.StreamChunk, prefixes []models.StreamChunk, longer bool, err error) {
	chunk, prefixes, err = waitForManagedStreamStartWithLive(begin, live, chunks, errs, anyForm, received...)
	until, limited := begin.Deadline()
	attemptTimeout := until.Sub(started)
	for limited && err == context.DeadlineExceeded && live.Err() == nil {
		waits := models.StreamIsPaused(live) // first: a wait that ends now is in Waited then
		left := time.Until(until) + answer.Waited(live, started)
		if attemptTimeout > 0 {
			if lastAct, ok := models.StreamLastActivity(live); ok {
				idleUntil := lastAct.Add(attemptTimeout)
				idleLeft := time.Until(idleUntil) + answer.Waited(live, lastAct)
				if idleLeft > left {
					left = idleLeft
				}
			}
		}
		if waits {
			left = max(left, 50*time.Millisecond) // then it looks again
		}
		if left <= 0 {
			break
		}
		longer = true
		more, end := context.WithTimeout(live, left)
		chunk, prefixes, err = waitForManagedStreamStartWithLive(more, live, chunks, errs, anyForm, prefixes...)
		end()
	}
	if err == context.DeadlineExceeded && models.StreamIsPaused(live) {
		waited := models.ErrGatewayTimeout("upstream provider request timed out")
		waited.WaitedForMemory = true
		err = waited
	}
	return chunk, prefixes, longer, err
}

// waitForManagedStreamStart does not confuse HTTP acceptance or role-only
// metadata with model output. Keep reported usage even if an upstream fails
// before output: a real usage report is billable, an invented empty one is not.
// Startup is credential-independent: BYOK error evidence must not commit a
// success and suppress the remaining fallback chain. Pricing still uses each
// attempt's credential type, so preserving BYOK usage does not add a managed fee.
// Adapters enqueue their terminal error before closing chunks. Read chunks
// first so buffered output/usage cannot lose a select race to that error.
// With anyForm a second chunk with a choice shows that the model works, in whatever
// form it does: the limit on a stream's first words is met then (models.StreamStarted).
const maxStreamPrefixChunks = 128
const maxStreamPrefixBytes = 64 * 1024

func waitForManagedStreamStart(ctx context.Context, chunks <-chan models.StreamChunk, errs <-chan error, anyForm bool, admitted ...models.StreamChunk) (*models.StreamChunk, []models.StreamChunk, error) {
	return waitForManagedStreamStartWithLive(ctx, ctx, chunks, errs, anyForm, admitted...)
}

func waitForManagedStreamStartWithLive(ctx, live context.Context, chunks <-chan models.StreamChunk, errs <-chan error, anyForm bool, admitted ...models.StreamChunk) (*models.StreamChunk, []models.StreamChunk, error) {
	var pending models.StreamChunk
	var prefixes []models.StreamChunk
	requiredChunks, requiredBytes := 0, 0
	metadataChunks, metadataBytes := 0, 0
	seen := false
	var liveDone <-chan struct{}
	if live != nil && live != ctx {
		liveDone = live.Done()
	}
	for {
		var chunk models.StreamChunk
		var ok bool
		if len(admitted) > 0 {
			// A caller may already have observed admission through the shared
			// startup gate. Inspect that chunk without a forwarding goroutine.
			chunk, ok = admitted[0], true
			admitted = admitted[1:]
		} else {
			select {
			case chunk, ok = <-chunks:
			case <-ctx.Done():
				// As in awaitCanonicalStreamStart: a chunk queued at the same
				// moment as the cancel is read, so the stream starts (and its
				// usage is kept) whichever of the two this select saw first.
				// A closed channel is still the cancel, not an upstream error.
				queued := false
				select {
				case next, more := <-chunks:
					if more {
						chunk, ok, queued = next, true, true
					}
				default:
				}
				if !queued {
					return &pending, prefixes, closedStreamOutcome(ctx, errs).err
				}
			case <-liveDone:
				// The stream's own upstream context (attemptCtx) can end before
				// sibling beginCtx receives propagated cancellation from their
				// shared parent. Drain any already-queued chunk first, then
				// report live's outcome rather than falling through to 502.
				queued := false
				select {
				case next, more := <-chunks:
					if more {
						chunk, ok, queued = next, true, true
					}
				default:
				}
				if !queued {
					return &pending, prefixes, closedStreamOutcome(live, errs).err
				}
			}
		}
		if !ok {
			// A close read after the request or stream context ended is that
			// context's end (the adapter stops on live.Done() without writing
			// to errs): answer it as the Done case does, whichever the select
			// saw first, even if ctx's cancellation has not yet propagated.
			if ctx.Err() != nil {
				return &pending, nil, closedStreamOutcome(ctx, errs).err
			}
			if live != nil && live.Err() != nil {
				return &pending, nil, closedStreamOutcome(live, errs).err
			}
			select {
			case err := <-errs:
				if err != nil {
					return &pending, nil, err
				}
			default:
			}
			return &pending, nil, models.ErrUpstreamProvider(http.StatusBadGateway, "upstream stream closed before model output")
		}
		if chunkShowsWork(chunk) || anyForm && seen && len(chunk.Choices) > 0 {
			models.StreamStarted(ctx) // also by reasoning that is only kept for later here
			models.StreamActivity(ctx)
		}
		seen = true
		if chunk.Usage != nil {
			pending.Usage = models.MergeUsage(pending.Usage, chunk.Usage)
		}
		if tier := chunk.AnsweredTier(); tier != "" {
			pending.ServiceTier = tier
		}
		identity := models.GenerationFromResponse(&pending)
		identity.Observe(models.GenerationFromResponse(&chunk))
		pending.ID, pending.Model, pending.UpstreamProvider = identity.ID, identity.ServedModel, identity.Provider
		pending.GenerationConflict = identity.Conflict
		var output streamedOutput
		output.observe(chunk)
		finished, failed, hasTools, hasImages := false, false, false, false
		hasContinuation := false
		for _, choice := range chunk.Choices {
			hasTools = hasTools || len(choice.Delta.ToolCalls) > 0
			if raw := choice.Delta.ReasoningDetails; len(raw) > 0 {
				var details []struct {
					Type string          `json:"type"`
					Data json.RawMessage `json:"data"`
				}
				// Required continuation state includes incremental data-only
				// fragments. Unknown shapes are retained conservatively; text
				// summaries remain independently bounded optional metadata.
				if json.Unmarshal(raw, &details) != nil {
					hasContinuation = true
				}
				for _, detail := range details {
					hasContinuation = hasContinuation || detail.Type == "reasoning.encrypted" || len(detail.Data) > 0
				}
			}
			// Generated images are output, not best-effort role metadata.
			// In particular, an image larger than the metadata prefix budget
			// must start the stream, never be silently dropped from it.
			var images []json.RawMessage
			if len(choice.Delta.Images) != 0 && json.Unmarshal(choice.Delta.Images, &images) == nil && len(images) > 0 {
				hasImages = true
			}
			if choice.FinishReason != nil && *choice.FinishReason != "" {
				if *choice.FinishReason == "error" {
					failed = true
				} else {
					finished = true
				}
			}
		}
		// A completed empty answer is still a generation, not a pre-output
		// failure to retry. Metadata followed only by EOF/error is not.
		if output.chars == 0 && !hasImages && !finished {
			if failed {
				continue
			}
			encoded, err := json.Marshal(chunk)
			if hasTools || hasContinuation {
				if err != nil || requiredChunks >= maxStreamPrefixChunks || len(encoded) > maxStreamPrefixBytes-requiredBytes {
					return &pending, nil, models.ErrUpstreamProvider(http.StatusBadGateway, "upstream required prefix exceeds stream limit")
				}
				requiredChunks++
				requiredBytes += len(encoded)
			} else {
				// Optional metadata cannot crowd out tool identity or signatures.
				if err != nil || metadataChunks >= maxStreamPrefixChunks || len(encoded) > maxStreamPrefixBytes-metadataBytes {
					continue
				}
				metadataChunks++
				metadataBytes += len(encoded)
			}
			prefixes = append(prefixes, chunk)
			continue
		}
		chunk.Usage = pending.Usage
		chunk.GenerationConflict = pending.GenerationConflict
		if chunk.ID == "" {
			chunk.ID = pending.ID
		}
		if chunk.Model == "" {
			chunk.Model = pending.Model
		}
		if chunk.UpstreamProvider == "" {
			chunk.UpstreamProvider = pending.UpstreamProvider
		}
		return &chunk, prefixes, nil
	}
}
