package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

// proxyRunCall relays a call that starts or continues a run, through the
// pipeline: pre-plugins may refuse it (auth, rate limits, budgets), and
// post-plugins log it. The tokens a run spends are known only when it
// finishes, so they are charged then — on this call's stream, or on a later
// poll — once, by whichever call takes the run's pending charge.
func (h *Handlers) proxyRunCall(w http.ResponseWriter, ctx context.Context, rc *models.RequestContext, ap providers.AssistantsProvider, upstreamPath string, body []byte, startsRun bool) {
	if rc.IsStream {
		// Pre-plugins only; the relay runs the post-plugins when it ends.
		if err := h.engine.Process(ctx, rc, func(context.Context, *models.RequestContext) error { return nil }); err != nil {
			models.WriteErrorFromError(w, err)
			return
		}
		h.relayRunStream(w, ctx, rc, ap, upstreamPath, body, startsRun)
		return
	}

	var respBody []byte
	var status int
	var respHeaders http.Header
	// The upstream status the provider returned with its error, if it
	// returned one; Process can also fail after a call that succeeded.
	var errStatus int
	err := h.engine.Process(ctx, rc, func(callCtx context.Context, callRC *models.RequestContext) error {
		var callErr error
		respBody, status, respHeaders, callErr = ap.ProxyAssistantsRequest(callCtx, http.MethodPost, upstreamPath, body, nil)
		if callErr != nil {
			errStatus = status
			return callErr
		}
		if status >= http.StatusBadRequest {
			// Relayed by writeAssistantsResponse, and logged as the failure it is.
			callRC.AddError(models.ErrUpstreamProvider(status, fmt.Sprintf("assistants error (HTTP %d)", status)))
			return nil
		}
		h.observeRun(callCtx, callRC, respBody, startsRun)
		return nil
	})
	if err != nil {
		models.WriteErrorFromError(w, withheldProviderError(rc, errStatus, err))
		return
	}
	h.writeAssistantsResponse(w, rc, respBody, status, respHeaders)
}

// relayRunStream relays a run's event stream, charging the run if it
// finishes on it, and ends a stream that fails with an error event.
func (h *Handlers) relayRunStream(w http.ResponseWriter, ctx context.Context, rc *models.RequestContext, ap providers.AssistantsProvider, upstreamPath string, body []byte, startsRun bool) {
	finalize := func(detach bool) {
		pluginCtx := ctx
		if detach {
			pluginCtx = context.Background()
		}
		h.engine.RunPostPlugins(pluginCtx, rc)
	}

	stream, status, respHeaders, err := ap.StreamAssistantsRequest(ctx, http.MethodPost, upstreamPath, body, nil)
	if err != nil {
		rc.AddError(err)
		models.WriteErrorFromError(w, withheldProviderError(rc, status, err))
		finalize(false)
		return
	}
	defer stream.Close()

	h.setAgentccHeaders(w, rc)
	forwardAssistantsHeaders(w, rc, respHeaders)
	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "no-cache")
	w.Header().Set("Connection", "keep-alive")
	w.WriteHeader(http.StatusOK)

	flusher, ok := w.(http.Flusher)
	if !ok {
		slog.Warn("streaming not supported by server", "request_id", rc.RequestID)
		finalize(true)
		return
	}
	flusher.Flush()

	// A step can fail before the run reports its final usage. After reporting
	// a failure, keep observing the run for accounting only.
	reported := false
	fail := func(err error) {
		if !reported {
			if apiErr := streamEndError(ctx, err); apiErr != nil {
				rc.AddError(apiErr)
				writeAndFlush(w, flusher, assistantsStreamErrorEvent(apiErr))
			}
		}
		finalize(ctx.Err() != nil)
	}

	events := streaming.NewEventReader(stream)
	for {
		ev, readErr := events.Next()
		if readErr != nil && readErr != io.EOF {
			// The event the error cut off is not forwarded: run into the error
			// event, it would hide that event from the client's parser. The
			// log and the event name the kind of failure only: a read error's
			// own text names the connection's addresses.
			slog.Warn("error reading assistants stream", "request_id", rc.RequestID, "error", common.NativeRelayFailure(readErr))
			fail(common.RelayReadError(readErr, 0, "assistants stream"))
			return
		}
		data := ev.Data()
		if strings.HasPrefix(ev.Name, "thread.run.") {
			h.observeRun(ctx, rc, data, startsRun && ev.Name == "thread.run.created")
		}
		out := ev.Raw
		if reported {
			out = nil
		} else if apiErr := nativeStreamError(ev.Name, data); apiErr != nil {
			rc.AddError(apiErr)
			out = assistantsStreamErrorEvent(apiErr)
			reported = true
		}
		if len(out) > 0 {
			if _, writeErr := w.Write(out); writeErr != nil {
				slog.Warn("error writing assistants stream", "request_id", rc.RequestID, "error", writeErr)
				finalize(true)
				return
			}
			flusher.Flush()
		}
		switch {
		case readErr == io.EOF:
			finalize(false)
			return
		case ctx.Err() != nil:
			fail(ctx.Err())
			return
		}
	}
}

