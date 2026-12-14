package server

import (
	"context"
	"errors"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// streamDeadlineError is the error a stream ends with when the request
// reached its deadline mid-stream (reqCtx ended with DeadlineExceeded): the
// stream has answered 200 and the status cannot change, so a gateway_timeout
// error event is the only signal the client gets, and the request is
// recorded as that 504 before its post-plugins run. Without it, a stream cut
// at its deadline ends like a finished one, only shorter.
//
// It is streamCutError's event for the stream's upstream call (callCtx), the
// one the stream ends with when its chunks close at the same deadline, else
// the same for the request's context. nil when the client left (nobody is
// reading) or the request has not ended.
func streamDeadlineError(reqCtx, callCtx context.Context, rc *models.RequestContext) *models.APIError {
	if reqCtx == nil || !errors.Is(reqCtx.Err(), context.DeadlineExceeded) {
		return nil
	}
	if apiErr := streamCutError(callCtx, rc); apiErr != nil {
		return apiErr
	}
	return streamCutError(reqCtx, rc)
}

// markClientCancelled records that the client left a stream, so the request
// log reports 499 client_cancelled instead of a 200 for a stream that never
// finished. A deadline is not a cancel and is left to the error path.
func markClientCancelled(ctx context.Context, rc *models.RequestContext) {
	if rc != nil && errors.Is(ctx.Err(), context.Canceled) {
		rc.SetMetadata("call_end", "client_cancelled")
	}
}

func waitForFirstStreamChunkWithErrCh(ctx context.Context, chunks <-chan models.StreamChunk, errCh <-chan error) (*models.StreamChunk, <-chan error, error) {
	isEmptyAck := func(c models.StreamChunk) bool {
		return c.Acknowledgement && len(c.Choices) == 0 && c.Usage == nil
	}
	// Handle a queued failure exactly like one selected while waiting. A
	// provider queues its output before its terminal error, while an empty
	// acknowledgement carries no payload and must not suppress startup fallback.
	onError := func(err error) (*models.StreamChunk, <-chan error, error) {
		for {
			select {
			case chunk, ok := <-chunks:
				if !ok {
					return nil, errCh, err
				}
				if isEmptyAck(chunk) {
					continue
				}
				saved := make(chan error, 1)
				saved <- err
				close(saved)
				return &chunk, saved, nil
			default:
				return nil, errCh, err
			}
		}
	}
	if err := pendingStreamOutcome(errCh); err != nil {
		return onError(err)
	}

	for {
		select {
		case chunk, ok := <-chunks:
			if !ok {
				// A provider sends its error before it closes chunks, and
				// sends none once ctx is done; see closedStreamError.
				if outcome := closedStreamOutcome(ctx, errCh); outcome.err != nil {
					return nil, errCh, outcome.err
				}
				return nil, errCh, models.ErrUpstreamProvider(http.StatusBadGateway, "upstream stream closed before sending any chunks")
			}
			if isEmptyAck(chunk) {
				if err := pendingStreamOutcome(errCh); err != nil {
					return onError(err)
				}
			}
			return &chunk, errCh, nil
		case err, ok := <-errCh:
			if !ok {
				errCh = nil
				continue
			}
			if err != nil {
				return onError(err)
			}
		case <-ctx.Done():
			return nil, errCh, closedStreamOutcome(ctx, errCh).err
		}
	}
}
