package server

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"math"
	"net/http"
	"regexp"
	"strings"
	"unicode/utf8"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// CreateResponse handles POST /v1/responses.
// Passes through to the OpenAI Responses API via the provider.
func (h *Handlers) CreateResponse(w http.ResponseWriter, r *http.Request) {
	rc := models.AcquireRequestContext()
	defer rc.Release()

	rc.RequestID = models.GetRequestID(r.Context())
	rc.TraceID = w.Header().Get("x-agentcc-trace-id")
	rc.EndpointType = "responses"
	rc.RequestHeaders = cloneRequestHeaders(r)
	body, err := io.ReadAll(io.LimitReader(r.Body, h.maxBodySize+1))
	if err != nil {
		models.WriteError(w, models.ErrBadRequest("read_error", "Failed to read request body"))
		return
	}
	if int64(len(body)) > h.maxBodySize {
		models.WriteError(w, &models.APIError{
			Status:  http.StatusRequestEntityTooLarge,
			Type:    models.ErrTypeInvalidRequest,
			Code:    "request_too_large",
			Message: fmt.Sprintf("Request body exceeds maximum size of %d bytes", h.maxBodySize),
		})
		return
	}

	// Minimal parse to extract model and stream flag.
	var req models.ResponsesRequest
	if err := json.Unmarshal(body, &req); err != nil {
		models.WriteError(w, models.ErrBadRequest("invalid_json", "Invalid JSON in request body: "+err.Error()))
		return
	}

	if req.Model == "" {
		models.WriteError(w, models.ErrBadRequest("missing_model", "model is required"))
		return
	}

	rc.Model = req.Model
	rc.IsStream = req.Stream
	rc.UserID = req.User
	rc.GuardrailRequest = responsesGuardrailRequest(&req)
	rc.SelectedGuardrailRequest = selectedResponsesGuardrailRequest(&req)
	if !completeResponsesInput(&req) {
		rc.GuardrailInputUnsupported = "Responses input contains content without a complete text projection"
	}

	// Extract client IP.
	rc.Metadata["client_ip"] = h.clientIP(r)

	// Pass Authorization header for auth plugin.
	setAuthMetadataFromRequest(rc, r)

	// Caller dimensions, from the x-agentcc-metadata header and the body's metadata field.
	applyCallerMetadata(rc, r, req.Metadata)
	applyCallerExtras(rc, req.Extra)

	// Resolve timeout.
	timeout := h.resolveTimeout(rc, r)
	ctx, cancel := context.WithTimeout(r.Context(), timeout)
	defer cancel()
	rc.Metadata["timeout_ms"] = fmt.Sprintf("%d", timeout.Milliseconds())

	// Peek key org_id before resolving org config (same as ChatCompletion).
	h.peekKeyOrgID(rc)

	// Resolve per-org config.
	orgID, orgCfg := h.resolveOrgConfig(rc)
	if orgID != "" {
		rc.Metadata["org_id"] = orgID
	}
	h.applyOrgRoutingOverrides(orgCfg, rc)
	h.applyOrgCacheOverrides(orgCfg, rc)
	h.applyOrgRateLimitOverrides(orgCfg, rc)
	h.applyOrgBudgetOverrides(orgCfg, rc)
	h.applyOrgCostTrackingOverrides(orgCfg, rc)
	h.applyOrgIPACLOverrides(orgCfg, rc)
	h.applyOrgAlertingOverrides(orgCfg, rc)
	h.applyOrgPrivacyOverrides(orgCfg, rc)
	h.applyOrgToolPolicyOverrides(orgCfg, rc)
	h.applyOrgAuditOverrides(orgCfg, rc)
	h.applyOrgModelDatabaseOverrides(orgCfg, rc)
	h.applyOrgModelMapOverrides(orgCfg, rc)

	// Resolve provider.
	var provider providers.Provider
	var orgModelResolved bool

	if orgID != "" {
		if orgProvider, providerID, upstreamModel, _ := h.orgProviderFor(orgID, orgCfg, req.Model); orgProvider != nil {
			provider = orgProvider
			rc.Provider = providerID
			rc.Metadata["org_provider_model_match"] = req.Model
			orgModelResolved = true
			if upstreamModel != req.Model {
				if body, err = rewriteRequestModel(body, upstreamModel); err != nil {
					models.WriteError(w, models.ErrBadRequest("invalid_json", "Invalid JSON in request body: "+err.Error()))
					return
				}
				rc.ResolvedModel = upstreamModel
			}
		}
	}

	if !orgModelResolved {
		var upstreamModel string
		provider, upstreamModel, err = h.resolveProvider(ctx, rc, req.Model)
		if err != nil {
			if orgCfg != nil && orgID != "" && h.orgProviderCache != nil {
				if orgP, providerID := h.resolveOrgProvider(orgID, orgCfg, req.Model); orgP != nil {
					provider = orgP
					rc.Provider = providerID
					rc.Metadata["org_provider"] = "true"
					err = nil
				}
			}
			if err != nil {
				models.WriteErrorFromError(w, err)
				return
			}
		} else if upstreamModel != req.Model {
			if body, err = rewriteRequestModel(body, upstreamModel); err != nil {
				models.WriteError(w, models.ErrBadRequest("invalid_json", "Invalid JSON in request body: "+err.Error()))
				return
			}
			rc.ResolvedModel = upstreamModel
		}
	}

	// Apply per-org provider override.
	if shouldApplyOrgProviderOverride(rc) {
		provider = h.applyOrgProviderOverride(orgID, orgCfg, rc.Provider, provider)
	}

	// Type-assert to ResponsesProvider.
	rp, ok := provider.(providers.ResponsesProvider)
	if !ok {
		models.WriteError(w, &models.APIError{
			Status:  http.StatusNotImplemented,
			Type:    models.ErrTypeServer,
			Code:    "not_supported",
			Message: fmt.Sprintf("Provider %q does not support the Responses API", rc.Provider),
		})
		return
	}

	// Refuse background:true upfront when the routed provider does not support
	// asynchronous background Responses execution (e.g., OpenRouter), rather
	// than silently executing synchronously and dropping the flag.
	if req.Background != nil && *req.Background && responsesBackgroundUnsupported(rc.Provider, provider) {
		models.WriteError(w, models.ErrBadRequest(
			"background_not_supported",
			fmt.Sprintf("Provider %q does not support background=true on /v1/responses", rc.Provider),
		))
		return
	}

	storeOrgID := extractOrgID(r, h)
	if storeOrgID == "" {
		storeOrgID = orgID
	}

	if req.Stream {
		h.handleResponseStream(ctx, w, rc, rp, body, storeOrgID)
	} else {
		h.handleResponseNonStream(ctx, w, rc, rp, body, storeOrgID)
	}
}

