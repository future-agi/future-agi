package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// incompleteStreamError is the gateway-owned error for an upstream stream
// that closed cleanly (EOF) before sending its terminal event.
func incompleteStreamError() *models.APIError {
	return &models.APIError{
		Status:  http.StatusBadGateway,
		Type:    models.ErrTypeUpstream,
		Code:    "upstream_error",
		Message: "upstream stream ended before completing",
	}
}

// anthropicTerminalEvent reports whether an Anthropic SSE event marks the
// end of a message stream.
func anthropicTerminalEvent(name string, data []byte) bool {
	if name == "message_stop" {
		return true
	}
	if name != "" {
		return false
	}
	var ev struct {
		Type string `json:"type"`
	}
	return json.Unmarshal(data, &ev) == nil && ev.Type == "message_stop"
}

// genaiTerminalEvent reports whether a GenAI SSE chunk carries a terminal
// finish reason or prompt block reason.
func genaiTerminalEvent(data []byte) bool {
	var chunk struct {
		Candidates []struct {
			FinishReason string `json:"finishReason"`
		} `json:"candidates"`
		PromptFeedback *struct {
			BlockReason string `json:"blockReason"`
		} `json:"promptFeedback"`
	}
	if json.Unmarshal(data, &chunk) != nil {
		return false
	}
	for _, c := range chunk.Candidates {
		if c.FinishReason != "" && c.FinishReason != "FINISH_REASON_UNSPECIFIED" {
			return true
		}
	}
	if chunk.PromptFeedback != nil && chunk.PromptFeedback.BlockReason != "" && chunk.PromptFeedback.BlockReason != "BLOCK_REASON_UNSPECIFIED" {
		return true
	}
	return false
}

// assistantsTerminalEvent reports whether an Assistants SSE event marks the
// end of a run stream.
func assistantsTerminalEvent(name string, data []byte) bool {
	return name == "done" || (name == "" && bytes.Equal(bytes.TrimSpace(data), []byte("[DONE]")))
}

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
