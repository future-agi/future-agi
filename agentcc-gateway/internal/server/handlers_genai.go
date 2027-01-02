package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/genaifmt"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	capbudget "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	geminiprov "github.com/futureagi/agentcc-gateway/internal/providers/gemini"
	"github.com/futureagi/agentcc-gateway/internal/requestview"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
	"github.com/futureagi/agentcc-gateway/internal/toolview"
	"github.com/futureagi/agentcc-gateway/internal/translation"
	geminitrans "github.com/futureagi/agentcc-gateway/internal/translation/gemini"
)

// GenAIHandler handles POST /v1beta/models/{model_action} and
// /v1beta/models/{provider}/{model_action...} — native Google GenAI API pass-through.
func (h *Handlers) GenAIHandler(w http.ResponseWriter, r *http.Request) {
	modelAction := r.URL.Query().Get("model_action")
	if modelAction == "" {
		genaifmt.WriteError(w, http.StatusBadRequest, "INVALID_ARGUMENT", "missing model and action in path")
		return
	}

	model, action, err := genaifmt.ExtractModelFromPath(modelAction)
	if err != nil {
		genaifmt.WriteError(w, http.StatusBadRequest, "INVALID_ARGUMENT", err.Error())
		return
	}

	rc := models.AcquireRequestContext()
	defer rc.Release()
	defer h.releaseAccountPoolReservation(rc)

	rc.RequestID = models.GetRequestID(r.Context())
	rc.TraceID = w.Header().Get("x-agentcc-trace-id")
	rc.Model = model
	// Retain provider-qualified routing identity, but send only the model name
	// upstream on the native Google API (e.g. vertex_ai/gemini-3.8-flash).
	providerParam := r.URL.Query().Get("provider")
	if providerParam != "" {
		rc.Model = providerParam + "/" + model
	}
	callerModel := rc.Model

	switch action {
	case "generateContent":
		rc.EndpointType = "genai_generate"
		rc.IsStream = false
	case "streamGenerateContent":
		rc.EndpointType = "genai_stream"
		rc.IsStream = true
	case "countTokens":
		rc.EndpointType = "genai_count_tokens"
		rc.IsStream = false
	case "embedContent":
		rc.EndpointType = "genai_embed"
		rc.IsStream = false
	}

	rc.Metadata["client_ip"] = middleware.ClientIP(r)

	// Extract auth from query param, header, or Authorization header.
	if key := r.URL.Query().Get("key"); key != "" {
		rc.Metadata["authorization"] = "Bearer " + key
		// Strip key from URL to avoid leaking in logs.
		q := r.URL.Query()
		q.Del("key")
		r.URL.RawQuery = q.Encode()
	} else if key := r.Header.Get("x-goog-api-key"); key != "" {
		rc.Metadata["authorization"] = "Bearer " + key
	} else if authHeader := r.Header.Get("Authorization"); authHeader != "" {
		rc.Metadata["authorization"] = authHeader
	}

	// The request's copy of its headers (what the request log and the trace
	// export read) is taken once the key is read, and without
	// x-goog-api-key: on this route that header is the gateway key, read
	// above like ?key=, so the copy never holds it.
	rc.RequestHeaders = cloneRequestHeaders(r)
	if apiErr := h.admitBundleNonChatEndpoint(r, rc, rc.EndpointType); apiErr != nil {
		genaifmt.WriteError(w, apiErr.Status, "PERMISSION_DENIED", apiErr.Message)
		return
	}
	rc.RequestHeaders.Del("x-goog-api-key")

	// Extract agentcc metadata.
	readMetadataHeader(rc, r)
	// X-Guardrail-Policy on every action: a check on the request reads each
	// (embedContent too, as /v1/embeddings).
	readGuardrailPolicyHeader(rc, r)
	applyCacheHeaders(rc, r)

	// Read request body.
	body, err := takeBody(r, h.maxBodySize)
	if err != nil {
		genaifmt.WriteAPIError(w, bodyReadRefusal(err, "read_error", "Failed to read request body"))
		return
	}
	if int64(len(body)) > h.maxBodySize {
		genaifmt.WriteError(w, http.StatusRequestEntityTooLarge, "INVALID_ARGUMENT",
			fmt.Sprintf("Request body exceeds maximum size of %d bytes", h.maxBodySize))
		return
	}

	// Refuse duplicate JSON keys, trailing data, or excessive nesting before
	// anything reads or forwards the GenAI request body.
	if err := genaifmt.CheckUniqueKeys(body); err != nil {
		genaifmt.WriteAPIError(w, genaiBodyRefusal(err))
		return
	}

	// Caller dimensions from the body's own non-spec fields. Read from the raw
	// bytes: the native pass-through below never unmarshals this body.
	applyCallerExtrasFromBody(rc, body, geminitrans.KnownRequestFields())

	// Resolve timeout and context.
	timeout := h.resolveTimeout(rc, r)
	ctx, cancel := withRequestTimeout(r.Context(), r, timeout, rc.IsStream)
	defer cancel()

	// Resolve org config.
	h.peekKeyOrgID(rc)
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

	if nativeGenerateEndpoint(rc.EndpointType) && rc.Routing.ComputerUse.Required {
		if refusal := h.bindNativeEntry(r, rc, orgCfg, models.NativeGenAI); refusal != nil {
			writeGenAIErrorFromError(w, refusal)
			return
		}
	}
	requestedModel := rc.Model
	if apiErr := h.enforceKeyModelACL(ctx, rc); apiErr != nil {
		writeGenAIErrorFromError(w, h.routeRefusal(ctx, rc, apiErr))
		return
	}
	if rc.Model != requestedModel {
		// An alias was resolved: the provider must get the model it names.
		model = providers.ResolveModelName(rc.Model)
	}
	if strings.Contains(providerParam, "/") {
		if keyGroups := splitCSV(rc.Metadata["key_access_groups"]); h.accessGroupChecker.IsEnabled() && len(keyGroups) > 0 {
			genaifmt.WriteAPIError(w, models.ErrForbidden(fmt.Sprintf(
				"Model %q is not available for this API key. %s",
				providers.ResolveModelName(rc.Model), h.accessGroupChecker.DescribeAllowed(keyGroups))))
			return
		}
	}
	// Attach a read-only GenAI view before provider resolution so account-pool quota
	// reservation can estimate prompt tokens and maxOutputTokens while rc.Request is nil.
	switch action {
	case "generateContent", "streamGenerateContent":
		rc.PassThrough = requestview.Gemini(body, model, action == "streamGenerateContent")
	case "countTokens":
		rc.PassThrough = requestview.GeminiCountTokens(body, model)
	case "embedContent":
		rc.PassThrough = requestview.GeminiEmbedContent(body, model)
	}
	provider, upstreamModel, err := h.resolveProviderWithOrgFallback(ctx, rc, orgID, orgCfg, rc.Model)
	if err != nil {
		writeGenAIErrorFromError(w, h.routeRefusal(ctx, rc, providerFailure(rc, err)))
		return
	}
	if !h.qualifiedModelNameAllowed(rc, orgCfg, callerModel) {
		keyGroups := splitCSV(rc.Metadata["key_access_groups"])
		genaifmt.WriteAPIError(w, models.ErrForbidden(fmt.Sprintf(
			"Model %q is not available for this API key. %s",
			providers.ResolveModelName(rc.Model), h.accessGroupChecker.DescribeAllowed(keyGroups))))
		return
	}
	if !strings.EqualFold(rc.Model, rc.Provider+"/"+upstreamModel) {
		if apiErr := h.routedModelACLFor(rc, upstreamModel); apiErr != nil {
			writeGenAIErrorFromError(w, h.routeRefusal(ctx, rc, apiErr))
			return
		}
	}
	if apiErr := h.keyProviderACL(rc); apiErr != nil {
		writeGenAIErrorFromError(w, h.routeRefusal(ctx, rc, apiErr))
		return
	}
	h.noteEndedModel(rc, orgCfg, rc.Provider, upstreamModel)
	if apiErr := h.orgPolicyRefusal(rc, orgCfg, rc.Provider, upstreamModel, provider); apiErr != nil {
		writeGenAIErrorFromError(w, h.routeRefusal(ctx, rc, apiErr))
		return
	}
	if refusal := h.callCapGate(ctx, r, rc, body, orgCfg); refusal != nil {
		if authErr := h.routeRefused(ctx, rc, refusal); authErr != nil {
			writeGenAIErrorFromError(w, authErr)
		} else {
			capGateWriteGenAI(w, refusal)
		}
		return
	}
	if host := rc.Metadata[metaOrgUpstreamModel]; host != "" {
		// The org's own provider took the request under the id it
		// registered, which the native API names as it is: the translated
		// path below sends upstreamModel, the form its adapter needs.
		model = host
	} else if upstreamModel != rc.Model {
		model = providers.ResolveModelName(upstreamModel)
	}

	// Collect Google-specific headers to forward (only used on native path),
	// other than a credential: the provider sends its own key (the
	// organization's, or the gateway's), and on this route the client's
	// x-goog-api-key is its gateway key, which the provider would otherwise
	// send to Google in place of the provider's.
	googleHeaders := genaifmt.ForwardedHeaders(r.Header)

	// embedContent and countTokens are native-only (no canonical equivalent).
	// Route them to the native provider, or 501 if not available.
	if action == "embedContent" || action == "countTokens" {
		gp, ok := genAINative(provider, model)
		if !ok {
			if action == "embedContent" {
				genaifmt.WriteError(w, http.StatusNotFound, "NOT_FOUND",
					fmt.Sprintf("Provider %q does not support native GenAI embedContent. "+
						"Re-register with api_format=\"google\".", rc.Provider))
			} else {
				// countTokens — 501 for non-native backends per spec.
				h.setAgentccErrorHeaders(w, rc)
				genaifmt.WriteError(w, http.StatusNotImplemented, "UNIMPLEMENTED",
					fmt.Sprintf("countTokens is not supported for provider %q (api_format is not google). "+
						"Token counts are in the usageMetadata block of generateContent responses.", rc.Provider))
			}
			return
		}
		// countTokens sends the provider the whole prompt, so the checks on
		// the request read it (rc.PassThrough, as on generateContent), and
		// the provider gets it with any rewrite of theirs.
		passThrough := requestview.GeminiCountTokens(body, model)
		call := func(ctx context.Context) ([]byte, int, http.Header, error) {
			resp, code, hdrs, err := gp.GenAICountTokens(ctx, model, passThrough.Body(), googleHeaders)
			if err == nil {
				recordServedBy(rc, gp)
			}
			return resp, code, hdrs, err
		}
		if action == "countTokens" {
			rc.PassThrough = passThrough
		}
		if action == "embedContent" {
			// The checks on the request read the text embedded (its parts and
			// its title), and the provider gets it with any rewrite of theirs.
			embed := requestview.GeminiEmbedContent(body, model)
			rc.PassThrough = embed
			call = func(ctx context.Context) ([]byte, int, http.Header, error) {
				resp, code, hdrs, err := gp.EmbedContent(ctx, model, embed.Body(), googleHeaders)
				if err == nil {
					recordServedBy(rc, gp)
				}
				return resp, code, hdrs, err
			}
		}
		h.handleGenAINativeOnlyWithOwnership(ctx, w, rc, h.isOrgOwnedProvider(rc, rc.Provider, gp), call)
		return
	}

	// Fast path: provider natively speaks GenAI. rc.Request stays nil, as on
	// the Anthropic pass-through (see AnthropicMessages); the guardrail
	// checks on the request read the body the provider gets, in the chat
	// shape, from rc.PassThrough, and a check's rewrite of it (a
	// remediation) is written into the body sent.
	if gp, ok := genAINative(provider, model); ok {
		grReq, grErr := geminitrans.NativeInspectionRequest(body)
		if grErr != nil {
			msg := grErr.Error()
			if strings.Contains(msg, "must be a schema object") || strings.Contains(msg, "parameters for") || strings.Contains(msg, "both ") || strings.Contains(msg, "duplicate") {
				// Refuse ambiguous protobuf/JSON duplicate fields and invalid tool parameter schemas.
				genaifmt.WriteError(w, http.StatusBadRequest, "INVALID_ARGUMENT", "Cannot inspect GenAI request")
				return
			}
		}
		passThrough := toolview.Gemini(body, model, action == "streamGenerateContent")
		rc.PassThrough = passThrough
		if grErr == nil && grReq != nil {
			grReq.Model = model // Google's body has none: it stands in the address
			rc.SetSelectedGuardrailRequest(grReq)
		}
		if grErr != nil || !completeNativeInput("google", body) {
			rc.GuardrailInputUnsupported = "GenAI input contains content without a complete text projection"
		}
		if !rc.Routing.ComputerUse.Required {
			if refusal := h.bindNativeEntry(r, rc, orgCfg, models.NativeGenAI); refusal != nil {
				writeGenAIErrorFromError(w, refusal)
				return
			}
		}
		if refusal := h.attachNativeEntry(ctx, rc, orgCfg, passThrough, provider, googleHeaders, model); refusal != nil {
			writeGenAIErrorFromError(w, refusal)
			return
		}
		switch action {
		case "generateContent":
			h.handleGenAINonStream(ctx, w, rc, gp, model, passThrough, googleHeaders)
		case "streamGenerateContent":
			ctx = h.withExplicitStreamModelTimeoutFor(ctx, rc, orgCfg, rc.Model, model)
			h.handleGenAIStream(ctx, w, rc, gp, model, passThrough, googleHeaders)
		}
		return
	}

	if rc.Routing.ComputerUse.Required {
		writeGenAIErrorFromError(w, computerUseUnavailable())
		return
	}
	// Translation path: provider speaks OpenAI-canonical internally.
	rc.PassThrough = nil
	translator, ok := translation.InboundFor("google")
	if !ok {
		genaifmt.WriteError(w, http.StatusInternalServerError, "INTERNAL", "google translator not registered")
		return
	}

	canonicalReq, drops, err := translator.RequestToCanonical(body)
	if err != nil {
		status, errBody, ct := translator.ErrorFromCanonical(&models.APIError{
			Status:  http.StatusBadRequest,
			Type:    models.ErrTypeInvalidRequest,
			Message: err.Error(),
		})
		w.Header().Set("Content-Type", ct)
		w.WriteHeader(status)
		w.Write(errBody)
		return
	}
	rc.TranslationDrops = drops
	if len(drops) > 0 {
		joined := strings.Join(drops, ",")
		rc.Metadata["translation_drops"] = joined
		w.Header().Set("x-agentcc-translation-drops", joined)
	}
	canonicalReq.Model = upstreamModel
	canonicalReq.Stream = action == "streamGenerateContent"
	canonicalReq.TranslatedFrom = "google"
	h.tellsFirstForm(ctx, rc)
	h.noteOnlyProvider(ctx, rc, orgCfg, upstreamModel)

	switch action {
	case "generateContent":
		h.handleGenAINonStreamViaCanonical(ctx, w, rc, provider, translator, canonicalReq)
	case "streamGenerateContent":
		ctx = h.withExplicitStreamModelTimeoutFor(ctx, rc, orgCfg, rc.Model, upstreamModel)
		h.handleGenAIStreamViaCanonical(ctx, w, rc, provider, translator, canonicalReq)
	}
}

