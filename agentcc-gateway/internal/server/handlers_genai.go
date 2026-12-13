package server

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"strconv"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/genaifmt"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
	"github.com/futureagi/agentcc-gateway/internal/translation"
	geminitrans "github.com/futureagi/agentcc-gateway/internal/translation/gemini"
)

// GenAIHandler handles POST /v1beta/models/{model_action} — native Google GenAI API pass-through.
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

	rc.RequestID = models.GetRequestID(r.Context())
	rc.TraceID = w.Header().Get("x-agentcc-trace-id")
	rc.Model = model
	// Retain provider-qualified routing identity, but send only the model name
	// upstream on the native Google API (e.g. vertex_ai/gemini-3.8-flash).
	providerParam := r.URL.Query().Get("provider")
	if providerParam != "" {
		rc.Model = providerParam + "/" + model
	}
	// The name as the caller wrote it, before any configured rename.
	callerModel := rc.Model
	rc.RequestHeaders = cloneRequestHeaders(r)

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

	rc.Metadata["client_ip"] = h.clientIP(r)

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

	// Extract agentcc metadata.
	if meta := r.Header.Get("x-agentcc-metadata"); meta != "" {
		parseMetadataHeader(meta, rc)
	}
	applyCacheHeaders(rc, r)

	// Read request body.
	body, err := io.ReadAll(io.LimitReader(r.Body, h.maxBodySize+1))
	if err != nil {
		genaifmt.WriteError(w, http.StatusBadRequest, "INVALID_ARGUMENT", "Failed to read request body")
		return
	}
	if int64(len(body)) > h.maxBodySize {
		genaifmt.WriteError(w, http.StatusRequestEntityTooLarge, "INVALID_ARGUMENT",
			fmt.Sprintf("Request body exceeds maximum size of %d bytes", h.maxBodySize))
		return
	}

	// Guardrails inspect, and billing counts, a parse of this body that keeps
	// the last value of a repeated key, while the provider gets bytes of it as
	// sent: the whole body on the native path, and function arguments, function
	// responses and schemas when translated. A provider that keeps the first
	// value would act on content that was never inspected or billed, so such a
	// body is refused, for every action, before it is read for anything else,
	// before the model is looked up, and before anything is sent.
	if err := genaifmt.CheckUniqueKeys(body); err != nil {
		genaifmt.WriteAPIError(w, jsonBodyRefusal(err))
		return
	}

	// Caller dimensions from the body's own non-spec fields. Read from the raw
	// bytes: the native pass-through below never unmarshals this body.
	applyCallerExtrasFromBody(rc, body, geminitrans.KnownRequestFields())

	// Resolve timeout and context.
	timeout := h.resolveTimeout(rc, r)
	ctx, cancel := context.WithTimeout(r.Context(), timeout)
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

	// Same alias resolution and access-group check as the other model routes,
	// before any provider is resolved.
	requestedModel := rc.Model
	if !h.enforceGenAIAccessGroups(w, r, rc) {
		return
	}
	if rc.Model != requestedModel {
		// An alias was resolved: the provider must get the model it names.
		model = providers.ResolveModelName(rc.Model)
	}

	provider, upstreamModel, err := h.resolveProviderWithOrgFallback(ctx, rc, orgID, orgCfg, rc.Model)
	if err != nil {
		writeGenAIErrorFromError(w, err)
		return
	}
	if !h.genAIQualifiedNameAllowed(rc, callerModel, providerParam) {
		keyGroups := splitCSV(rc.Metadata["key_access_groups"])
		genaifmt.WriteAPIError(w, models.ErrForbidden(fmt.Sprintf(
			"Model %q is not available for this API key. %s",
			providers.ResolveModelName(rc.Model), h.accessGroupChecker.DescribeAllowed(keyGroups))))
		return
	}
	if upstreamModel != rc.Model {
		model = providers.ResolveModelName(upstreamModel)
	}

	// Caller headers passed upstream on the native path. Only the allowlisted
	// ones go: the caller's x-goog-api-key authenticated it to this gateway,
	// and Google gets the provider's credential instead.
	googleHeaders := genaifmt.ForwardedHeaders(r.Header)

	// embedContent and countTokens are native-only (no canonical equivalent).
	// Route them to the native provider, or 501 if not available.
	if action == "embedContent" || action == "countTokens" {
		gp, ok := provider.(providers.GenAINativeProvider)
		if !ok {
			if action == "embedContent" {
				genaifmt.WriteError(w, http.StatusNotFound, "NOT_FOUND",
					fmt.Sprintf("Provider %q does not support native GenAI embedContent. "+
						"Re-register with api_format=\"google\".", rc.Provider))
			} else {
				// countTokens — 501 for non-native backends per spec.
				h.setAgentccHeaders(w, rc)
				genaifmt.WriteError(w, http.StatusNotImplemented, "UNIMPLEMENTED",
					fmt.Sprintf("countTokens is not supported for provider %q (api_format is not google). "+
						"Token counts are in the usageMetadata block of generateContent responses.", rc.Provider))
			}
			return
		}
		call := func(ctx context.Context, target providers.GenAINativeProvider, targetModel string) ([]byte, int, error) {
			return target.GenAICountTokens(ctx, targetModel, body, googleHeaders)
		}
		if action == "embedContent" {
			call = func(ctx context.Context, target providers.GenAINativeProvider, targetModel string) ([]byte, int, error) {
				respBody, status, err := target.EmbedContent(ctx, targetModel, body, googleHeaders)
				if err == nil && status >= http.StatusOK && status < http.StatusMultipleChoices {
					// Only an embedding that was made is billed.
					rc.Metadata["input_characters"] = strconv.Itoa(genaifmt.EmbedInputCharacters(body))
				}
				return respBody, status, err
			}
		}
		h.handleGenAINativeOnly(ctx, w, rc, gp, model, call)
		return
	}

	if !completeNativeInput("google", body) {
		rc.GuardrailInputUnsupported = "GenAI input contains content without a complete text projection"
	}

	// Fast path: provider natively speaks GenAI.
	if gp, ok := provider.(providers.GenAINativeProvider); ok {
		rc.GuardrailRequest, err = geminitrans.NativeInspectionRequest(body)
		if err != nil {
			// Never dispatch the original body with a partial inspection view.
			genaifmt.WriteError(w, http.StatusBadRequest, "INVALID_ARGUMENT", "Cannot inspect GenAI request")
			return
		}
		switch action {
		case "generateContent":
			h.handleGenAINonStream(ctx, w, rc, gp, model, body, googleHeaders)
		case "streamGenerateContent":
			h.handleGenAIStream(ctx, w, rc, gp, model, body, googleHeaders)
		}
		return
	}

	// Translation path: provider speaks OpenAI-canonical internally.
	translator, ok := translation.InboundFor("google")
	if !ok {
		genaifmt.WriteError(w, http.StatusInternalServerError, "INTERNAL", "google translator not registered")
		return
	}

	canonicalReq, drops, err := translator.RequestToCanonical(body)
	if err != nil {
		status, errBody, ct := inspectionErrorFromCanonical(w, translator, &models.APIError{
			Status:  http.StatusBadRequest,
			Type:    models.ErrTypeInvalidRequest,
			Message: err.Error(),
		})
		w.Header().Set("Content-Type", ct)
		w.WriteHeader(status)
		w.Write(errBody)
		return
	}
	canonicalReq.Model = upstreamModel
	canonicalReq.Stream = action == "streamGenerateContent"
	canonicalReq.TranslatedFrom = "google"
	rc.TranslationDrops = drops
	if len(drops) > 0 {
		joined := strings.Join(drops, ",")
		rc.Metadata["translation_drops"] = joined
		w.Header().Set("x-agentcc-translation-drops", joined)
	}

	switch action {
	case "generateContent":
		h.handleGenAINonStreamViaCanonical(ctx, w, rc, provider, translator, canonicalReq)
	case "streamGenerateContent":
		h.handleGenAIStreamViaCanonical(ctx, w, rc, provider, translator, canonicalReq)
	}
}