func responsesBackgroundUnsupported(providerID string, provider providers.Provider) bool {
	if strings.EqualFold(providerID, "openrouter") {
		return true
	}
	if hoster, ok := provider.(interface{ BaseURLHost() string }); ok {
		host := strings.ToLower(hoster.BaseURLHost())
		if host == "openrouter.ai" || strings.HasSuffix(host, ".openrouter.ai") {
			return true
		}
	}
	return false
}

func (h *Handlers) handleResponseNonStream(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, rp providers.ResponsesProvider, reqBody []byte, orgID string) {
	var reqFlags struct {
		Store      *bool `json:"store"`
		Background *bool `json:"background"`
	}
	if len(reqBody) > 0 {
		_ = json.Unmarshal(reqBody, &reqFlags)
	}
	// Wrap the provider call so it runs through the pipeline engine
	// (auth, rate limiting, budget, cost, logging, guardrails).
	var respBody []byte
	providerCall := func(callCtx context.Context, callRC *models.RequestContext) error {
		body, status, err := rp.CreateResponse(callCtx, reqBody)
		if err != nil {
			return responsesCallError(callCtx, status, err)
		}
		recordServedBy(callRC, rp)
		var result responsesPayload
		if err := json.Unmarshal(body, &result); err != nil {
			return models.UpstreamRejection(http.StatusOK)
		}
		if apiErr, _ := result.classifyFailure("", callRC); apiErr != nil {
			return apiErr
		}
		// Compatible providers may omit the object tag but still send an output array.
		if result.Object.value != "response" && (result.Object.seen || !bytes.HasPrefix(result.Output.value, []byte("["))) {
			return models.UpstreamRejection(http.StatusOK)
		}
		result.applyUsage(callRC)
		respBody = body
		callRC.GuardrailResponse = assistantText(responsesOutputText(body))
		setNativeOutputProjection(callRC, "responses", body)
		return nil
	}

	if err := h.processTextInspection(ctx, rc, "responses.create", providerCall); err != nil {
		models.WriteErrorFromError(w, err)
		return
	}

	// Short-circuit check (e.g., cache hit).
	if rc.Flags.ShortCircuited && rc.Response != nil {
		h.setAgentccHeaders(w, rc)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		json.NewEncoder(w).Encode(rc.Response)
		return
	}

	if respBody == nil {
		models.WriteError(w, models.ErrInternal("no response from provider"))
		return
	}

	// Guard against upstreams that silently ignore background=true and execute
	// synchronously by echoing background=false.
	if reqFlags.Background != nil && *reqFlags.Background {
		var bgCheck struct {
			Background *bool `json:"background"`
		}
		if err := json.Unmarshal(respBody, &bgCheck); err == nil && bgCheck.Background != nil && !*bgCheck.Background {
			models.WriteError(w, models.ErrBadRequest(
				"background_not_supported",
				fmt.Sprintf("Provider %q ignored background=true and returned a synchronous response", rc.Provider),
			))
			return
		}
	}

	// Store the response in the gateway's org-scoped store unless the caller
	// explicitly opted out with store=false. Do not let an upstream proxy's
	// echoed store=false (e.g. stateless OpenRouter) disable gateway storage.
	if h.responsesStore != nil {
		var parsed struct {
			ID string `json:"id"`
		}
		if err := json.Unmarshal(respBody, &parsed); err == nil && parsed.ID != "" {
			shouldStore := true
			if reqFlags.Store != nil {
				shouldStore = *reqFlags.Store
			}
			if shouldStore {
				if err := h.responsesStore.PutErr(parsed.ID, orgID, respBody); err != nil {
					slog.Warn("responses store put failed", "error", err)
				}
			}
		}
	}

	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	w.Write(respBody)
}