// ─── Native pass-through helpers ─────────────────────────────────────────────

// genAINative is provider as one that answers model in Google's own GenAI form,
// or false. A Vertex AI provider also serves models that do not speak it
// (Claude, Mistral, the open models): a request for one of them is translated.
func genAINative(provider providers.Provider, model string) (providers.GenAINativeProvider, bool) {
	if p, ok := provider.(interface{ ServesNativeGenAI(model string) bool }); ok && !p.ServesNativeGenAI(model) {
		return nil, false
	}
	gp, ok := provider.(providers.GenAINativeProvider)
	return gp, ok
}

func (h *Handlers) handleGenAINonStream(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, gp providers.GenAINativeProvider, model string, req models.NativeBody, headers map[string]string) {
	prepareTextInspection(ctx, rc, "genai.generate_content")
	var respBody []byte
	var statusCode int
	var respHeaders http.Header

	err := h.engine.Process(ctx, rc, func(ctx context.Context, rc *models.RequestContext) error {
		var callErr error
		// The body after the checks on the request, with any rewrite of
		// theirs.
		callCtx, body, attempt, refusal := h.beforeNativeDispatch(ctx, rc, req, gp, headers, model)
		if refusal != nil {
			return refusal
		}
		defer h.endNativeAttempt(attempt, capbudget.NativeAborted)
		hold, rlErr := h.admitProviderRateLimit(callCtx, rc, rc.Provider, h.isOrgOwnedProvider(rc, rc.Provider, gp))
		if rlErr != nil {
			h.recordProviderRateLimitRejection(rc, rlErr)
			return rlErr
		}
		respBody, statusCode, respHeaders, callErr = gp.GenerateContent(models.WithRemovedErrorSecretsSink(callCtx, rc), model, body, headers)
		if callErr != nil {
			hold.Rollback()
			return callErr
		}
		if statusCode >= 400 {
			hold.Rollback()
		} else {
			hold.Attach(rc)
		}
		recordServedBy(rc, gp)
		if statusCode < 400 {
			answerInTurn(ctx, respBody, func() {
				applyGenAIUsage(rc, respBody)
				rc.GuardrailResponse = assistantText(genaiResponseText(respBody))
				setNativeOutputProjection(rc, "google", respBody)
			})
			// An output check reads the answer the client gets, every
			// candidate of it, not only its usage.
			if rc.Flags.AnswerReaders != 0 {
				var answer *models.ChatCompletionResponse
				var err error
				answerInTurn(ctx, respBody, func() { answer, err = geminiprov.AnswerFromNative(respBody) })
				if err == nil {
					giveChecksTheAnswer(ctx, rc, answer)
				} else {
					markAnswerUnreadable(rc)
				}
			} else {
				inspectOutput(ctx, rc)
			}
		}
		if refusal := validateNativeResponse(ctx, req, rc.Routing.ComputerUse, respBody); refusal != nil {
			return refusal
		}
		if refusal := h.endNativeAttempt(attempt, capbudget.NativeCompleted); refusal != nil {
			return refusal
		}
		return nil
	})
	h.afterNativeBilling(context.WithoutCancel(ctx), rc)
	// An output check that withheld the answer is refused like a pre-stage
	// block, and respBody is never served.
	if err = pipelineErr(rc, err); err != nil {
		h.recordAccountPoolOutcome(ctx, rc, err)
		// An error quoting a credential goes out with the fixed message (see
		// withheldProviderError), named for its provider as any other.
		writeGenAIErrorFromError(w, providerFailure(rc, withheldProviderError(rc, 0, err)))
		return
	}

	if failure := withheldNativeFailure(rc, statusCode, respBody, respHeaders); failure != nil {
		h.recordAccountPoolOutcome(ctx, rc, failure)
		waitForAccount(rc, failure)
		h.setAgentccErrorHeaders(w, rc)
		writeGenAIErrorFromError(w, failure)
		return
	}
	h.recordAccountPoolStatusOutcome(ctx, rc, statusCode, nil)

	// A plugin answered instead of the provider — a cache hit.
	if respBody == nil {
		h.writeGenAIShortCircuit(w, rc)
		return
	}

	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	answerInTurn(ctx, respBody, func() {
		if genaiCarriesError(bytes.TrimSpace(respBody)) {
			respBody = streaming.RedactErrorEventWithSecrets(streaming.Event{Raw: respBody}, rc.ProviderSecrets()...).Raw
		}
	})
	sendAnswer(ctx, w, respBody)
}