// enforceGenAIAccessGroups resolves a model alias in the key's access groups
// and checks the resolved model against them. On denial it writes a GenAI-format
// 403 and returns false. A key with no groups, or a gateway with no groups
// configured, is not restricted.
func (h *Handlers) enforceGenAIAccessGroups(w http.ResponseWriter, r *http.Request, rc *models.RequestContext) bool {
	if middleware.IsLicenseAuthorized(r.Context()) && rc.Metadata["key_access_groups"] == "" {
		rc.Metadata["key_access_groups"] = "internal"
		rc.Metadata["key_type"] = "internal"
	}

	keyGroups := splitCSV(rc.Metadata["key_access_groups"])
	if h.accessGroupChecker.IsEnabled() && len(keyGroups) > 0 {
		resolved := h.accessGroupChecker.ResolveAlias(rc.Model, keyGroups)
		if resolved != rc.Model {
			rc.RequestedModel = rc.Model
			rc.SetMetadata("model_alias", rc.Model)
			rc.Model = resolved
		}
		matchedGroup, allowed := h.accessGroupChecker.Check(rc.Model, keyGroups)
		if !allowed {
			desc := h.accessGroupChecker.DescribeAllowed(keyGroups)
			genaifmt.WriteAPIError(w, models.ErrForbidden(
				fmt.Sprintf("Model %q is not available for this API key. %s", rc.Model, desc)))
			return false
		}
		if matchedGroup != "" {
			rc.SetMetadata("access_group_matched", matchedGroup)
		}
	}
	rc.Flags.AccessGroupModel = rc.Model
	return true
}

