package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

// keepAliveTypes are the events that upstreams send to keep a connection open.
var keepAliveTypes = map[string]bool{"ping": true, "keepalive": true, "heartbeat": true}

// keepsAlive reports whether an upstream sent ev only to keep the connection
// open: such an event, comments, or an event without data. A relayed stream has
// not begun with it, and does not end with it.
func keepsAlive(ev streaming.Event) bool {
	if keepAliveTypes[ev.Name] {
		return true
	}
	hasData := false
	for line := range bytes.Lines(ev.Raw) {
		field, value, _ := bytes.Cut(bytes.TrimRight(line, "\r\n"), []byte{':'})
		switch string(field) {
		case "data":
			hasData = hasData || len(bytes.TrimSpace(value)) > 0
		case "", "event", "id", "retry": // "" is an empty line or a comment
		default:
			return false // bytes that are no events
		}
	}
	if !hasData {
		return true
	}
	if ev.Name != "" {
		return false
	}
	var data struct {
		Type string `json:"type"`
	}
	return json.Unmarshal(ev.Data(), &data) == nil && keepAliveTypes[data.Type]
}

// errServerShutdown is the cancellation cause applied to active request
// contexts when graceful shutdown reaches its deadline, so streaming handlers
// can emit an error event, record partial usage/cost, and log the request
// before the process exits.
var errServerShutdown = models.ErrServerShutdown

// isServerShutdown reports whether ctx was canceled because the gateway
// reached its shutdown deadline.
func isServerShutdown(ctx context.Context) bool {
	return ctx != nil && errors.Is(models.EndCause(ctx), errServerShutdown)
}

// errServerShutdownAPI is the gateway-owned 503 error event sent when a stream
// is interrupted because the gateway hit its shutdown deadline.
func errServerShutdownAPI() *models.APIError {
	return &models.APIError{
		Status:  http.StatusServiceUnavailable,
		Type:    models.ErrTypeServer,
		Code:    "server_shutdown",
		Message: "gateway is shutting down before the stream finished",
	}
}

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
	if isServerShutdown(reqCtx) || isServerShutdown(callCtx) {
		return errServerShutdownAPI()
	}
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
	if rc != nil && errors.Is(ctx.Err(), context.Canceled) && !isServerShutdown(ctx) {
		rc.SetMetadata("call_end", "client_cancelled")
	}
}