func (h *Handlers) handleGenAIStream(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, gp providers.GenAINativeProvider, model string, req models.NativeBody, headers map[string]string) {
	var nativeAttempt capbudget.NativeAttempt
	nativeReason := capbudget.NativeAborted
	postComplete := false
	defer func() {
		h.endNativeAttempt(nativeAttempt, capbudget.NativeAborted)
		if !postComplete {
			h.engine.RunPostPlugins(context.WithoutCancel(ctx), rc)
		}
		h.afterNativeBilling(context.WithoutCancel(ctx), rc)
	}()
	var stream io.ReadCloser
	var statusCode int
	// streamCallCtx is the context the upstream call runs on: a deadline
	// that ends it cuts the stream (streamCutError).
	streamCallCtx := ctx
	// The request's time to first token: from the upstream call to the first
	// event of model output the relay reads.
	ttft := newFirstTokenWatch(rc, genaiFirstToken)

	// Post-plugins wait for the closing chunk, where the counts arrive.
	prepareTextInspection(ctx, rc, "genai.generate_content")
	err := h.engine.Process(ctx, rc, func(ctx context.Context, rc *models.RequestContext) error {
		var callErr error
		// The body after the checks on the request, with any rewrite of
		// theirs.
		gate, refusal := prepareNativeStream(ctx, req, rc.Routing.ComputerUse)
		if refusal != nil {
			return refusal
		}
		callCtx, body, attempt, refusal := h.beforeNativeDispatch(ctx, rc, req, gp, headers, model)
		if refusal != nil {
			return refusal
		}
		hold, rlErr := h.admitProviderRateLimit(callCtx, rc, rc.Provider, h.isOrgOwnedProvider(rc, rc.Provider, gp))
		if rlErr != nil {
			h.endNativeAttempt(attempt, capbudget.NativeAborted)
			h.recordProviderRateLimitRejection(rc, rlErr)
			return rlErr
		}
		streamCallCtx = callCtx
		nativeAttempt = attempt
		opened := false
		defer func() {
			if !opened {
				hold.Rollback()
				h.endNativeAttempt(attempt, capbudget.NativeAborted)
			}
		}()
		ttft.begin()
		stream, statusCode, callErr = gp.StreamGenerateContent(callCtx, model, body, headers)
		if callErr != nil {
			if stream != nil {
				stream.Close()
			}
			return callErr
		}
		hold.Attach(rc)
		recordServedBy(rc, gp)
		stream = gate.wrap(callCtx, stream)
		opened = true
		return nil
	})
	// A cache hit an output check withheld is refused like a pre-stage block.
	if err = pipelineErr(rc, err); err != nil {
		postComplete = true
		h.recordAccountPoolOutcome(ctx, rc, err)
		// An error quoting a credential goes out with the fixed message (see
		// withheldProviderError), named for its provider as any other.
		writeGenAIErrorFromError(w, nativeStreamProviderFailure(rc, withheldProviderError(rc, 0, err)))
		return
	}

	if rc.Flags.ShortCircuited {
		postComplete = true
	}
	if rc.Flags.ShortCircuited && rc.Response != nil {
		h.writeGenAIShortCircuit(w, rc)
		return
	}
	if stream == nil {
		writeGenAIErrorFromError(w, models.ErrInternal("no stream from provider"))
		return
	}
	closeStream := closeNativeStreamOnce(stream)
	defer closeStream()

	var usage genaifmt.StreamUsageScanner
	var output genaiOutput
	// The text the stream sends, for an output check that reads the answer.
	answer := newSSEAnswer(rc.Flags.AnswerReaders != 0, newGenAIEvents)
	// A stream that a blocking check on the answer reads is held until the
	// checks have passed the whole answer (heldStream).
	var held *heldStream
	if holdsTheStream(rc) {
		held = newHeldStream(rc, w, &h.held)
		answer.holdAll(rc, &h.held)
	}
	var flushes *streaming.Flusher // the client's, once the stream has started
	finalize := func(detach bool) {
		flushes.End()
		closeStream()
		applyGenAIStreamUsageWithEstimate(rc, &usage, output.answer+output.thoughts)
		checks := checksContext(ctx, held, detach)
		answer.giveTo(checks, rc)
		held.beforeChecks(rc, answer.complete())
		h.endNativeAttempt(nativeAttempt, nativeReason)
		postComplete = true
		h.engine.RunPostPlugins(checks, rc)
		h.afterNativeBilling(context.WithoutCancel(ctx), rc)
		var outcomeErr error
		if len(rc.Errors) > 0 {
			outcomeErr = rc.Errors[len(rc.Errors)-1]
		}
		h.recordAccountPoolOutcome(ctx, rc, outcomeErr)
	}

	// If upstream answered with a status of 300 or above, an error status or a
	// redirect the provider did not follow, read the body and answer it as the
	// provider's failure with that status (nativeStreamOpenFailure); no stream
	// is started. Still finalised: the non-streaming path records a 4xx through
	// Process, and a streamed one that skipped it would be missing from the log
	// and the trace.
	if statusCode >= http.StatusMultipleChoices {
		errBody, truncated := readBoundedErrorBody(stream, 1024*1024)
		if truncated {
			logUpstreamErrorWithheld(rc, statusCode)
			errBody = withheldErrorBody
		}
		failure := nativeStreamOpenFailure(rc, statusCode, errBody)
		if failure != nil {
			rc.AddError(failure)
		}
		h.setAgentccErrorHeaders(w, rc)
		writeGenAIErrorFromError(w, failure)
		finalize(false)
		return
	}

	if held != nil {
		w = held
	}
	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "no-cache")
	w.Header().Set("Connection", "keep-alive")
	w.WriteHeader(http.StatusOK)

	flusher, ok := w.(http.Flusher)
	if !ok {
		slog.Warn("streaming not supported", "request_id", rc.RequestID)
		// Stream is open, so the request still has to be accounted for.
		finalize(true)
		return
	}
	flushes = streaming.NewFlusher(flusher, inLine(streamCallCtx, rc, held))
	flusher = flushes
	flusher.Flush()

	// With metadata asked for, the latest chunk is held back to carry it
	// (genaiLastEventHolder); without it nothing is held.
	var holder *genaiLastEventHolder
	if wantsStreamMetadata(rc) {
		holder = &genaiLastEventHolder{}
	}
	// fail ends a stream that stopped before its upstream finished it, with
	// the error chunk the Google GenAI SDK raises on, and records the error
	// so the request is logged as the failure it was. Nothing is reported to
	// a client that left.
	fail := func(err error) {
		markClientCancelled(ctx, rc)
		apiErr := genaiStreamEndError(ctx, streamCallCtx, rc, err)
		if apiErr != nil {
			rc.AddError(apiErr)
		}
		finalize(ctx.Err() != nil)
		endFailedGenAIStream(w, flusher, held, rc, holder, rc.RedactAPIErrorForCaller(apiErr))
	}

	// Relay the stream one event at a time, each as it arrived, so a failure
	// is reported after a whole event rather than inside one. Each event is
	// bounded (streaming.MaxEventBytes), and the upstream is read to its end,
	// so its connection is reused.
	// The request's own provider credentials, removed exactly from every
	// upstream error text the relay passes on.
	providerSecrets := rc.ProviderSecrets()
	events := streaming.NewEventReader(flushes.Before(stream))
	// The error chunk the upstream sent in its stream, relayed as it came.
	var sentErr *models.APIError
	var sawTerminal bool
	for {
		ev, readErr := events.Next()
		if !keepsAlive(ev) {
			models.StreamStarted(ctx)
		}
		// The usage is counted before any read error: tokens a cut-off event
		// reported were still spent, and the request is priced for them.
		var stated genaifmt.StatedOutput
		if refusedEvent(readErr) {
			usage.Skip(ev.Raw)
		} else {
			stated = usage.Write(ev.Raw)
		}
		output.counted(stated)
		if readErr != nil && readErr != io.EOF {
			// The event the error cut off is not forwarded: run into the error
			// chunk, it would hide that chunk from the client's parser.
			// The operator log records the read error the way every request
			// error is recorded, with its credentials removed. The chunk the
			// client gets names the kind of failure only: a read error's own
			// text names the connection's addresses.
			relayErr := relayStreamReadError(readErr, "genai stream")
			slog.Warn("error reading genai stream", "request_id", rc.RequestID, "error", rc.LoggedError(operatorReadError(readErr)))
			nativeReason = capbudget.NativeProviderDisconnected
			fail(relayErr)
			return
		}
		if len(ev.Raw) > 0 {
			upstreamErr := genaiUpstreamStreamError(ev.Raw, providerSecrets...)
			if upstreamErr != nil {
				sawTerminal = true
				ev = streaming.RedactErrorEventWithSecrets(ev, providerSecrets...)
			} else {
				if genaiTerminalEvent(ev.Data()) {
					sawTerminal = true
				}
				// Error text in a shape the check above does not know, and
				// bytes that are not SSE framing, are relayed as sent too,
				// their credentials removed; the model's chunks are not.
				ev = redactGenAIRelayedEvent(ev, providerSecrets...)
			}
			answer.read(ev)
			ttft.Write(ev.Raw)
			if upstreamErr == nil && !stated.All {
				answerChars, thoughtChars := genaiEventOutputChars(ev.Data())
				output.answer += answerChars
				if !stated.Thoughts {
					output.thoughts += thoughtChars
				}
			}
			var out []byte
			if upstreamErr != nil {
				// The upstream's error chunk goes out as it was sent, its
				// credentials removed, after what the holder holds back.
				rc.AddError(upstreamErr)
				held.failedWith(ev.Raw)
				sentErr = upstreamErr
				out = append(holder.flush(nil), ev.Raw...)
			} else {
				out = holder.push(ev)
			}
			if len(out) > 0 {
				if _, writeErr := w.Write(out); writeErr != nil {
					slog.Warn("error writing genai stream", "request_id", rc.RequestID, "error", writeErr)
					markShutdownCut(ctx, rc, sawTerminal)
					// Client gone, tokens still spent — detach from its context.
					finalize(true)
					return
				}
				flushes.Sent(len(out))
			}
		}
		if readErr == io.EOF {
			if !sawTerminal {
				nativeReason = capbudget.NativeProviderDisconnected
				fail(incompleteStreamError())
				return
			}
			nativeReason = capbudget.NativeCompleted
			finalize(false)
			endGenAIStream(w, flusher, held, rc, holder, sentErr)
			return
		}
		if ctx.Err() != nil {
			fail(ctx.Err())
			return
		}
	}
}