// genAIQualifiedNameAllowed checks, for a key with access groups, a
// provider-qualified name the caller wrote (a "prefix/model" path or
// ?provider=) once its provider is resolved. The group check saw the whole
// name; the provider gets the model part. That is what was checked only when
// the name is configured as written or its one prefix is the provider it
// resolved to, so anything else is turned away:
//   - a ?provider= value with a '/', which would let the checked name and the
//     model sent differ by more than the provider;
//   - a prefix that chose no provider (it fell back to the default one), and
//     a name with more than one '/', unless configured as written.
//
// Configured means the gateway's own configuration as loaded: a provider's
// model list or model_map, the organization's model map and provider model
// lists, or a routing target. Nothing the caller sends, metadata included,
// counts. Names renamed by configuration (an alias, an organization
// override) are not the caller's and are not checked again.
func (h *Handlers) genAIQualifiedNameAllowed(rc *models.RequestContext, callerModel, providerParam string) bool {
	keyGroups := splitCSV(rc.Metadata["key_access_groups"])
	if !h.accessGroupChecker.IsEnabled() || len(keyGroups) == 0 {
		return true
	}
	if strings.Contains(providerParam, "/") {
		return false
	}
	prefix, rest, qualified := strings.Cut(callerModel, "/")
	if !qualified || rc.Model != callerModel {
		return true
	}
	if len(h.registry.ProvidersFor(rc.Model)) > 0 {
		return true
	}
	if _, ok := rc.OrgModelMap[rc.Model]; ok {
		return true
	}
	if router := h.registry.Router(); router != nil && router.Snapshot(rc.Model).Len() > 0 {
		return true
	}
	return !strings.Contains(rest, "/") && strings.EqualFold(prefix, rc.Provider)
}

// ─── Native pass-through helpers ─────────────────────────────────────────────

func (h *Handlers) handleGenAINonStream(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, gp providers.GenAINativeProvider, model string, reqBody []byte, headers map[string]string) {
	h.prepareFallbackCandidates(ctx, rc, nil)
	boundFallback := rc.FallbackModel
	var respBody []byte
	var rejection *models.APIError

	callNative := func(ctx context.Context, rc *models.RequestContext, target providers.GenAINativeProvider, targetModel string) error {
		rejection = nil
		var statusCode int
		var callErr error
		respBody, statusCode, callErr = target.GenerateContent(ctx, targetModel, reqBody, headers)
		if callErr != nil {
			return callErr
		}
		recordServedBy(rc, target)
		if rejection = models.NativeRelayStatusError(statusCode); rejection != nil {
			return rejection
		}
		applyGenAIUsage(rc, respBody)
		rc.GuardrailResponse = assistantText(genaiResponseText(respBody))
		setNativeOutputProjection(rc, "google", respBody)
		return nil
	}

	err := h.processTextInspection(ctx, rc, "genai.generate", func(ctx context.Context, rc *models.RequestContext) error {
		if resolvedFallbackRefused(rc, boundFallback) {
			return h.callResolvedModelFallbacks(ctx, rc, nil, func(p providers.Provider, upstreamModel string) error {
				if fbGP, ok := p.(providers.GenAINativeProvider); ok {
					return callNative(ctx, rc, fbGP, providers.ResolveModelName(upstreamModel))
				}
				rejection = nil
				translator, ok := translation.InboundFor("google")
				if !ok {
					return errFallbackProviderUnsupported
				}
				canonicalReq, _, err := translator.RequestToCanonical(reqBody)
				if err != nil {
					return errFallbackProviderUnsupported
				}
				canonicalReq.Model = upstreamModel
				canonicalReq.Stream = false
				canonicalReq.TranslatedFrom = "google"
				noteRouteDrops(w, rc, p, canonicalReq)
				canonicalResp, callErr := p.ChatCompletion(ctx, canonicalReq)
				if callErr != nil {
					return callErr
				}
				recordServedBy(rc, p)
				rc.Response = canonicalResp
				if canonicalResp.Model != "" {
					rc.ResolvedModel = canonicalResp.Model
				}
				out, err := translator.ResponseFromCanonical(canonicalResp)
				if err != nil {
					return err
				}
				respBody = out
				applyGenAIUsage(rc, respBody)
				rc.GuardrailResponse = assistantText(genaiResponseText(respBody))
				setNativeOutputProjection(rc, "google", respBody)
				return nil
			})
		}
		return callNative(ctx, rc, gp, model)
	})
	if err != nil {
		if rejection != nil {
			h.setAgentccHeaders(w, rc)
		}
		writeGenAIErrorFromError(w, err)
		return
	}

	// A plugin answered instead of the provider — a cache hit.
	if respBody == nil {
		h.writeGenAIShortCircuit(w, rc)
		return
	}

	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	w.Write(respBody)
}