// observeRun looks at a run object the gateway relayed. A run this call
// started is remembered, so its usage can be charged when it finishes. A
// finished run is charged now if its pending charge is still there: the
// charge moves onto rc, with the attribution of the call that started it.
// It reports whether rc now carries a charge.
func (h *Handlers) observeRun(ctx context.Context, rc *models.RequestContext, data []byte, startsRun bool) bool {
	if h.runCharges == nil {
		return false
	}
	var run struct {
		ID     string                     `json:"id"`
		Object string                     `json:"object"`
		Status string                     `json:"status"`
		Model  string                     `json:"model"`
		Usage  *models.AssistantsRunUsage `json:"usage"`
	}
	if json.Unmarshal(data, &run) != nil || run.ID == "" || run.Object != "thread.run" {
		return false
	}
	if startsRun {
		h.runCharges.Put(ctx, run.ID, newPendingCharge(rc, run.Model))
	}
	if !runFinished(run.Status) || run.Usage == nil || run.Usage.TotalTokens == 0 {
		return false
	}
	charge, ok := h.runCharges.Take(ctx, run.ID)
	if !ok {
		return false // not started through the gateway, or charged already
	}

	// The charge is the starter's, so its attribution replaces the caller's
	// rather than merging over it: a poller's org, team or tags must not
	// apply to a run it did not start.
	for key := range rc.Metadata {
		delete(rc.Metadata, key)
	}
	for key, value := range charge.Metadata {
		switch key {
		case models.MetadataVideoID, models.MetadataVideoSettlement, models.MetadataVideoCostUSD,
			models.MetadataVideoGlobalScopes, models.MetadataVideoWire:
			// A run is not a video request, so it carries none of the video
			// lifecycle's keys: its spend is recorded as usual, whatever the
			// stored charge holds.
			continue
		case "model_alias", "rbac_team":
			// Neither belongs to a run: aliases are resolved only on the chat
			// and Anthropic paths, and the team comes from key_team, which the
			// budget prefers. A stored value cannot discount the run or move
			// its spend to another team.
			continue
		}
		rc.Metadata[key] = value
	}
	rc.UserID = charge.UserID
	model := run.Model
	if model == "" {
		model = charge.Model
	}
	rc.Model, rc.ResolvedModel = model, model
	if charge.Provider != "" {
		rc.Provider = charge.Provider
	}
	rc.Metadata["run_id"] = run.ID
	rc.Response = &models.ChatCompletionResponse{
		Model: model,
		Usage: &models.Usage{
			PromptTokens:     run.Usage.PromptTokens,
			CompletionTokens: run.Usage.CompletionTokens,
			TotalTokens:      run.Usage.TotalTokens,
		},
	}
	return true
}