// applyGenAIUsage lifts usageMetadata onto rc. rc.Response is populated because
// that is what the cost plugin prices from; it carries usage only.
func applyGenAIUsage(rc *models.RequestContext, respBody []byte) {
	metered := genaifmt.ExtractUsageEvidence(respBody)
	promptTokens, completionTokens := 0, 0
	if metered != nil {
		promptTokens, completionTokens = metered.PromptTokens, metered.CompletionTokens
	}
	if model := genaifmt.ExtractModelVersion(respBody); model != "" {
		rc.ResolvedModel = model
	}
	if promptTokens > 0 {
		rc.Metadata["input_tokens"] = strconv.Itoa(promptTokens)
	}
	if completionTokens > 0 {
		rc.Metadata["output_tokens"] = strconv.Itoa(completionTokens)
	}
	// Grounding is metered (and marks eval_export forbidden, Gemini API
	// terms) even when the body reports no tokens.
	grounding := geminiprov.GroundingUsage(respBody)
	if metered == nil && grounding == nil {
		return
	}
	if metered == nil {
		metered = &models.Usage{}
	}
	setUsageResponse(rc, metered)
	rc.Response.Usage.ServerToolUse = grounding
}

// refusedEvent reports that err ends a stream because its event is too large to decode.
func refusedEvent(err error) bool {
	return errors.Is(err, answer.ErrTooManyEntries) || errors.Is(err, streaming.ErrEventTooLarge)
}