func (h *Handlers) handleGenAIStream(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, gp providers.GenAINativeProvider, model string, reqBody []byte, headers map[string]string) {
	h.prepareFallbackCandidates(ctx, rc, nil)
	boundFallback := rc.FallbackModel
	var stream io.ReadCloser
	var rejection *models.APIError
	var canonicalTranslator translation.InboundTranslator
	var canonicalRawCh <-chan models.StreamChunk
	var canonicalErrCh <-chan error
	var canonicalFirst *models.StreamChunk

	callNative := func(ctx context.Context, rc *models.RequestContext, target providers.GenAINativeProvider, targetModel string) error {
		rejection = nil
		var statusCode int
		var callErr error
		stream, statusCode, callErr = target.StreamGenerateContent(ctx, targetModel, reqBody, headers)
		if callErr != nil {
			return callErr
		}
		recordServedBy(rc, target)
		if rejection = models.NativeRelayStatusError(statusCode); rejection != nil {
			if stream != nil {
				stream.Close()
				stream = nil
			}
			return rejection
		}
		return nil
	}

	// Post-plugins wait for the closing chunk, where the counts arrive.
	if err := h.processTextInspection(ctx, rc, "genai.generate", func(ctx context.Context, rc *models.RequestContext) error {
		if resolvedFallbackRefused(rc, boundFallback) {
			return h.callResolvedModelFallbacks(ctx, rc, nil, func(p providers.Provider, upstreamModel string) error {
				if fbGP, ok := p.(providers.GenAINativeProvider); ok {
					return callNative(ctx, rc, fbGP, providers.ResolveModelName(upstreamModel))
				}
				rejection = nil
				translator, ok := translation.InboundFor("google")
				if !ok {
					return errFallbackProviderUnsupported
				}
				canonicalReq, _, err := translator.RequestToCanonical(reqBody)
				if err != nil {
					return errFallbackProviderUnsupported
				}
				canonicalReq.Model = upstreamModel
				canonicalReq.Stream = true
				canonicalReq.TranslatedFrom = "google"
				noteRouteDrops(w, rc, p, canonicalReq)
				rawCh, errCh := p.StreamChatCompletion(ctx, canonicalReq)
				if rawCh == nil {
					return models.ErrInternal("no stream from provider")
				}
				first, err := waitForFirstStreamChunk(ctx, rawCh, errCh)
				if err != nil {
					var apiErr *models.APIError
					if errors.As(err, &apiErr) {
						return apiErr
					}
					return deadlineAsTimeout(ctx, models.ErrUpstreamProvider(0, "provider stream could not start"))
				}
				recordServedBy(rc, p)
				canonicalTranslator = translator
				canonicalRawCh = rawCh
				canonicalErrCh = errCh
				canonicalFirst = first
				return nil
			})
		}
		return callNative(ctx, rc, gp, model)
	}); err != nil {
		if stream != nil {
			stream.Close()
		}
		if rejection != nil {
			h.setAgentccHeaders(w, rc)
		}
		writeGenAIErrorFromError(w, err)
		return
	}

	if canonicalFirst != nil {
		h.relayGenAICanonicalStream(ctx, w, rc, canonicalTranslator, canonicalRawCh, canonicalErrCh, canonicalFirst)
		return
	}

	if rc.Flags.ShortCircuited && rc.Response != nil {
		h.writeGenAIShortCircuit(w, rc)
		return
	}
	if stream == nil {
		writeGenAIErrorFromError(w, models.ErrInternal("no stream from provider"))
		return
	}
	defer stream.Close()

	var usage genaifmt.StreamUsageScanner
	finalize := func(detach bool) {
		applyGenAIStreamUsage(rc, &usage)
		pluginCtx := ctx
		if detach {
			pluginCtx = context.Background()
		}
		h.engine.RunPostPlugins(pluginCtx, rc)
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
	flusher.Flush()

	// With metadata asked for, the latest chunk is held back to carry it.
	var holder *lastEventHolder
	if wantsStreamMetadata(rc) {
		holder = &lastEventHolder{}
	}

	reportError := func(err error) {
		if holder != nil {
			writeAndFlush(w, flusher, holder.flush(nil))
		}
		if apiErr := streamEndError(ctx, err); apiErr != nil {
			writeGenAIStreamError(w, flusher, rc, apiErr)
		}
	}

	// Relay the stream one event at a time, each as it arrived, so a failure
	// is reported after a whole event rather than inside one.
	events := streaming.NewEventReader(stream)
	for {
		ev, readErr := events.Next()
		usage.Write(ev.Raw)
		if readErr != nil && readErr != io.EOF {
			// The event the error cut off is not forwarded: run into the error
			// chunk, it would hide that chunk from the client's parser.
			slog.Warn("error reading genai stream", "request_id", rc.RequestID, "error", readErr)
			reportError(readErr)
			break
		}
		if apiErr := nativeStreamError(ev.Name, ev.Data()); apiErr != nil {
			reportError(apiErr)
			if readErr == nil {
				collectRemainingUsage(ctx, events, usage.Write)
			}
			break
		}
		out := ev.Raw
		if holder != nil {
			out = holder.push(ev)
		}
		if len(out) > 0 {
			if _, writeErr := w.Write(out); writeErr != nil {
				slog.Warn("error writing genai stream", "request_id", rc.RequestID, "error", writeErr)
				// Client gone, tokens still spent — detach from its context.
				finalize(true)
				return
			}
			flusher.Flush()
		}
		if readErr == io.EOF {
			finalize(false)
			if holder != nil {
				writeAndFlush(w, flusher, holder.flush(streamMetadata(rc)))
			}
			return
		}
		if ctx.Err() != nil {
			reportError(ctx.Err())
			break
		}
	}
	finalize(ctx.Err() != nil)
}

// writeAndFlush sends bytes a stream has already committed to, if there are
// any. A failed write needs no handling here: the client is gone, and the
// caller is ending the stream either way.
func writeAndFlush(w io.Writer, flusher http.Flusher, out []byte) {
	if len(out) == 0 {
		return
	}
	if _, err := w.Write(out); err == nil {
		flusher.Flush()
	}
}

// writeGenAIStreamError reports a failure inside a stream that has already
// answered 200, and records it, so the request is logged as the failure it was.
func writeGenAIStreamError(w http.ResponseWriter, flusher http.Flusher, rc *models.RequestContext, apiErr *models.APIError) {
	rc.AddError(apiErr)
	if _, err := w.Write(genaifmt.StreamErrorEvent(apiErr)); err == nil {
		flusher.Flush()
	}
}

// genaiStreamError is the failure a GenAI stream event reports, or nil. A
// GenAI stream has no error event; a failing upstream, or the translator,
// sends an error object in place of a chunk.
func genaiStreamError(raw []byte) *models.APIError {
	if !bytes.Contains(raw, []byte(`"error"`)) {
		return nil
	}
	ev, _ := streaming.NewEventReader(bytes.NewReader(raw)).Next()
	data := bytes.TrimSpace(ev.Data())
	if !bytes.HasPrefix(data, []byte(`{"error"`)) {
		return nil
	}
	return upstreamStreamError(data)
}

// applyGenAIUsage lifts usageMetadata onto rc. rc.Response is populated because
// that is what the cost plugin prices from; it carries usage only.
func applyGenAIUsage(rc *models.RequestContext, respBody []byte) {
	promptTokens, completionTokens, _, cached := genaifmt.ExtractUsageMetadata(respBody)
	if model := genaifmt.ExtractModelVersion(respBody); model != "" {
		rc.ResolvedModel = model
	}
	if promptTokens > 0 {
		rc.Metadata["input_tokens"] = strconv.Itoa(promptTokens)
	}
	if completionTokens > 0 {
		rc.Metadata["output_tokens"] = strconv.Itoa(completionTokens)
	}
	if promptTokens == 0 && completionTokens == 0 {
		return
	}
	setUsageResponse(rc, promptTokens, completionTokens)
	rc.Response.Usage.PromptTokensDetails = models.CachedTokensDetails(cached)
}

// applyGenAIStreamUsage moves collected counts onto rc. Left nil when the
// stream reported none, so the cost plugin skips rather than bills zero.
func applyGenAIStreamUsage(rc *models.RequestContext, usage *genaifmt.StreamUsageScanner) {
	if model := usage.Model(); model != "" {
		rc.ResolvedModel = model
	}
	promptTokens, completionTokens, cached, ok := usage.Usage()
	if !ok {
		return
	}
	if promptTokens > 0 {
		rc.Metadata["input_tokens"] = strconv.Itoa(promptTokens)
	}
	if completionTokens > 0 {
		rc.Metadata["output_tokens"] = strconv.Itoa(completionTokens)
	}
	setUsageResponse(rc, promptTokens, completionTokens)
	rc.Response.Usage.PromptTokensDetails = models.CachedTokensDetails(cached)
}

// writeGenAIShortCircuit renders a plugin-produced response in GenAI format.
func (h *Handlers) writeGenAIShortCircuit(w http.ResponseWriter, rc *models.RequestContext) {
	translator, ok := translation.InboundFor("google")
	if !ok || rc.Response == nil {
		h.setAgentccHeaders(w, rc)
		genaifmt.WriteError(w, http.StatusInternalServerError, "INTERNAL",
			"request was answered internally but the response could not be formatted")
		return
	}
	out, err := translator.ResponseFromCanonical(rc.Response)
	if err != nil {
		h.setAgentccHeaders(w, rc)
		genaifmt.WriteError(w, http.StatusInternalServerError, "INTERNAL",
			"failed to format response: "+err.Error())
		return
	}
	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	w.Write(out)
}

// handleGenAINativeOnly serves countTokens and embedContent. They have no
// canonical form, but still go through the pipeline: without it the key is
// never authenticated, and the call is neither rate-limited nor logged.
func (h *Handlers) handleGenAINativeOnly(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, gp providers.GenAINativeProvider, model string, call func(context.Context, providers.GenAINativeProvider, string) ([]byte, int, error)) {
	h.prepareFallbackCandidates(ctx, rc, nil)
	boundFallback := rc.FallbackModel
	var respBody []byte
	var rejection *models.APIError
	run := func(ctx context.Context, target providers.GenAINativeProvider, targetModel string) error {
		rejection = nil
		var statusCode int
		var callErr error
		respBody, statusCode, callErr = call(ctx, target, targetModel)
		if callErr != nil {
			return callErr
		}
		if rejection = models.NativeRelayStatusError(statusCode); rejection != nil {
			return rejection
		}
		return nil
	}
	if err := h.engine.Process(ctx, rc, func(ctx context.Context, rc *models.RequestContext) error {
		if resolvedFallbackRefused(rc, boundFallback) {
			return h.callResolvedModelFallbacks(ctx, rc, nil, func(p providers.Provider, upstreamModel string) error {
				fbGP, ok := p.(providers.GenAINativeProvider)
				if !ok {
					return errFallbackProviderUnsupported
				}
				return run(ctx, fbGP, providers.ResolveModelName(upstreamModel))
			})
		}
		return run(ctx, gp, model)
	}); err != nil {
		if rejection != nil {
			h.setAgentccHeaders(w, rc)
		}
		writeGenAIErrorFromError(w, err)
		return
	}
	if respBody == nil {
		writeGenAIErrorFromError(w, models.ErrInternal("no response from provider"))
		return
	}

	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	w.Write(respBody)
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
	h.prepareFallbackCandidates(ctx, rc, nil)
	boundFallback := rc.FallbackModel
	originalModel := canonicalReq.Model

	var canonicalResp *models.ChatCompletionResponse
	callCanonical := func(ctx context.Context, rc *models.RequestContext, target providers.Provider) error {
		noteRouteDrops(w, rc, target, canonicalReq)
		var callErr error
		canonicalResp, callErr = target.ChatCompletion(ctx, canonicalReq)
		if callErr != nil {
			return callErr
		}
		recordServedBy(rc, target)
		rc.Response = canonicalResp
		return nil
	}
	err := h.processTextInspection(ctx, rc, "genai.generate", func(ctx context.Context, rc *models.RequestContext) error {
		if resolvedFallbackRefused(rc, boundFallback) {
			err := h.callResolvedModelFallbacks(ctx, rc, nil, func(p providers.Provider, upstreamModel string) error {
				canonicalReq.Model = upstreamModel
				return callCanonical(ctx, rc, p)
			})
			if err != nil {
				canonicalReq.Model = originalModel
			}
			return err
		}
		return callCanonical(ctx, rc, provider)
	})
	if err != nil {
		var apiErr *models.APIError
		if errors.As(err, &apiErr) {
			status, body, ct := inspectionErrorFromCanonical(w, translator, apiErr)
			h.setAgentccHeaders(w, rc)
			w.Header().Set("Content-Type", ct)
			w.WriteHeader(status)
			w.Write(body)
			return
		}
		status, body, ct := inspectionErrorFromCanonical(w, translator, &models.APIError{
			Status:  http.StatusBadGateway,
			Type:    models.ErrTypeServer,
			Message: err.Error(),
		})
		h.setAgentccHeaders(w, rc)
		w.Header().Set("Content-Type", ct)
		w.WriteHeader(status)
		w.Write(body)
		return
	}

	// A plugin answered instead of the provider — a cache hit.
	if canonicalResp == nil {
		canonicalResp = rc.Response
	}
	if canonicalResp == nil {
		status, errBody, ct := inspectionErrorFromCanonical(w, translator, &models.APIError{
			Status:  http.StatusInternalServerError,
			Type:    models.ErrTypeServer,
			Message: "no response from provider",
		})
		h.setAgentccHeaders(w, rc)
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

	respBody, marshalErr := translator.ResponseFromCanonical(canonicalResp)
	if marshalErr != nil {
		status, errBody, ct := inspectionErrorFromCanonical(w, translator, &models.APIError{
			Status:  http.StatusInternalServerError,
			Type:    models.ErrTypeServer,
			Message: "failed to format response: " + marshalErr.Error(),
		})
		h.setAgentccHeaders(w, rc)
		w.Header().Set("Content-Type", ct)
		w.WriteHeader(status)
		w.Write(errBody)
		return
	}

	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	w.Write(respBody)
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
	h.prepareFallbackCandidates(ctx, rc, nil)
	boundFallback := rc.FallbackModel
	originalModel := canonicalReq.Model

	var rawChunkCh <-chan models.StreamChunk
	var errCh <-chan error
	var first *models.StreamChunk

	startStream := func(ctx context.Context, rc *models.RequestContext, target providers.Provider) error {
		noteRouteDrops(w, rc, target, canonicalReq)
		rawChunkCh, errCh = target.StreamChatCompletion(ctx, canonicalReq)
		if rawChunkCh == nil {
			return models.ErrInternal("no stream from provider")
		}
		// An adapter can return channels before validating the tool policy.
		// Do not record success or commit SSE headers until a chunk arrives.
		var err error
		first, err = waitForFirstStreamChunk(ctx, rawChunkCh, errCh)
		if err != nil {
			var apiErr *models.APIError
			if errors.As(err, &apiErr) {
				return apiErr
			}
			return deadlineAsTimeout(ctx, models.ErrUpstreamProvider(0, "provider stream could not start"))
		}
		recordServedBy(rc, target)
		return nil
	}

	if err := h.processTextInspection(ctx, rc, "genai.generate", func(ctx context.Context, rc *models.RequestContext) error {
		if resolvedFallbackRefused(rc, boundFallback) {
			err := h.callResolvedModelFallbacks(ctx, rc, nil, func(p providers.Provider, upstreamModel string) error {
				canonicalReq.Model = upstreamModel
				return startStream(ctx, rc, p)
			})
			if err != nil {
				canonicalReq.Model = originalModel
			}
			return err
		}
		return startStream(ctx, rc, provider)
	}); err != nil {
		writeGenAIErrorFromError(w, err)
		return
	}

	if rc.Flags.ShortCircuited && rc.Response != nil {
		h.writeGenAIShortCircuit(w, rc)
		return
	}
	if first == nil {
		writeGenAIErrorFromError(w, models.ErrInternal("no stream from provider"))
		return
	}
	h.relayGenAICanonicalStream(ctx, w, rc, translator, rawChunkCh, errCh, first)
}

func (h *Handlers) relayGenAICanonicalStream(
	ctx context.Context,
	w http.ResponseWriter,
	rc *models.RequestContext,
	translator translation.InboundTranslator,
	rawChunkCh <-chan models.StreamChunk,
	errCh <-chan error,
	first *models.StreamChunk,
) {

	// Forward the already-read chunk to both the translator and usage tracker.
	chunkCh, usageCh := teeStreamUsage(ctx, rawChunkCh, *first)

	finalize := func(detach bool) {
		applyCanonicalStreamUsage(rc, usageCh)
		pluginCtx := ctx
		if detach {
			pluginCtx = context.Background()
		}
		h.engine.RunPostPlugins(pluginCtx, rc)
	}

	// Translate OpenAI chunks into Gemini SSE events.
	// Gemini's translator uses blocking sends (cap 32); the consumer here drives
	// the drain so backpressure is handled naturally.
	eventCh, translatorErrCh := translator.StreamEventsFromCanonical(ctx, chunkCh)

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
	flusher.Flush()

	// With metadata asked for, the latest chunk is held back to carry it.
	// release sends it as it came, before an error ends the stream.
	var holder *lastEventHolder
	if wantsStreamMetadata(rc) {
		holder = &lastEventHolder{}
	}
	release := func() {
		if holder != nil {
			writeAndFlush(w, flusher, holder.flush(nil))
		}
	}

	for {
		select {
		case <-ctx.Done():
			release()
			if apiErr := streamEndError(ctx, ctx.Err()); apiErr != nil {
				writeGenAIStreamError(w, flusher, rc, apiErr)
			}
			finalize(true)
			return

		case event, ok := <-eventCh:
			if !ok {
				// break, not continue: the check after the select is what
				// ends the stream once every channel has closed.
				eventCh = nil
				break
			}
			if apiErr := genaiStreamError(event); apiErr != nil {
				rc.AddError(apiErr)
			}
			if holder != nil {
				ev, _ := streaming.NewEventReader(bytes.NewReader(event)).Next()
				if event = holder.push(ev); len(event) == 0 {
					break
				}
			}
			if _, writeErr := w.Write(event); writeErr != nil {
				slog.Warn("error writing translated genai stream", "request_id", rc.RequestID, "error", writeErr)
				finalize(true)
				return
			}
			flusher.Flush()

		case err, ok := <-translatorErrCh:
			if !ok {
				// Error channel closed. Keep draining eventCh — final events
				// (finishReason payload, usageMetadata) may still be buffered.
				translatorErrCh = nil
				break
			}
			if err != nil {
				slog.Warn("translator stream error", "request_id", rc.RequestID, models.ErrorTypeAttr(err))
				release()
				writeGenAIStreamError(w, flusher, rc, models.ErrUpstreamProvider(0, "translating the stream: "+err.Error()))
				finalize(false)
				return
			}

		case err, ok := <-errCh:
			if !ok {
				errCh = nil
				break
			}
			if err != nil {
				slog.Warn("provider stream error", "request_id", rc.RequestID, "error", rc.LoggedError(err))
				release()
				if apiErr := streamEndError(ctx, err); apiErr != nil {
					writeGenAIStreamError(w, flusher, rc, apiErr)
				}
				finalize(false)
				return
			}
		}

		if eventCh == nil && errCh == nil && translatorErrCh == nil {
			// Every channel closed. The deadline closes them too, and the
			// providers report nothing once it has passed.
			if apiErr, finished := closedStreamError(ctx, nil); !finished {
				release()
				if apiErr != nil {
					writeGenAIStreamError(w, flusher, rc, apiErr)
				}
				finalize(ctx.Err() != nil)
				return
			}
			finalize(false)
			if holder != nil {
				writeAndFlush(w, flusher, holder.flush(streamMetadata(rc)))
			}
			return
		}
	}
}

// jsonBodyRefusal is the 400 for a body genaifmt.CheckUniqueKeys refuses, on
// the GenAI and the Anthropic Messages routes alike. Only a repeated key's own
// text is passed on: it names the key's path and never a value. Every other
// refusal gets a fixed message. Built by the gateway's body refusal
// constructor, so a release boundary keeps the message as written.
func jsonBodyRefusal(err error) *models.APIError {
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