func (h *Handlers) handleResponseStream(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, rp providers.ResponsesProvider, reqBody []byte, orgID string) {
	// Run pre-plugins (auth, rate limit, budget, guardrails) via engine.Process.
	// The provider call starts the stream; post-plugins run after the stream ends.
	var stream io.ReadCloser
	providerCall := func(callCtx context.Context, callRC *models.RequestContext) error {
		s, status, err := rp.StreamResponse(callCtx, reqBody)
		if err != nil {
			return responsesCallError(callCtx, status, err)
		}
		if s == nil {
			return models.ErrInternal("no stream from provider")
		}
		recordServedBy(callRC, rp)
		stream = s
		callRC.IsStream = true
		return nil
	}

	if err := h.processTextInspection(ctx, rc, "responses.create", providerCall); err != nil {
		models.WriteErrorFromError(w, err)
		return
	}

	// Short-circuit check (e.g., cache hit).
	if rc.Flags.ShortCircuited && rc.Response != nil {
		h.setAgentccHeaders(w, rc)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		json.NewEncoder(w).Encode(rc.Response)
		return
	}

	if stream == nil {
		models.WriteError(w, models.ErrInternal("no stream from provider"))
		return
	}
	defer stream.Close()

	// Post-plugins (cost, logging, etc.) run when the stream ends. Without a
	// terminal event there is no usage: the output relayed is estimated, and a
	// stream that relayed none goes unpriced rather than priced at zero.
	var streamed streamedChars
	finalize := func(detach bool) {
		if rc.Response == nil {
			rc.Response = &models.ChatCompletionResponse{Model: rc.ResolvedModel}
		}
		if rc.Response.Usage == nil && streamed > 0 {
			rc.Response.Usage = estimatedStreamUsage(rc, responsesPromptTokens(reqBody), streamed)
		}
		pluginCtx := ctx
		if detach {
			pluginCtx = context.Background()
		}
		h.engine.RunPostPlugins(pluginCtx, rc)
	}

	events, apiErr := responsesStreamStart(ctx, stream, rc)
	if ctx.Err() == context.Canceled {
		finalize(true)
		return
	}
	if apiErr != nil {
		rc.AddError(apiErr)
		finalize(ctx.Err() != nil)
		models.WriteError(w, apiErr)
		return
	}

	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "no-cache")
	w.Header().Set("Connection", "keep-alive")
	w.WriteHeader(http.StatusOK)

	flusher, ok := w.(http.Flusher)
	if !ok {
		models.WriteError(w, models.ErrInternal("streaming not supported by server"))
		return
	}
	flusher.Flush()

	// fail ends a stream that stopped before its terminal event, telling the
	// client why unless the client is the one that left.
	fail := func(err error) {
		if apiErr := streamEndError(ctx, err); apiErr != nil {
			rc.AddError(apiErr)
			writeAndFlush(w, flusher, responsesStreamErrorEvent(apiErr))
		}
		finalize(ctx.Err() != nil)
	}

	// Relay the stream one event at a time, each as it arrived. The terminal
	// event carries the whole response, usage included, so it is held until
	// that usage is priced.
	for {
		ev, readErr := events.Next()
		if readErr != nil && readErr != io.EOF {
			// The event the error cut off is not forwarded: run into the error
			// event, it would hide that event from the client's parser.
			slog.Warn("error reading response stream",
				"request_id", rc.RequestID,
				"error", readErr,
			)
			fail(responsesCallError(ctx, http.StatusOK, readErr))
			return
		}
		namedFailure := responsesFailureType(ev.Name) || streamFailureName(ev.Name)
		data := ev.Data()
		// A completion event names the response it ends, so one without data
		// is not a control frame.
		bareCompletion := data == nil && (ev.Name == "response.completed" || ev.Name == "response.incomplete")
		if namedFailure || bareCompletion || (data != nil && !bytes.Equal(bytes.TrimSpace(data), []byte("[DONE]"))) {
			var payload *responsesPayload
			if err := json.Unmarshal(data, &payload); err != nil || payload == nil || !utf8.Valid(data) {
				if !namedFailure {
					if ctx.Err() != nil {
						fail(models.UpstreamRejection(http.StatusOK))
						return
					}
					// A frame that cannot be decoded ends the stream with one
					// mapped error, after the accounting the provider may still send.
					rejection := models.UpstreamRejection(http.StatusOK)
					rc.AddError(rejection)
					endRelay(ctx, w, flusher, rc, responsesFailureEvent(rejection, nil, nil), nil, func(detach bool) {
						readResponsesTerminalUsage(ctx, events, stream, rc)
						finalize(detach || ctx.Err() != nil)
					})
					return
				}
				// The event name is sufficient; discard any partially decoded fields.
				payload = &responsesPayload{}
			}
			if apiErr, failed := payload.classifyFailure(ev.Name, rc); apiErr != nil {
				rc.AddError(apiErr)
				ev = responsesFailureEvent(apiErr, payload.SequenceNumber, failed)
				if failed == nil {
					endRelay(ctx, w, flusher, rc, ev, nil, func(detach bool) {
						readResponsesTerminalUsage(ctx, events, stream, rc)
						finalize(detach || ctx.Err() != nil)
					})
				} else {
					endRelay(ctx, w, flusher, rc, ev, stream, finalize)
				}
				return
			}
			eventType := payload.eventType(ev.Name)
			if eventType == "" {
				fail(models.UpstreamRejection(http.StatusOK))
				return
			}
			terminal := eventType == "response.completed" || eventType == "response.incomplete"
			if mappedStreamError(eventType, data, streamResponsesEvent) != nil {
				// An error nested in the event's envelope, such as one on an output
				// item, ends the stream with the same single mapped error.
				rejection := models.UpstreamRejection(http.StatusOK)
				rc.AddError(rejection)
				failure := responsesFailureEvent(rejection, payload.SequenceNumber, nil)
				if terminal {
					rc.Response = &models.ChatCompletionResponse{Model: rc.ResolvedModel, Usage: payload.Response.value.failureUsage()}
					endRelay(ctx, w, flusher, rc, failure, stream, finalize)
				} else {
					endRelay(ctx, w, flusher, rc, failure, nil, func(detach bool) {
						readResponsesTerminalUsage(ctx, events, stream, rc)
						finalize(detach || ctx.Err() != nil)
					})
				}
				return
			}
			switch {
			case terminal:
				payload.Response.value.applyUsage(rc)
				endRelay(ctx, w, flusher, rc, ev, stream, finalize)
				return
			case strings.HasSuffix(eventType, ".delta"):
				streamed.addEvent(data)
			}
		}
		if len(ev.Raw) > 0 {
			if _, writeErr := w.Write(ev.Raw); writeErr != nil {
				slog.Warn("error writing response stream",
					"request_id", rc.RequestID,
					"error", writeErr,
				)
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

// After a generic error the provider can still report authoritative usage. Read
// from the same buffered, request-bound stream without relaying another event.
// A final payload returned together with a clean end of stream is read too;
// partial JSON and any other read failure end the search.
// The rest of the stream is then read to its end so the upstream connection
// can be reused.
func readResponsesTerminalUsage(ctx context.Context, events *streaming.EventReader, stream io.Reader, rc *models.RequestContext) {
	defer func() {
		if ctx.Err() == nil {
			drain(stream)
		}
	}()
	for ctx.Err() == nil {
		ev, err := events.Next()
		if err != nil && err != io.EOF {
			return
		}
		var p responsesPayload
		if data := ev.Data(); len(bytes.TrimSpace(data)) > 0 && json.Unmarshal(data, &p) == nil {
			switch p.eventType(ev.Name) {
			case "response.completed", "response.incomplete", "response.failed":
				result := &p.responsesResult
				if p.Response.populated() {
					result = &p.Response.value
				}
				if usage := result.failureUsage(); usage != nil {
					if rc.Response == nil {
						rc.Response = &models.ChatCompletionResponse{Model: rc.ResolvedModel}
					}
					rc.Response.Usage = usage
					return
				}
			}
		}
		if err != nil {
			return
		}
	}
}

const maxResponsesStartupBody = 1 << 20

// Look ahead only far enough to recognize a field, leaving it in the reader.
func responsesSSEField(r *bufio.Reader) (bool, error) {
	for i := 0; i <= len("event"); i++ {
		head, err := r.Peek(i + 1)
		if err != nil {
			return false, err
		}
		switch head[i] {
		case ':', '\r', '\n':
			switch string(head[:i]) {
			case "":
				return head[i] == ':', nil // SSE comment
			case "event", "data", "id", "retry":
				return true, nil
			}
			return false, nil
		}
	}
	return false, nil
}

func responsesStreamStart(ctx context.Context, stream io.Reader, rc *models.RequestContext) (*streaming.EventReader, *models.APIError) {
	probe := &io.LimitedReader{R: stream, N: maxResponsesStartupBody}
	r := bufio.NewReader(probe)
	first, _, err := r.ReadRune()
	if err != nil {
		return nil, responsesCallError(ctx, http.StatusOK, err)
	}
	if first != 0xFEFF {
		_ = r.UnreadRune()
	}

	// Replay ordinary blank lines and extension fields. If that prelude is
	// unusually large, omit it as a unit, never part of the first known field.
	var prefix bytes.Buffer
	var prefixBytes int
	leadingBlanks, lineStart, jsonSpace := true, true, true
	for {
		head, err := r.Peek(1)
		if err != nil {
			return nil, responsesCallError(ctx, http.StatusOK, err)
		}
		c := head[0]
		if jsonSpace && c == '{' {
			break
		}
		blank := c == '\r' || c == '\n'
		if lineStart && !blank && c != ' ' && c != '\t' {
			field, err := responsesSSEField(r)
			if err != nil {
				return nil, responsesCallError(ctx, http.StatusOK, err)
			}
			if field {
				probe.N = math.MaxInt64 // The event reader now bounds each frame.
				if prefixBytes > 0 && prefixBytes <= maxResponsesStartupBody {
					return streaming.NewEventReader(io.MultiReader(&prefix, r)), nil
				}
				return streaming.NewEventReader(r), nil
			}
		}

		buf, _ := r.Peek(r.Buffered())
		n := 1
		leadingBlanks = leadingBlanks && blank
		switch {
		case leadingBlanks:
			// Leading empty lines have a separate, event-sized budget. They do
			// not consume the lookahead needed to recognize the first field.
			n = len(buf) - len(bytes.TrimLeft(buf, "\r\n"))
			if prefixBytes+n >= streaming.MaxEventBytes {
				return nil, models.UpstreamRejection(http.StatusOK)
			}
			probe.N += int64(n)
		case !lineStart && !jsonSpace && !blank:
			n = len(buf)
			if i := bytes.IndexAny(buf, "\r\n"); i >= 0 {
				n = i
			}
		}
		lineStart = blank
		jsonSpace = jsonSpace && (blank || c == ' ' || c == '\t')
		prefixBytes += n
		if prefixBytes <= maxResponsesStartupBody {
			prefix.Write(buf[:n])
		}
		r.Discard(n)
	}

	remaining := maxResponsesStartupBody - prefixBytes
	if r.Buffered() > remaining {
		return nil, models.UpstreamRejection(http.StatusOK)
	}
	// Count buffered bytes toward the JSON body limit, plus one to detect excess.
	probe.N = int64(remaining + 1 - r.Buffered())
	body, err := io.ReadAll(r)
	if err != nil {
		return nil, responsesCallError(ctx, http.StatusOK, err)
	}
	var result responsesPayload
	if len(body) <= remaining && json.Unmarshal(body, &result) == nil {
		if apiErr, _ := result.classifyFailure("", rc); apiErr != nil {
			return nil, apiErr
		}
	}
	return nil, models.UpstreamRejection(http.StatusOK)
}

// Prefer the HTTP status when the provider rejected the request. For a call
// or body read that failed instead, report its class without transport text.
func responsesCallError(ctx context.Context, status int, err error) *models.APIError {
	if status != 0 && status != http.StatusOK {
		return models.UpstreamRejection(status)
	}
	var apiErr *models.APIError
	if common.TimedOut(ctx, err) || (errors.As(err, &apiErr) && apiErr.Status == http.StatusGatewayTimeout) {
		return models.ErrGatewayTimeout("responses request timed out")
	}
	if apiErr != nil && apiErr.Status == http.StatusInternalServerError {
		return models.ErrInternal("could not prepare responses request")
	}
	return models.UpstreamRejection(status)
}

// Classification fields must be unambiguous before relaying the original bytes.
// encoding/json invokes UnmarshalJSON for each matching key, including nulls.
// Keys inside output, metadata and other application data remain unrestricted.
type responsesField[T any] struct {
	seen  bool
	null  bool
	value T
}

func (f *responsesField[T]) UnmarshalJSON(data []byte) error {
	if f.seen {
		return errors.New("repeated Responses classification field")
	}
	f.seen = true
	f.null = bytes.Equal(bytes.TrimSpace(data), []byte("null"))
	return json.Unmarshal(data, &f.value)
}

// populated reports a field that carried a value: a JSON null is seen, so a
// repeat of it is still refused, but supplies nothing.
func (f *responsesField[T]) populated() bool {
	return f.seen && !f.null
}

type responsesFailureFields struct {
	Object  responsesField[string]           `json:"object"`
	Type    responsesField[string]           `json:"type"`
	Code    responsesField[json.RawMessage]  `json:"code"`
	Message responsesField[*json.RawMessage] `json:"message"`
	Status  responsesField[string]           `json:"status"`
	Error   responsesField[*json.RawMessage] `json:"error"`
}

type responsesPayload struct {
	responsesResult
	Output         responsesField[json.RawMessage] `json:"output"`
	Response       responsesField[responsesResult] `json:"response"`
	SequenceNumber *int64                          `json:"sequence_number"`
}

func (p *responsesPayload) eventType(name string) string {
	if name == "" || name == "message" {
		return p.Type.value
	}
	return name
}

func responsesFailureType(label string) bool {
	_, mapped := responsesErrorStatuses[label]
	return mapped || label == "response.failed" || label == "error" || strings.HasSuffix(label, "_error")
}

// classifyFailure selects the same diagnostic and usage for JSON and SSE.
// A failed response event also needs the selected response for its client frame.
func (p *responsesPayload) classifyFailure(eventName string, rc *models.RequestContext) (*models.APIError, *responsesResult) {
	result := &p.responsesResult
	var failed *responsesResult
	if eventName == "response.failed" || p.Type.value == "response.failed" {
		if p.Response.populated() {
			result = &p.Response.value
		}
		failed = result
		if !responsesFailureType(eventName) {
			eventName = "response.failed"
		}
	} else if p.Response.populated() && p.Response.value.diagnosticStatus("") != 0 {
		result = &p.Response.value
		failed = result
	}
	status := result.diagnosticStatus(eventName)
	if status == 0 && rc.IsStream && p.Message.value != nil && !p.Response.populated() {
		// A message without a response is not a completion, even under a terminal event name.
		switch p.Type.value {
		case "", "response.completed", "response.incomplete":
			status = http.StatusBadGateway
		}
	}
	if status == 0 {
		return nil, nil
	}
	rc.Response = &models.ChatCompletionResponse{Model: rc.ResolvedModel, Usage: result.failureUsage()}
	err := models.UpstreamRejection(status)
	err.UpstreamStatus = http.StatusOK
	return err, failed
}

// diagnosticStatus returns zero for ordinary data. A code and message alone
// identify a diagnostic, but only a known provider label identifies its class.
func (f responsesFailureFields) diagnosticStatus(eventName string) int {
	// A recognised failure event name is evidence, like a generic type, that a
	// numeric code is an error class.
	explicit := f.Object.value == "error" || f.Error.value != nil || f.Status.value == "failed" ||
		responsesFailureType(f.Type.value) || responsesFailureType(eventName)
	flat := f.Code.value != nil && f.Message.value != nil
	if !explicit && !flat && !responsesFailureType(eventName) {
		return 0
	}
	var detail struct {
		Type string          `json:"type"`
		Code json.RawMessage `json:"code"`
	}
	if f.Error.value != nil {
		_ = json.Unmarshal(*f.Error.value, &detail)
	}
	classes := []int{responsesErrorStatuses[eventName], responsesErrorStatuses[detail.Type], responsesErrorStatuses[f.Type.value]}
	for _, raw := range []json.RawMessage{detail.Code, f.Code.value} {
		var code string
		if json.Unmarshal(raw, &code) == nil {
			classes = append(classes, responsesErrorStatuses[code])
			continue
		}
		var status int
		if (explicit || !flat) && json.Unmarshal(raw, &status) == nil && status >= 400 && status <= 599 {
			classes = append(classes, status)
		}
	}
	var status int
	for _, class := range classes {
		if class != 0 {
			if status != 0 && class != status {
				return http.StatusBadGateway
			}
			status = class
		}
	}
	if status != 0 {
		return status
	}
	return http.StatusBadGateway
}

var responsesErrorStatuses = map[string]int{
	"invalid_request_error": http.StatusBadRequest,
	"authentication_error":  http.StatusUnauthorized,
	"permission_error":      http.StatusForbidden,
	"not_found_error":       http.StatusNotFound,
	"request_too_large":     http.StatusRequestEntityTooLarge,
	"rate_limit_error":      http.StatusTooManyRequests,
	"rate_limit_exceeded":   http.StatusTooManyRequests,
	"overloaded_error":      529,
}

type responsesResult struct {
	responsesFailureFields
	ID    string          `json:"id"`
	Model string          `json:"model"`
	Usage json.RawMessage `json:"usage"`
}

// applyUsage moves a Responses API response's model and usage onto
// rc, which is what the cost plugin prices from. The usage is read the way a
// chat response's is, so keys the gateway does not name (a vendor's own
// statement of the cost, such as Perplexity's usage.cost) reach the plugin
// in Usage.Extra on this route too, streamed or not. A response without
// usage leaves rc.Response without it, so the request goes unpriced rather
// than priced at zero.
func (parsed responsesResult) applyUsage(rc *models.RequestContext) {
	if parsed.Model != "" {
		rc.ResolvedModel = parsed.Model
	}
	rc.Response = &models.ChatCompletionResponse{Model: rc.ResolvedModel, Usage: parsed.usage()}
}

func (parsed responsesResult) usage() *models.Usage {
	raw := bytes.TrimSpace(parsed.Usage)
	if len(raw) == 0 || raw[0] != '{' {
		return nil
	}
	var usage models.Usage
	if err := json.Unmarshal(raw, &usage); err != nil {
		return nil
	}
	return &usage
}

// Only billing counters and recognized pricing inputs cross the failure boundary.
func (parsed responsesResult) failureUsage() *models.Usage {
	return cost.AccountingUsage(parsed.usage())
}

// responsesStreamErrorEvent is an error as a Responses stream event: the
// fields of OpenAI's error event, plus an error object. The object is what
// makes the OpenAI SDKs raise; without it they hand the event to code that
// may read only text deltas, and the failure goes unseen.
func responsesStreamErrorEvent(apiErr *models.APIError) []byte {
	return responsesFailureEvent(apiErr, nil, nil).Raw
}

var responsesCorrelationID = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$`)

// The client receives Responses token counters, not pricing inputs.
func (r responsesResult) failedResponse(detail models.ErrorDetail) map[string]any {
	response := map[string]any{"object": "response", "status": "failed", "error": detail}
	if responsesCorrelationID.MatchString(r.ID) && models.RedactForCaller(r.ID) == r.ID {
		response["id"] = r.ID
	}
	var usage *struct {
		InputTokens        *uint64 `json:"input_tokens,omitempty"`
		OutputTokens       *uint64 `json:"output_tokens,omitempty"`
		TotalTokens        *uint64 `json:"total_tokens,omitempty"`
		InputTokensDetails *struct {
			CachedTokens *uint64 `json:"cached_tokens,omitempty"`
		} `json:"input_tokens_details,omitempty"`
		OutputTokensDetails *struct {
			ReasoningTokens *uint64 `json:"reasoning_tokens,omitempty"`
		} `json:"output_tokens_details,omitempty"`
	}
	if json.Unmarshal(r.Usage, &usage) == nil && usage != nil {
		response["usage"] = usage
	}
	return response
}

func responsesFailureEvent(apiErr *models.APIError, sequence *int64, failed *responsesResult) streaming.Event {
	detail := models.ErrorDetail{
		Message: models.RedactForCaller(apiErr.Message),
		Type:    apiErr.Type,
		Param:   apiErr.Param,
		Code:    apiErr.Code,
	}
	name := "error"
	payload := map[string]any{}
	if sequence != nil && *sequence >= 0 {
		payload["sequence_number"] = *sequence
	}
	if failed != nil {
		name = "response.failed"
		payload["response"] = failed.failedResponse(detail)
	} else {
		payload["code"], payload["message"], payload["param"], payload["error"] = detail.Code, detail.Message, detail.Param, detail
	}
	payload["type"] = name
	data, _ := json.Marshal(payload)
	return streaming.Event{Name: name, Raw: fmt.Appendf(nil, "event: %s\ndata: %s\n\n", name, data)}
}

// GetResponse handles GET /v1/responses/{id}.
func (h *Handlers) GetResponse(w http.ResponseWriter, r *http.Request) {
	if h.responsesStore == nil {
		models.WriteError(w, &models.APIError{
			Status:  http.StatusNotImplemented,
			Type:    models.ErrTypeServer,
			Code:    "not_configured",
			Message: "Response storage is not configured",
		})
		return
	}

	responseID := r.URL.Query().Get("id")
	if responseID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_id", "response id is required"))
		return
	}

	// Extract org ID for scoping.
	orgID := extractOrgID(r, h)

	stored, err := h.responsesStore.GetErr(responseID, orgID)
	if err != nil {
		writeStoreUnavailable(w, "responses", err)
		return
	}
	if stored == nil {
		models.WriteError(w, models.ErrNotFound("response_not_found", "Response not found"))
		return
	}

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	w.Write(stored.Body)
}

// DeleteResponse handles DELETE /v1/responses/{id}.
func (h *Handlers) DeleteResponse(w http.ResponseWriter, r *http.Request) {
	if h.responsesStore == nil {
		models.WriteError(w, &models.APIError{
			Status:  http.StatusNotImplemented,
			Type:    models.ErrTypeServer,
			Code:    "not_configured",
			Message: "Response storage is not configured",
		})
		return
	}

	responseID := r.URL.Query().Get("id")
	if responseID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_id", "response id is required"))
		return
	}

	orgID := extractOrgID(r, h)

	deleted, err := h.responsesStore.DeleteErr(responseID, orgID)
	if err != nil {
		writeStoreUnavailable(w, "responses", err)
		return
	}
	if !deleted {
		models.WriteError(w, models.ErrNotFound("response_not_found", "Response not found"))
		return
	}

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(map[string]interface{}{
		"id":      responseID,
		"deleted": true,
	})
}

// extractOrgID binds storage ownership to the current credential, independently
// of provider routing. Internal keys can intentionally bypass org providers, but
// that must not turn a known storage owner into the store's empty-scope wildcard.
func extractOrgID(r *http.Request, h *Handlers) string {
	if orgID, _ := models.InspectionFromContext(r.Context()).Principal(); orgID != "" {
		return orgID
	}
	rc := models.AcquireRequestContext()
	defer rc.Release()
	setAuthMetadataFromRequest(rc, r)
	h.peekKeyOrgID(rc)
	return rc.Metadata[tenant.MetadataKeyOrgID]
}