// runFinished reports whether a run's status is final. A run spends tokens
// until then, whatever the outcome.
func runFinished(status string) bool {
	switch status {
	case "completed", "failed", "incomplete", "expired", "cancelled":
		return true
	}
	return false
}

// assistantsStreamErrorEvent is an error as an Assistants stream event; the
// OpenAI SDKs raise on an error event whose data carries an error object.
func assistantsStreamErrorEvent(apiErr *models.APIError) []byte {
	data, _ := json.Marshal(models.ErrorResponse{Error: models.ErrorDetail{
		Message: models.RedactForCaller(apiErr.Message),
		Type:    apiErr.Type,
		Param:   apiErr.Param,
		Code:    apiErr.Code,
	}})
	return fmt.Appendf(nil, "event: error\ndata: %s\n\n", data)
}

// writeAssistantsResponse writes a relayed Assistants response. A body whose
// status is outside 2xx, an error status or a redirect the provider did not
// follow, and that quotes a credential (see withholdUpstreamError), is not
// relayed: the caller gets the same status with a fixed message, the
// gateway's request id as x-request-id, and none of the upstream's headers.
func (h *Handlers) writeAssistantsResponse(w http.ResponseWriter, rc *models.RequestContext, respBody []byte, statusCode int, respHeaders http.Header) {
	h.setAgentccHeaders(w, rc)
	if statusCode == 0 {
		statusCode = http.StatusOK
	}
	if (statusCode < http.StatusOK || statusCode >= http.StatusMultipleChoices) && withholdUpstreamError(rc, statusCode, respBody) {
		// The request id is the gateway's own, sent as on any relayed answer.
		if rc.RequestID != "" {
			w.Header().Set("x-request-id", rc.RequestID)
		}
		models.WriteError(w, &models.APIError{
			Status:  statusCode,
			Type:    assistantsErrorType(statusCode),
			Code:    fmt.Sprintf("provider_%d", statusCode),
			Message: upstreamErrorWithheld,
		})
		return
	}
	forwardAssistantsHeaders(w, rc, respHeaders)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(statusCode)
	w.Write(respBody)
}

// assistantsErrorType is the OpenAI error type for an upstream error status,
// as the gateway's other per-status mappings for OpenAI-format errors give it.
func assistantsErrorType(statusCode int) string {
	switch {
	case statusCode == http.StatusUnauthorized:
		return models.ErrTypeAuthentication
	case statusCode == http.StatusForbidden:
		return models.ErrTypePermission
	case statusCode == http.StatusNotFound:
		return models.ErrTypeNotFound
	case statusCode == http.StatusTooManyRequests:
		return models.ErrTypeRateLimit
	case statusCode >= http.StatusBadRequest && statusCode < http.StatusInternalServerError:
		return models.ErrTypeInvalidRequest
	default:
		return models.ErrTypeUpstream
	}
}

// forwardAssistantsHeaders copies the upstream headers a client may see onto
// a relayed Assistants or Vector Stores response. Headers that describe the
// provider account (such as its organization) stay behind. The client gets
// the gateway's request id as x-request-id; the upstream one is logged.
func forwardAssistantsHeaders(w http.ResponseWriter, rc *models.RequestContext, respHeaders http.Header) {
	for _, key := range []string{"openai-processing-ms", "openai-version"} {
		if v := respHeaders.Get(key); v != "" {
			w.Header().Set(key, v)
		}
	}
	if upstreamID := respHeaders.Get("x-request-id"); upstreamID != "" {
		slog.Debug("assistants upstream request id", "request_id", rc.RequestID, "upstream_request_id", upstreamID)
	}
	if rc.RequestID != "" {
		w.Header().Set("x-request-id", rc.RequestID)
	} else {
		w.Header().Del("x-request-id")
	}
}
