package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

// An Assistants run stream has answered 200 by the time it fails, and the
// status cannot change, so an error event is the only signal its client gets.
// Without one, a run stream cut at its deadline, by its upstream or at an
// event larger than streaming.MaxEventBytes ends like a finished one, only
// shorter (ported from cd292323's relayRunStream).

// assistantsStreamEndError is the error a run stream that stopped before its
// end reports, for the reason err gives: the gateway timeout of a deadline
// that cut it (streamCutError), the provider's error, or the read's. It is
// nil when the client left: nobody is reading.
func assistantsStreamEndError(ctx context.Context, rc *models.RequestContext, err error) *models.APIError {
	if cut := streamCutError(ctx, rc); cut != nil {
		return cut
	}
	if ctx.Err() != nil {
		return nil
	}
	var apiErr *models.APIError
	if errors.As(err, &apiErr) {
		return apiErr
	}
	return common.ReadError(err, 0, "assistants stream read")
}

// failAssistantsStream ends a run stream that stopped early with an error
// event, and records the error so the request is logged as the failure it
// was. A client that left gets nothing.
func failAssistantsStream(w http.ResponseWriter, flusher http.Flusher, ctx context.Context, rc *models.RequestContext, err error) {
	apiErr := assistantsStreamEndError(ctx, rc, err)
	if apiErr == nil {
		return
	}
	rc.AddError(apiErr)
	if _, writeErr := w.Write(assistantsStreamErrorEvent(apiErr)); writeErr != nil {
		return
	}
	flusher.Flush()
}

// assistantsStreamErrorEvent is an error as an Assistants stream event; the
// OpenAI SDKs raise on an error event whose data carries an error object. The
// message, type and code can be the provider's text, and lose every
// registered value and URL credential; so do the metadata's strings
// (models.RedactErrorMetadata), which repeat the provider's text.
func assistantsStreamErrorEvent(apiErr *models.APIError) []byte {
	data, _ := json.Marshal(models.ErrorResponse{Error: models.ErrorDetail{
		Message:  models.RedactForCaller(apiErr.Message),
		Type:     models.RedactForCaller(apiErr.Type),
		Param:    apiErr.Param,
		Code:     models.RedactForCaller(apiErr.Code),
		Metadata: models.RedactErrorMetadata(apiErr.Metadata),
	}})
	return fmt.Appendf(nil, "event: error\ndata: %s\n\n", data)
}

// assistantsFailureFrame reports whether ev is a failure other than an
// "event: error": a failed run or run step (thread.run.failed,
// thread.run.step.failed), whose last_error is the upstream's text, or a
// frame with no event: line that is an error.
func assistantsFailureFrame(ev streaming.Event) bool {
	if strings.HasSuffix(ev.Name, ".failed") {
		return true
	}
	if ev.Name != "" {
		return false
	}
	data := ev.Data()
	if !bytes.Contains(data, []byte(`"error"`)) {
		return false
	}
	var payload struct {
		Error json.RawMessage `json:"error"`
	}
	_ = json.Unmarshal(data, &payload)
	return len(payload.Error) > 0 && string(payload.Error) != "null"
}

// assistantsUpstreamStreamError is a failure the upstream reported inside its
// own run stream as an error event. The client gets the event as the upstream
// sent it; this is what records the request as failed rather than as a
// success.
func assistantsUpstreamStreamError(data []byte) *models.APIError {
	var payload struct {
		Message string `json:"message"`
		Error   struct {
			Message string `json:"message"`
		} `json:"error"`
	}
	_ = json.Unmarshal(data, &payload)
	for _, message := range []string{payload.Error.Message, payload.Message} {
		if message != "" {
			return models.ErrUpstreamProvider(0, privacy.RedactCredentials(message, common.ProviderRedacted))
		}
	}
	return models.ErrUpstreamProvider(0, "upstream reported an error in the stream")
}