// genaiOutput is how many characters of output a GenAI stream relayed since it last
// stated a count of them. They are estimated.
type genaiOutput struct{ answer, thoughts int }

// counted leaves out what the stream has now stated a count of.
func (o *genaiOutput) counted(stated genaifmt.StatedOutput) {
	if stated.All {
		o.answer = 0
	}
	if stated.Thoughts {
		o.thoughts = 0
	}
}

// genaiEventOutputChars counts output characters carried by a single GenAI SSE
// data payload, so that output without a count can still be priced with the
// same visible-text estimator as chat.
func genaiEventOutputChars(data []byte) (answer, thoughts int) {
	if !bytes.Contains(data, []byte(`"text"`)) && !bytes.Contains(data, []byte(`"functionCall"`)) {
		return 0, 0 // a picture
	}
	var ev struct {
		Candidates []struct {
			Content struct {
				Parts []struct {
					Text         string          `json:"text"`
					Thought      bool            `json:"thought"`
					FunctionCall json.RawMessage `json:"functionCall"`
				} `json:"parts"`
			} `json:"content"`
		} `json:"candidates"`
	}
	if json.Unmarshal(data, &ev) != nil {
		return 0, 0
	}
	for _, c := range ev.Candidates {
		for _, p := range c.Content.Parts {
			answer += len(p.FunctionCall)
			if p.Thought {
				thoughts += len(p.Text)
			} else {
				answer += len(p.Text)
			}
		}
	}
	return answer, thoughts
}

// applyGenAIStreamUsage moves collected counts onto rc. Left nil when the
// stream reported none, so the cost plugin skips rather than bills zero.
func applyGenAIStreamUsage(rc *models.RequestContext, usage *genaifmt.StreamUsageScanner) {
	applyGenAIStreamUsageWithEstimate(rc, usage, 0)
}

// applyGenAIStreamUsageWithEstimate moves collected counts onto rc. The outputChars
// characters that the stream relayed after its last output count are estimated as in chat
// and added, and so is an input that it did not state.
func applyGenAIStreamUsageWithEstimate(rc *models.RequestContext, usage *genaifmt.StreamUsageScanner, outputChars int) {
	if model := usage.Model(); model != "" {
		rc.ResolvedModel = model
	}
	metered := usage.UsageEvidence()
	if outputChars > 0 {
		metered = billing.AddLaterOutput(metered, outputChars)
		if rc.Request != nil && !metered.HasPromptTokens() {
			metered = billing.CompleteUsage(metered, billing.EstimateUsage(rc.SentRequest(), 0))
		}
		rc.Metadata["usage_estimated"] = "true"
	}
	if metered == nil {
		return
	}
	promptTokens, completionTokens := metered.PromptTokens, metered.CompletionTokens
	if promptTokens > 0 {
		rc.Metadata["input_tokens"] = strconv.Itoa(promptTokens)
	}
	if completionTokens > 0 {
		rc.Metadata["output_tokens"] = strconv.Itoa(completionTokens)
	}
	setUsageResponse(rc, metered)
}

// writeGenAIShortCircuit renders a plugin-produced response in GenAI format.
func (h *Handlers) writeGenAIShortCircuit(w http.ResponseWriter, rc *models.RequestContext) {
	if isConditionalCacheHit(rc) {
		h.writeConditionalCacheHit(w, rc)
		return
	}
	translator, ok := translation.InboundFor("google")
	if !ok || rc.Response == nil {
		h.setAgentccErrorHeaders(w, rc)
		genaifmt.WriteError(w, http.StatusInternalServerError, "INTERNAL",
			"request was answered internally but the response could not be formatted")
		return
	}
	rc.Response.JoinAnswerParts() // a cached one can be a chat client's
	out, err := translator.ResponseFromCanonical(withOpenCut(rc, rc.Response))
	if err != nil {
		h.setAgentccErrorHeaders(w, rc)
		genaifmt.WriteError(w, http.StatusInternalServerError, "INTERNAL",
			"failed to format response: "+err.Error())
		return
	}
	h.setAgentccHeaders(w, rc)
	if rc.IsStream {
		w.Header().Set("Content-Type", "text/event-stream")
		w.Header().Set("Cache-Control", "no-cache")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("data: "))
		_, _ = w.Write(out)
		_, _ = w.Write([]byte("\n\n"))
		if flusher, ok := w.(http.Flusher); ok {
			flusher.Flush()
		}
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	w.Write(out)
}

// handleGenAINativeOnly serves countTokens and embedContent. They have no
// canonical form, but still go through the pipeline: without it the key is
// never authenticated, and the call is neither rate-limited nor logged. An
// error status gets the provider's failure for it (withheldNativeFailure),
// with the fixed message in place of an error body that quotes a credential;
// so does any other status outside 2xx whose body quotes one.
func (h *Handlers) handleGenAINativeOnly(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, call func(context.Context) ([]byte, int, http.Header, error)) {
	h.handleGenAINativeOnlyWithOwnership(ctx, w, rc, h.isOrgOwnedProvider(rc, rc.Provider, nil), call)
}

func (h *Handlers) handleGenAINativeOnlyWithOwnership(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, orgOwned bool, call func(context.Context) ([]byte, int, http.Header, error)) {
	op := "genai.embed_content"
	reason := "embeddings return numeric vectors, not text output"
	if rc.EndpointType == "genai_count_tokens" {
		op = "genai.count_tokens"
		reason = "token counting returns counts, not text output"
	}
	prepareInputOnlyInspection(ctx, rc, op, reason)
	var respBody []byte
	var statusCode int
	var respHeaders http.Header
	if err := h.engine.Process(ctx, rc, func(ctx context.Context, rc *models.RequestContext) error {
		hold, rlErr := h.admitProviderRateLimit(ctx, rc, rc.Provider, orgOwned)
		if rlErr != nil {
			h.recordProviderRateLimitRejection(rc, rlErr)
			return rlErr
		}
		var callErr error
		respBody, statusCode, respHeaders, callErr = call(models.WithRemovedErrorSecretsSink(ctx, rc))
		if callErr != nil {
			hold.Rollback()
			return callErr
		}
		if statusCode >= 400 {
			hold.Rollback()
		} else {
			hold.Attach(rc)
		}
		// The answer is passed through as the provider sent it: the log
		// records the status written below and, for countTokens, the
		// count (rc has no answer).
		models.RecordPassedThroughAnswer(rc, nativeOnlyStatus(statusCode), respBody,
			rc.EndpointType == "genai_count_tokens")
		return nil
	}); err != nil {
		h.recordAccountPoolOutcome(ctx, rc, err)
		// An error quoting a credential goes out with the fixed message (see
		// withheldProviderError), named for its provider as any other.
		writeGenAIErrorFromError(w, providerFailure(rc, withheldProviderError(rc, 0, err)))
		return
	}
	if failure := withheldNativeFailure(rc, statusCode, respBody, respHeaders); failure != nil {
		h.recordAccountPoolOutcome(ctx, rc, failure)
		waitForAccount(rc, failure)
		h.setAgentccErrorHeaders(w, rc)
		writeGenAIErrorFromError(w, failure)
		return
	}
	h.recordAccountPoolStatusOutcome(ctx, rc, statusCode, nil)
	if respBody == nil {
		writeGenAIErrorFromError(w, models.ErrInternal("no response from provider"))
		return
	}

	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(nativeOnlyStatus(statusCode))
	if genaiCarriesError(bytes.TrimSpace(respBody)) {
		respBody = streaming.RedactErrorEventWithSecrets(streaming.Event{Raw: respBody}, rc.ProviderSecrets()...).Raw
	}
	sendAnswer(ctx, w, respBody)
}

// nativeOnlyStatus is the status handleGenAINativeOnly answers with for the
// provider's: its own when it refused the call, 200 otherwise.
func nativeOnlyStatus(status int) int {
	if status < 400 {
		return http.StatusOK
	}
	return status
}

// ─── Translation-path helpers ─────────────────────────────────────────────────

// handleGenAINonStreamViaCanonical routes a non-streaming Gemini
// generateContent request through the canonical provider interface.
func (h *Handlers) handleGenAINonStreamViaCanonical(
	ctx context.Context,
	w http.ResponseWriter,
	rc *models.RequestContext,
	provider providers.Provider,
	translator translation.InboundTranslator,
	canonicalReq *models.ChatCompletionRequest,
) {
	// Without this the pipeline sees a nil rc.Request.
	rc.Request = canonicalReq
	prepareTextInspection(ctx, rc, "genai.generate_content")

	var canonicalResp *models.ChatCompletionResponse
	err := h.engine.Process(ctx, rc, func(ctx context.Context, rc *models.RequestContext) error {
		var callErr error
		canonicalResp, callErr = h.sendChat(ctx, rc, provider, canonicalReq, func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
			return translatedChatCompletion(ctx, provider, req)
		})
		if callErr != nil {
			return callErr
		}
		recordServedBy(rc, provider)
		rc.Response = canonicalResp
		inspectOutput(ctx, rc)
		return nil
	})
	// An output check that withheld the answer is refused like a pre-stage
	// block, and canonicalResp is never served.
	if err = pipelineErr(rc, err); err != nil {
		h.recordAccountPoolOutcome(ctx, rc, err)
		err = providerFailure(rc, err)
		var apiErr *models.APIError
		if errors.As(err, &apiErr) {
			if meta, ok := apiErr.Metadata.(map[string]any); ok {
				if _, attributed := meta["provider"]; attributed {
					h.setAgentccErrorHeaders(w, rc)
					writeGenAIErrorFromError(w, apiErr)
					return
				}
			}
			h.setAgentccErrorHeaders(w, rc)
			apiErr = inspectionError(w, apiErr)
			status, body, ct := translator.ErrorFromCanonical(apiErr)
			models.SetRetryAfter(w, apiErr)
			w.Header().Set("Content-Type", ct)
			w.WriteHeader(status)
			w.Write(body)
			return
		}
		status, body, ct := translator.ErrorFromCanonical(&models.APIError{
			Status:  http.StatusBadGateway,
			Type:    models.ErrTypeServer,
			Message: err.Error(),
		})
		h.setAgentccErrorHeaders(w, rc)
		w.Header().Set("Content-Type", ct)
		w.WriteHeader(status)
		w.Write(body)
		return
	}

	// A plugin answered instead of the provider — a cache hit.
	if isConditionalCacheHit(rc) {
		h.writeConditionalCacheHit(w, rc)
		return
	}
	if canonicalResp == nil {
		canonicalResp = rc.Response
		canonicalResp.JoinAnswerParts() // a cached one can be a chat client's
	}
	if canonicalResp == nil {
		status, errBody, ct := translator.ErrorFromCanonical(&models.APIError{
			Status:  http.StatusInternalServerError,
			Type:    models.ErrTypeServer,
			Message: "no response from provider",
		})
		h.setAgentccErrorHeaders(w, rc)
		w.Header().Set("Content-Type", ct)
		w.WriteHeader(status)
		w.Write(errBody)
		return
	}

	// Track usage.
	if canonicalResp.Usage != nil {
		if canonicalResp.Usage.PromptTokens > 0 {
			rc.Metadata["input_tokens"] = strconv.Itoa(canonicalResp.Usage.PromptTokens)
		}
		if canonicalResp.Usage.CompletionTokens > 0 {
			rc.Metadata["output_tokens"] = strconv.Itoa(canonicalResp.Usage.CompletionTokens)
		}
	}
	if canonicalResp.Model != "" {
		rc.ResolvedModel = canonicalResp.Model
	}
	h.recordAccountPoolOutcome(ctx, rc, nil)

	var respBody []byte
	var marshalErr error
	answerInTurn(ctx, nil, func() { respBody, marshalErr = translator.ResponseFromCanonical(withOpenCut(rc, canonicalResp)) })
	if marshalErr != nil {
		status, errBody, ct := translator.ErrorFromCanonical(&models.APIError{
			Status:  http.StatusInternalServerError,
			Type:    models.ErrTypeServer,
			Message: "failed to format response: " + marshalErr.Error(),
		})
		h.setAgentccErrorHeaders(w, rc)
		w.Header().Set("Content-Type", ct)
		w.WriteHeader(status)
		w.Write(errBody)
		return
	}

	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	sendAnswer(ctx, w, respBody)
}

// handleGenAIStreamViaCanonical routes a streaming Gemini
// streamGenerateContent request through the canonical provider interface,
// piping chunks through the translator's SSE state machine.
func (h *Handlers) handleGenAIStreamViaCanonical(
	ctx context.Context,
	w http.ResponseWriter,
	rc *models.RequestContext,
	provider providers.Provider,
	translator translation.InboundTranslator,
	canonicalReq *models.ChatCompletionRequest,
) {
	rc.Request = canonicalReq
	prepareTextInspection(ctx, rc, "genai.generate_content")
	ctx, cancel := context.WithCancel(ctx)
	var rawChunkCh <-chan models.StreamChunk
	var errCh <-chan error
	var first *models.StreamChunk
	var prefixes []models.StreamChunk
	var clientCanceled bool
	defer cancel()
	// The request's time to first token: from the upstream call to first,
	// its first chunk of model output (waitForManagedStreamStart).
	var ttft ttftClock

	err := h.engine.Process(ctx, rc, func(ctx context.Context, rc *models.RequestContext) error {
		ttft.begin()
		// Keep admission inside Process, before SSE headers and its single
		// post-plugin pass. GenAI also waits past metadata-only prefixes so a
		// credential refusal before model output retains the JSON contract.
		startErr := h.startStream(ctx, ctx, rc, provider, canonicalReq, func(ctx context.Context, req *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
			return translatedStreamChatCompletion(ctx, provider, req)
		}, func(ctx context.Context, chunks <-chan models.StreamChunk, errs <-chan error) error {
			rawChunkCh, errCh = chunks, errs
			if chunks == nil {
				return nil
			}
			recordServedBy(rc, provider)
			admitted, rest, err := awaitCanonicalStreamStart(ctx, chunks, errs)
			errCh = rest
			if err == nil {
				first, prefixes, _, err = waitForStreamStart(ctx, ctx, time.Now(), chunks, rest, false, *admitted)
			}
			return err
		})
		if rawChunkCh == nil {
			return models.ErrUpstreamProvider(http.StatusBadGateway, "upstream provider returned no stream")
		}
		if startErr == nil {
			ttft.record(rc)
			noteRouteDrops(nil, rc, provider, canonicalReq) // the start says in which form it was sent
		}
		if startErr != nil {
			if isServerShutdown(ctx) {
				return startErr
			}
			if errors.Is(ctx.Err(), context.Canceled) {
				clientCanceled = true
				return nil
			}
			if errors.Is(startErr, context.DeadlineExceeded) {
				startErr = models.ErrGatewayTimeout("upstream stream timed out before model output")
			} else if errors.Is(startErr, context.Canceled) {
				startErr = models.ErrUpstreamProvider(0, "provider stream could not start")
			}
		}
		stampProvider(rc, startErr, rc.Provider)
		if startErr != nil && first != nil && first.Usage != nil {
			// Usage reported before the failure still belongs to this call.
			if first.Model != "" {
				rc.ResolvedModel = first.Model
			}
			setUsageResponse(rc, first.Usage)
		}
		return startErr
	})
	// A cache hit an output check withheld is refused like a pre-stage block.
	if err = pipelineErr(rc, err); err != nil {
		h.recordAccountPoolOutcome(ctx, rc, err)
		writeGenAIErrorFromError(w, providerFailure(rc, err))
		return
	}

	if rc.Flags.ShortCircuited && rc.Response != nil {
		h.writeGenAIShortCircuit(w, rc)
		return
	}
	if clientCanceled {
		h.engine.RunPostPlugins(context.Background(), rc)
		return
	}
	if rawChunkCh == nil || first == nil {
		writeGenAIErrorFromError(w, models.ErrInternal("no stream from provider"))
		return
	}
	defer func() { cancelAndDrainStream(cancel, rawChunkCh) }()
	models.StreamStarted(ctx)

	// Tee for usage from the final chunk. It assembles the text for an output
	// check that reads the answer.
	capture := newStreamCapture(rc.Flags.AnswerReaders != 0)
	// A stream that a blocking check on the answer reads is held until the
	// checks have passed the whole answer (heldStream).
	var held *heldStream
	if holdsTheStream(rc) {
		held = newHeldStream(rc, w, &h.held)
		capture.holdAll(rc, &h.held)
	}
	chunkCh, usageCh := teeStreamUsage(ctx, rawChunkCh, capture, append(prefixes, *first)...)

	var failure *models.APIError   // the provider's, which can tell what the call used
	var flushes *streaming.Flusher // the client's, once the stream has started
	finalize := func(detach bool) {
		flushes.End()
		applyCanonicalStreamUsage(rc, usageCh)
		if failure != nil {
			applyStreamFailureEvidence(rc, "", failure.BillingEvidence)
		}
		// After the usage: the tee has finished writing the capture.
		checks := checksContext(ctx, held, detach)
		giveChecksTheStreamedAnswer(checks, rc, capture)
		held.beforeChecks(rc, capture.complete())
		h.engine.RunPostPlugins(checks, rc)
		var outcomeErr error
		if len(rc.Errors) > 0 {
			outcomeErr = rc.Errors[len(rc.Errors)-1]
		}
		h.recordAccountPoolOutcome(ctx, rc, outcomeErr)
	}

	// Translate OpenAI chunks into Gemini SSE events.
	// Gemini's translator uses blocking sends (cap 32); the consumer here drives
	// the drain so backpressure is handled naturally.
	var eventCh <-chan []byte
	var translatorErrCh <-chan error
	if gemini, ok := translator.(*geminitrans.Translator); ok {
		// The accumulator needs the provider outcome before it flushes
		// pending tool arguments. Keep forwarded errors on the provider path.
		eventCh, errCh = gemini.StreamEventsFromCanonicalWithProviderErrors(ctx, rc, chunkCh, errCh)
	} else {
		eventCh, translatorErrCh = translator.StreamEventsFromCanonical(ctx, rc, chunkCh)
	}

	if held != nil {
		w = held
	}
	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "no-cache")
	w.Header().Set("Connection", "keep-alive")
	w.WriteHeader(http.StatusOK)

	flusher, ok := w.(http.Flusher)
	if !ok {
		slog.Warn("streaming not supported", "request_id", rc.RequestID)
		// Stream is open, so the request still has to be accounted for.
		finalize(true)
		return
	}
	flushes = streaming.NewFlusher(flusher, inLine(ctx, rc, held))
	flusher = flushes
	flusher.Flush()

	// With metadata asked for, the latest chunk is held back to carry it
	// (genaiLastEventHolder); without it nothing is held.
	var holder *genaiLastEventHolder
	if wantsStreamMetadata(rc) {
		holder = &genaiLastEventHolder{}
	}
	// fail ends a stream that stopped before its upstream finished it, with
	// the error chunk the Google GenAI SDK raises on, and records apiErr so
	// the request is logged as the failure it was. apiErr is nil when the
	// client left: nothing is reported to it.
	fail := func(apiErr *models.APIError, detach bool) {
		if apiErr != nil {
			rc.AddError(apiErr)
		}
		finalize(detach)
		endFailedGenAIStream(w, flusher, held, rc, holder, rc.RedactAPIErrorForCaller(apiErr))
	}

	// The error chunk the translator sent in the stream, as it came.
	var sentErr *models.APIError
	var providerErr error
	var sawFinish bool // the translator sent the answer's finishReason
	// relay writes one event of the translator to the client.
	relay := func(event []byte) error {
		sawFinish = sawFinish || bytes.Contains(event, []byte(`"finishReason":"`))
		if upstreamErr := genaiUpstreamStreamError(event, rc.ProviderSecrets()...); upstreamErr != nil {
			// The translator's error chunk goes out as it was sent, after
			// what the holder holds back.
			rc.AddError(upstreamErr)
			sentErr = upstreamErr
			event = append(holder.flush(nil), event...)
		} else if holder != nil {
			ev, _ := streaming.NewEventReader(bytes.NewReader(event)).Next()
			if event = holder.push(ev); len(event) == 0 {
				return nil
			}
		}
		if _, writeErr := w.Write(event); writeErr != nil {
			return writeErr
		}
		flushes.Sent(len(event))
		return nil
	}
	for {
		if len(eventCh) == 0 {
			flushes.Rest()
		}
		select {
		case <-ctx.Done():
			markClientCancelled(ctx, rc)
			// The translator ends with ctx, after the text that it had left.
			for eventCh != nil {
				event, ok := <-eventCh
				if !ok || relay(event) != nil {
					break
				}
			}
			fail(genaiStreamEndError(ctx, ctx, rc, ctx.Err()), true)
			return

		case event, ok := <-eventCh:
			if !ok {
				// break, not continue: the check below the select ends the
				// stream once every channel has closed.
				eventCh = nil
				break
			}
			if writeErr := relay(event); writeErr != nil {
				slog.Warn("error writing translated genai stream", "request_id", rc.RequestID, "error", writeErr)
				markShutdownCut(ctx, rc, sawFinish)
				finalize(true)
				return
			}

		case err, ok := <-translatorErrCh:
			if !ok {
				// Error channel closed. Keep draining eventCh — final events
				// (finishReason payload, usageMetadata) may still be buffered.
				translatorErrCh = nil
				break
			}
			if err != nil {
				// The translator's error can quote the provider's chunk it
				// failed on, so the warning records only its error type.
				slog.Warn("translator stream error", "request_id", rc.RequestID, models.ErrorTypeAttr(err))
				fail(models.ErrUpstreamProvider(0, "translating the stream: "+err.Error()), false)
				return
			}

		case err, ok := <-errCh:
			if !ok {
				errCh = nil
				break
			}
			if err != nil {
				// Save the provider's terminal error and keep draining eventCh
				// so already-queued chunks are forwarded and accounted for before
				// the error is emitted in-stream.
				providerErr = err
				errCh = nil
				break
			}
		}

		if eventCh == nil && errCh == nil && translatorErrCh == nil {
			if providerErr != nil {
				// A provider's error is not built by a redacting constructor,
				// and its code is provider text too: the log records it
				// through rc.LoggedError, redacting request credentials.
				slog.Warn("provider stream error", "request_id", rc.RequestID, "error", rc.LoggedError(providerErr))
				errors.As(providerErr, &failure)
				fail(genaiStreamEndError(ctx, ctx, rc, providerErr), ctx.Err() != nil)
				return
			}
			// Every channel closed. The deadline closes them too, and the
			// providers report nothing once it has passed.
			if apiErr, finished := genaiClosedStreamError(ctx, ctx, rc, nil); !finished {
				fail(apiErr, ctx.Err() != nil)
				return
			}
			finalize(false)
			endGenAIStream(w, flusher, held, rc, holder, sentErr)
			return
		}
	}
}

// genaiBodyRefusal is the 400 for a body genaifmt.CheckUniqueKeys refuses.
func genaiBodyRefusal(err error) *models.APIError {
	switch {
	case errors.Is(err, genaifmt.ErrRepeatedKey):
		return models.ErrJSONBodyRefusal("repeated_json_key", err.Error())
	case errors.Is(err, genaifmt.ErrTrailingData):
		return models.ErrJSONBodyRefusal("trailing_json_data", genaifmt.ErrTrailingData.Error())
	case errors.Is(err, genaifmt.ErrNestedTooDeep):
		return models.ErrJSONBodyRefusal("json_too_deep", genaifmt.ErrNestedTooDeep.Error())
	default:
		return models.ErrJSONBodyRefusal("malformed_json", genaifmt.ErrInvalidJSON.Error())
	}
}

// writeGenAIErrorFromError converts an error to Google GenAI error format.
func writeGenAIErrorFromError(w http.ResponseWriter, err error) {
	var apiErr *models.APIError
	if errors.As(err, &apiErr) {
		genaifmt.WriteAPIError(w, apiErr)
		return
	}
	genaifmt.WriteError(w, http.StatusInternalServerError, "INTERNAL", err.Error())
}
