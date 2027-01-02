package server

import (
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"math"
	"net/http"
	"strconv"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
	"github.com/futureagi/agentcc-gateway/internal/requestview"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

func audioMultipartIdempotencyBody(model, language, prompt, responseFormat string, fileData []byte) []byte {
	sum := sha256.Sum256(fileData)
	b, _ := json.Marshal(struct {
		Model          string `json:"model"`
		Language       string `json:"language,omitempty"`
		Prompt         string `json:"prompt,omitempty"`
		ResponseFormat string `json:"response_format,omitempty"`
		FileSHA256     string `json:"file_sha256"`
	}{
		Model:          model,
		Language:       language,
		Prompt:         prompt,
		ResponseFormat: responseFormat,
		FileSHA256:     hex.EncodeToString(sum[:]),
	})
	return b
}

// sanitizeManagedAudioUsage strips invalid or out-of-range reported cost
// fields from a managed transcription/translation response BEFORE finish()
// records a.Usage so settlement never treats an oversized/negative cost as
// valid reported usage and skips charging the hold.
func sanitizeManagedAudioUsage(rc *models.RequestContext, resp *models.TranscriptionResponse) {
	if credentialType(rc) != models.CredentialManaged || resp == nil || resp.Usage == nil {
		return
	}
	if resp.Usage.Cost != nil {
		c := *resp.Usage.Cost
		if math.IsNaN(c) || math.IsInf(c, 0) || c < 0 || c > costplugin.MaxReportedCostUSD {
			resp.Usage.Cost = nil
			delete(resp.Usage.Extra, "cost")
		}
	}
	if !models.HasValidReportedCostExtra(resp.Usage.Extra, costplugin.MaxReportedCostUSD) {
		delete(resp.Usage.Extra, "cost")
		delete(resp.Usage.Extra, "cost_in_usd_ticks")
	}
}

func managedAudioResponseUnmetered(rc *models.RequestContext, resp *models.TranscriptionResponse) bool {
	if credentialType(rc) != models.CredentialManaged {
		return false
	}
	sanitizeManagedAudioUsage(rc, resp)
	if resp != nil && resp.Usage != nil {
		if resp.Usage.HasReportedCost() && *resp.Usage.Cost <= costplugin.MaxReportedCostUSD {
			return false
		}
		if models.HasValidReportedCostExtra(resp.Usage.Extra, costplugin.MaxReportedCostUSD) {
			return false
		}
	}
	card := rc.Billing.ReservePrice
	if card == nil {
		return false
	}
	if card.ExplicitFree {
		return false
	}
	if card.Audio > 0 {
		return rc.Metadata["audio_seconds"] == ""
	}
	if card.Prompt > 0 && card.Completion > 0 {
		return resp == nil || resp.Usage == nil || resp.Usage.NeedsTokenEstimate()
	}
	if card.Request > 0 {
		return false
	}
	return true
}

// maxSpeechAnswerBytes bounds the audio of one speech answer, as the limit of
// Gemini's audio does.
const maxSpeechAnswerBytes = 50 << 20

// CreateSpeech handles POST /v1/audio/speech.
func (h *Handlers) CreateSpeech(w http.ResponseWriter, r *http.Request) {
	rc := models.AcquireRequestContext()
	defer rc.Release()
	defer rc.RunFinalizers()
	defer h.releaseAccountPoolReservation(rc)
	w, finishIdempotency := h.captureIdempotency(w, r, rc)
	defer finishIdempotency()
	w = saysCharge(w, rc)

	rc.RequestID = models.GetRequestID(r.Context())
	rc.TraceID = w.Header().Get("x-agentcc-trace-id")
	rc.EndpointType = "speech"
	rc.Metadata["client_ip"] = middleware.ClientIP(r)
	rc.RequestHeaders = cloneRequestHeaders(r)
	body, err := io.ReadAll(io.LimitReader(r.Body, h.maxBodySize+1))
	if err != nil {
		models.WriteError(w, bodyReadRefusal(err, "read_error", "Failed to read request body"))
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

	var req models.SpeechRequest
	if err := json.Unmarshal(body, &req); err != nil {
		models.WriteError(w, models.ErrBadRequest("invalid_json", "Invalid JSON in request body: "+models.DescribeJSONError(err)))
		return
	}
	if req.Model == "" {
		models.WriteError(w, models.ErrBadRequest("missing_model", "model is required"))
		return
	}
	if req.Input == "" {
		models.WriteError(w, models.ErrBadRequest("missing_input", "input is required"))
		return
	}
	if req.Voice == "" {
		models.WriteError(w, models.ErrBadRequest("missing_voice", "voice is required"))
		return
	}

	rc.Model = req.Model
	rc.SpeechRequest = &req
	// The checks on the request read its text (rc.PassThrough, in the chat
	// shape), and a check's rewrite of it goes into the input, which the provider
	// gets; X-Guardrail-Policy applies here as on chat.
	rc.PassThrough = requestview.Speech(&req)

	setAuthMetadataFromRequest(rc, r)
	applyCallerMetadata(rc, r, nil)
	readGuardrailPolicyHeader(rc, r)

	// Resolve timeout and apply.
	timeout := h.resolveTimeout(rc, r)
	ctx, cancel := context.WithTimeout(r.Context(), timeout)
	defer cancel()
	rc.Metadata["timeout_ms"] = fmt.Sprintf("%d", timeout.Milliseconds())

	// Resolve per-org config.
	if !middleware.ApplyInternalServiceIdentity(r.Context(), rc) {
		h.peekKeyOrgID(rc)
	}
	if apiErr := h.admitBundleNonChatEndpoint(r, rc, rc.EndpointType); apiErr != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, apiErr))
		return
	}
	orgID, orgCfg := h.resolveOrgConfig(rc)
	if orgID != "" {
		rc.Metadata["org_id"] = orgID
	}
	h.applyOrgModelMapOverrides(orgCfg, rc)
	if apiErr := h.enforceKeyModelACL(ctx, rc); apiErr != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, apiErr))
		return
	}
	req.Model = rc.Model

	callerModel := rc.Model
	if !h.enforceAccessGroups(w, r, rc) {
		return
	}
	req.Model = rc.Model
	if h.idempotencyBegin(w, r, rc, body) {
		return
	}

	// Resolve provider (BYOK-first, then managed fallback when eligible).
	provider, upstreamModel, err := h.resolveNonChatProvider(ctx, rc, orgID, orgCfg, req.Model, true)
	if err != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, err))
		return
	}
	req.Model = upstreamModel
	if !h.enforceQualifiedModelAccess(w, ctx, rc, orgCfg, callerModel) {
		return
	}
	if apiErr := h.admitRoute(rc, orgCfg, req.Model, provider); apiErr != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, apiErr))
		return
	}
	if rc.Metadata["billing_mode"] == billingManaged {
		if v := h.checkManagedModalityEligibility(rc, orgCfg, rc.Provider, req.Model, provider); v != nil {
			models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, v.apiError()))
			return
		}
	}

	// Type-assert to SpeechProvider.
	sp, ok := provider.(providers.SpeechProvider)
	if !ok {
		models.WriteError(w, &models.APIError{
			Status:  http.StatusNotImplemented,
			Type:    models.ErrTypeServer,
			Code:    "not_supported",
			Message: fmt.Sprintf("Provider %q does not support text-to-speech", publicProviderLabel(rc, rc.Provider)),
		})
		return
	}
	if refusal := h.callCapGate(ctx, r, rc, body, orgCfg); refusal != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, refusal))
		return
	}
	if refusal := h.keepOptions(ctx, r, body, provider, models.SpeechCall, &req.Options, &req.LeftOut); refusal != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, refusal))
		return
	}

	h.selectSpeech(r, rc, &req)
	rc.GuardrailOutputUnsupported = "HTTP speech output is binary audio, not inspectable text"

	var audioData []byte
	var contentType string
	providerCall := func(ctx context.Context, rc *models.RequestContext) error {
		attemptCtx, finish := h.beginAttempt(ctx, rc, models.AttemptPrimary, "", rc.Provider, rc.SpeechRequest.Model, credentialType(rc), provider)
		var sent dispatchTrace
		audioStream, ct, characters, err := createSpeech(sent.trace(attemptCtx), rc, provider, sp)
		if err != nil {
			unanswered := credentialType(rc) == models.CredentialManaged && sent.isNonChatUnanswered(attemptCtx, err)
			finish(nil, nil, err)
			if unanswered {
				markDispatchedWithoutUsage(rc, latestAttemptID(rc))
			}
			return err
		}
		defer audioStream.Close()

		data, err := answer.ReadSound(ctx, audioStream, maxSpeechAnswerBytes+1)
		if err == nil && len(data) > maxSpeechAnswerBytes {
			err = answer.ErrTooLarge
		}
		if err != nil {
			var readAPI *models.APIError
			switch {
			case errors.Is(err, answer.ErrTooLarge):
				readAPI = common.ReadError(err, http.StatusBadGateway, "speech response")
			case errors.Is(err, context.Canceled):
				readAPI = models.ErrInternal("speech response read canceled")
			case common.ReadTimedOut(err):
				readAPI = models.ErrGatewayTimeout("speech response read timed out")
				readAPI.WaitedForMemory = answer.HasWaited(err)
			default:
				readAPI = models.ErrUpstreamProvider(http.StatusBadGateway, "failed to read speech response")
			}
			// Upstream already accepted and began streaming synthesized audio:
			// settle exact characters on managed credits rather than voiding.
			if credentialType(rc) == models.CredentialManaged {
				rc.ResolvedModel = rc.SpeechRequest.Model
				rc.SetMetadata("input_characters", strconv.Itoa(characters))
			}
			finish(nil, nil, readAPI)
			if credentialType(rc) == models.CredentialManaged {
				markDispatchedWithoutUsage(rc, latestAttemptID(rc))
			}
			return readAPI
		}

		finish(data, nil, nil)
		recordServedBy(rc, provider)
		audioData = data
		contentType = ct
		// The model sent, not rc.Model: a route may have replaced the
		// requested one, and this is the model the request is reported,
		// logged and priced (implicitAttempt) on.
		rc.ResolvedModel = rc.SpeechRequest.Model
		rc.SetMetadata("input_characters", strconv.Itoa(characters))
		rc.SetMetadata("response_content_type", ct)
		rc.SetMetadata("response_size_bytes", strconv.Itoa(len(data)))
		return nil
	}

	if err := h.processInputInspection(ctx, rc, "audio.speech", providerCall); err != nil {
		models.WriteErrorFromError(w, providerFailure(rc, err))
		return
	}

	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", contentType)
	w.WriteHeader(http.StatusOK)
	sendAnswer(ctx, w, audioData)
}

// CreateTranslation handles POST /v1/audio/translations.
// Translates audio in any language to English text.
func (h *Handlers) CreateTranslation(w http.ResponseWriter, r *http.Request) {
	rc := models.AcquireRequestContext()
	defer rc.Release()
	defer rc.RunFinalizers()
	defer h.releaseAccountPoolReservation(rc)
	w, finishIdempotency := h.captureIdempotency(w, r, rc)
	defer finishIdempotency()
	w = saysCharge(w, rc)

	rc.RequestID = models.GetRequestID(r.Context())
	rc.TraceID = w.Header().Get("x-agentcc-trace-id")
	rc.EndpointType = "translation"
	rc.Metadata["client_ip"] = middleware.ClientIP(r)
	rc.RequestHeaders = cloneRequestHeaders(r)
	const maxAudioSize = 25 << 20
	if err := r.ParseMultipartForm(maxAudioSize); err != nil {
		models.WriteError(w, bodyReadRefusal(err, "invalid_form", "Failed to parse multipart form: "+err.Error()))
		return
	}

	file, header, err := r.FormFile("file")
	if err != nil {
		models.WriteError(w, models.ErrBadRequest("missing_file", "file is required"))
		return
	}
	defer file.Close()

	fileData, err := io.ReadAll(io.LimitReader(file, maxAudioSize+1))
	if err != nil {
		models.WriteError(w, models.ErrBadRequest("read_error", "Failed to read audio file"))
		return
	}
	if int64(len(fileData)) > maxAudioSize {
		models.WriteError(w, &models.APIError{
			Status:  http.StatusRequestEntityTooLarge,
			Type:    models.ErrTypeInvalidRequest,
			Code:    "file_too_large",
			Message: "Audio file exceeds maximum size of 25MB",
		})
		return
	}

	model := r.FormValue("model")
	if model == "" {
		models.WriteError(w, models.ErrBadRequest("missing_model", "model is required"))
		return
	}

	temperature, err := formTemperature(r)
	if err != nil {
		models.WriteError(w, models.ErrBadRequest("invalid_temperature", "temperature must be a number"))
		return
	}

	req := models.TranslationRequest{
		Model:          model,
		FileData:       fileData,
		FileName:       header.Filename,
		Prompt:         r.FormValue("prompt"),
		ResponseFormat: r.FormValue("response_format"),
		Temperature:    temperature,
	}

	rc.Model = req.Model
	rc.TranslationReq = &req
	// The checks on the request read the prompt (rc.PassThrough); the audio
	// file is not text they can read, so a check that would block or
	// rewrite the request refuses it before the provider (request_unavailable).
	// X-Guardrail-Policy applies here as on chat.
	rc.PassThrough = requestview.Translation(&req)

	setAuthMetadataFromRequest(rc, r)
	applyCallerMetadata(rc, r, nil)
	readGuardrailPolicyHeader(rc, r)

	// Resolve timeout and apply.
	timeout := h.resolveTimeout(rc, r)
	ctx, cancel := context.WithTimeout(r.Context(), timeout)
	defer cancel()
	rc.Metadata["timeout_ms"] = fmt.Sprintf("%d", timeout.Milliseconds())

	// Resolve per-org config.
	if !middleware.ApplyInternalServiceIdentity(r.Context(), rc) {
		h.peekKeyOrgID(rc)
	}
	if apiErr := h.admitBundleNonChatEndpoint(r, rc, rc.EndpointType); apiErr != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, apiErr))
		return
	}
	orgID, orgCfg := h.resolveOrgConfig(rc)
	if orgID != "" {
		rc.Metadata["org_id"] = orgID
	}
	h.applyOrgRoutingOverrides(orgCfg, rc)
	h.applyOrgModelMapOverrides(orgCfg, rc)
	if apiErr := h.enforceKeyModelACL(ctx, rc); apiErr != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, apiErr))
		return
	}
	req.Model = rc.Model

	callerModel := rc.Model
	if !h.enforceAccessGroups(w, r, rc) {
		return
	}
	req.Model = rc.Model
	if h.idempotencyBegin(w, r, rc, audioMultipartIdempotencyBody(req.Model, "", req.Prompt, req.ResponseFormat, req.FileData)) {
		return
	}

	// Resolve provider (BYOK-first, then managed fallback when eligible).
	provider, upstreamModel, err := h.resolveNonChatProvider(ctx, rc, orgID, orgCfg, req.Model, true)
	if err != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, err))
		return
	}
	req.Model = upstreamModel
	if !h.enforceQualifiedModelAccess(w, ctx, rc, orgCfg, callerModel) {
		return
	}
	if apiErr := h.admitRoute(rc, orgCfg, req.Model, provider); apiErr != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, apiErr))
		return
	}
	if rc.Metadata["billing_mode"] == billingManaged {
		if v := h.checkManagedModalityEligibility(rc, orgCfg, rc.Provider, req.Model, provider); v != nil {
			models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, v.apiError()))
			return
		}
	}

	// Type-assert to TranslationProvider.
	tp, ok := provider.(providers.TranslationProvider)
	if !ok {
		if rc.FallbackModel != "" && rc.FallbackRefusal != nil {
			slog.Warn("fallback provider does not support audio translation",
				"provider", rc.Provider,
				"fallback_model", rc.FallbackModel,
				"request_id", rc.RequestID,
			)
			models.WriteErrorFromError(w, rc.FallbackRefusal)
			return
		}
		models.WriteError(w, &models.APIError{
			Status:  http.StatusNotImplemented,
			Type:    models.ErrTypeServer,
			Code:    "not_supported",
			Message: fmt.Sprintf("Provider %q does not support audio translation", publicProviderLabel(rc, rc.Provider)),
		})
		return
	}
	if refusal := h.callCapGate(ctx, r, rc, nil, orgCfg); refusal != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, refusal))
		return
	}

	providerCall := func(ctx context.Context, rc *models.RequestContext) error {
		attemptCtx, finish := h.beginAttempt(ctx, rc, models.AttemptPrimary, "", rc.Provider, rc.TranslationReq.Model, credentialType(rc), provider)
		var sent dispatchTrace
		resp, err := tp.CreateTranslation(sent.trace(attemptCtx), rc.TranslationReq)
		if err == nil && resp == nil {
			err = models.ErrInternal("no response from provider")
		}
		if err != nil {
			unanswered := credentialType(rc) == models.CredentialManaged && sent.isNonChatUnanswered(attemptCtx, err)
			finish(nil, nil, err)
			if unanswered {
				markDispatchedWithoutUsage(rc, latestAttemptID(rc))
			}
			return err
		}
		sanitizeManagedAudioUsage(rc, resp)
		finish(resp, resp.Usage, nil)
		recordServedBy(rc, provider)
		rc.TranslationResp = resp
		rc.ResolvedModel = rc.TranslationReq.Model // the model sent (see CreateSpeech)
		setAudioSecondsMetadata(rc, resp.AudioSeconds, rc.TranslationReq.FileData)
		if managedAudioResponseUnmetered(rc, resp) {
			markDispatchedWithoutUsage(rc, latestAttemptID(rc))
			rc.SetMetadata(usageUnreadableMetadataKey, creditsplugin.UsageDispatchedWithoutUsage)
		}
		return nil
	}

	if err := h.engine.Process(ctx, rc, providerCall); err != nil {
		models.WriteErrorFromError(w, providerFailure(rc, err))
		return
	}

	if rc.TranslationResp == nil {
		models.WriteError(w, models.ErrInternal("no response from provider"))
		return
	}

	h.writeTranscript(ctx, w, rc, rc.TranslationResp)
}

// CreateTranscription handles POST /v1/audio/transcriptions.
func (h *Handlers) CreateTranscription(w http.ResponseWriter, r *http.Request) {
	rc := models.AcquireRequestContext()
	defer rc.Release()
	defer rc.RunFinalizers()
	defer h.releaseAccountPoolReservation(rc)
	w, finishIdempotency := h.captureIdempotency(w, r, rc)
	defer finishIdempotency()
	w = saysCharge(w, rc)

	rc.RequestID = models.GetRequestID(r.Context())
	rc.TraceID = w.Header().Get("x-agentcc-trace-id")
	rc.EndpointType = "transcription"
	rc.Metadata["client_ip"] = middleware.ClientIP(r)
	rc.RequestHeaders = cloneRequestHeaders(r)
	const maxAudioSize = 25 << 20
	if err := r.ParseMultipartForm(maxAudioSize); err != nil {
		models.WriteError(w, bodyReadRefusal(err, "invalid_form", "Failed to parse multipart form: "+err.Error()))
		return
	}

	file, header, err := r.FormFile("file")
	if err != nil {
		models.WriteError(w, models.ErrBadRequest("missing_file", "file is required"))
		return
	}
	defer file.Close()

	fileData, err := io.ReadAll(io.LimitReader(file, maxAudioSize+1))
	if err != nil {
		models.WriteError(w, models.ErrBadRequest("read_error", "Failed to read audio file"))
		return
	}
	if int64(len(fileData)) > maxAudioSize {
		models.WriteError(w, &models.APIError{
			Status:  http.StatusRequestEntityTooLarge,
			Type:    models.ErrTypeInvalidRequest,
			Code:    "file_too_large",
			Message: "Audio file exceeds maximum size of 25MB",
		})
		return
	}

	model := r.FormValue("model")
	if model == "" {
		models.WriteError(w, models.ErrBadRequest("missing_model", "model is required"))
		return
	}

	temperature, err := formTemperature(r)
	if err != nil {
		models.WriteError(w, models.ErrBadRequest("invalid_temperature", "temperature must be a number"))
		return
	}

	req := models.TranscriptionRequest{
		Model:                  model,
		FileData:               fileData,
		FileName:               header.Filename,
		Language:               r.FormValue("language"),
		Prompt:                 r.FormValue("prompt"),
		ResponseFormat:         r.FormValue("response_format"),
		Temperature:            temperature,
		TimestampGranularities: r.MultipartForm.Value["timestamp_granularities[]"],
	}
	req.Options, req.Stream, req.LeftOut = transcriptionOptions(r)

	rc.Model = req.Model
	rc.TranscriptionReq = &req
	// The checks on the request read the prompt (rc.PassThrough); the audio
	// file is not text they can read, so a check that would block or
	// rewrite the request refuses it before the provider (request_unavailable).
	// X-Guardrail-Policy applies here as on chat.
	rc.PassThrough = requestview.Transcription(&req)

	setAuthMetadataFromRequest(rc, r)
	applyCallerMetadata(rc, r, nil)
	readGuardrailPolicyHeader(rc, r)

	// Resolve timeout and apply.
	timeout := h.resolveTimeout(rc, r)
	ctx, cancel := context.WithTimeout(r.Context(), timeout)
	defer cancel()
	rc.Metadata["timeout_ms"] = fmt.Sprintf("%d", timeout.Milliseconds())

	// Resolve per-org config.
	if !middleware.ApplyInternalServiceIdentity(r.Context(), rc) {
		h.peekKeyOrgID(rc)
	}
	if apiErr := h.admitBundleNonChatEndpoint(r, rc, rc.EndpointType); apiErr != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, apiErr))
		return
	}
	orgID, orgCfg := h.resolveOrgConfig(rc)
	if orgID != "" {
		rc.Metadata["org_id"] = orgID
	}
	h.applyOrgRoutingOverrides(orgCfg, rc)
	h.applyOrgModelMapOverrides(orgCfg, rc)
	if apiErr := h.enforceKeyModelACL(ctx, rc); apiErr != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, apiErr))
		return
	}
	req.Model = rc.Model

	callerModel := rc.Model
	if !h.enforceAccessGroups(w, r, rc) {
		return
	}
	req.Model = rc.Model
	if h.idempotencyBegin(w, r, rc, audioMultipartIdempotencyBody(req.Model, req.Language, req.Prompt, req.ResponseFormat, req.FileData)) {
		return
	}

	// Resolve provider (BYOK-first, then managed fallback when eligible).
	provider, upstreamModel, err := h.resolveNonChatProvider(ctx, rc, orgID, orgCfg, req.Model, true)
	if err != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, err))
		return
	}
	req.Model = upstreamModel
	if !h.enforceQualifiedModelAccess(w, ctx, rc, orgCfg, callerModel) {
		return
	}
	if apiErr := h.admitRoute(rc, orgCfg, req.Model, provider); apiErr != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, apiErr))
		return
	}
	if rc.Metadata["billing_mode"] == billingManaged {
		if v := h.checkManagedModalityEligibility(rc, orgCfg, rc.Provider, req.Model, provider); v != nil {
			models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, v.apiError()))
			return
		}
	}

	// Type-assert to TranscriptionProvider.
	tp, ok := provider.(providers.TranscriptionProvider)
	if !ok {
		if rc.FallbackModel != "" && rc.FallbackRefusal != nil {
			slog.Warn("fallback provider does not support transcription",
				"provider", rc.Provider,
				"fallback_model", rc.FallbackModel,
				"request_id", rc.RequestID,
			)
			models.WriteErrorFromError(w, rc.FallbackRefusal)
			return
		}
		models.WriteError(w, &models.APIError{
			Status:  http.StatusNotImplemented,
			Type:    models.ErrTypeServer,
			Code:    "not_supported",
			Message: fmt.Sprintf("Provider %q does not support transcription", publicProviderLabel(rc, rc.Provider)),
		})
		return
	}
	if refusal := h.callCapGate(ctx, r, rc, nil, orgCfg); refusal != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, refusal))
		return
	}
	req.Options = formOptionsFor(provider, req.Options, &req.LeftOut)
	var left []string // of what the caller asked for

	providerCall := func(ctx context.Context, rc *models.RequestContext) error {
		asked := rc.TranscriptionReq
		attemptCtx, finish := h.beginAttempt(ctx, rc, models.AttemptPrimary, "", rc.Provider, asked.Model, credentialType(rc), provider)
		var traced dispatchTrace
		resp, notSent, err := sendWithOptions(rc, provider, models.TranscriptionCall, asked.Options.Names(), asked.LeftOut, func(names []string) (*models.TranscriptionResponse, error) {
			sent := *asked
			sent.Options = asked.Options.Only(names)
			return tp.CreateTranscription(traced.trace(attemptCtx), &sent)
		})
		if err == nil && resp == nil {
			err = models.ErrInternal("no response from provider")
		}
		if err != nil {
			unanswered := credentialType(rc) == models.CredentialManaged && traced.isNonChatUnanswered(attemptCtx, err)
			finish(nil, nil, err)
			if unanswered {
				markDispatchedWithoutUsage(rc, latestAttemptID(rc))
			}
			return err
		}
		sanitizeManagedAudioUsage(rc, resp)
		finish(resp, resp.Usage, nil)
		recordServedBy(rc, provider)
		rc.TranscriptionResp, left = resp, notSent
		rc.ResolvedModel = rc.TranscriptionReq.Model // the model sent (see CreateSpeech)
		setAudioSecondsMetadata(rc, resp.AudioSeconds, rc.TranscriptionReq.FileData)
		if managedAudioResponseUnmetered(rc, resp) {
			markDispatchedWithoutUsage(rc, latestAttemptID(rc))
			rc.SetMetadata(usageUnreadableMetadataKey, creditsplugin.UsageDispatchedWithoutUsage)
		}
		return nil
	}

	if err := h.engine.Process(ctx, rc, providerCall); err != nil {
		models.WriteErrorFromError(w, providerFailure(rc, err))
		return
	}

	if rc.TranscriptionResp == nil {
		models.WriteError(w, models.ErrInternal("no response from provider"))
		return
	}

	if rc.TranscriptionReq.Stream {
		if events := transcriptEvents(rc.TranscriptionReq, rc.TranscriptionResp); events != nil {
			h.setAgentccHeaders(w, rc)
			writeMediaEvents(w, events)
			return
		}
		nameLeftOut(rc, append(left, "stream"))
	}
	h.writeTranscript(ctx, w, rc, rc.TranscriptionResp)
}

// recordAudioSeconds records the upload's length, which the cost plugin
// prices a transcription or translation on, when the gateway can read it (a
// WAV), and otherwise clears audio_seconds, so an upload the gateway did not
// measure is never priced on a number someone else put there; it stays
// unpriced, as any unmeasurable upload is. A caller cannot set the key
// (isBlockedMetadataKey); this holds even if a value got there another way.
func recordAudioSeconds(rc *models.RequestContext, upload []byte) {
	if secs, ok := wavDurationSeconds(upload); ok {
		rc.SetMetadata("audio_seconds", formatAudioSeconds(secs))
		return
	}
	rc.DeleteMetadata("audio_seconds")
}

// formTemperature reads the optional multipart temperature field.
func formTemperature(r *http.Request) (*float64, error) {
	raw := r.FormValue("temperature")
	if raw == "" {
		return nil, nil
	}
	temperature, err := strconv.ParseFloat(raw, 64)
	if err != nil {
		return nil, err
	}
	return &temperature, nil
}

// writeTranscript returns the upstream transcription body as received, so
// verbose_json keeps its segments and text, srt and vtt keep their format.
func (h *Handlers) writeTranscript(ctx context.Context, w http.ResponseWriter, rc *models.RequestContext, resp *models.TranscriptionResponse) {
	contentType := resp.ContentType
	if contentType == "" {
		contentType = "application/json"
	}
	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", contentType)
	w.WriteHeader(http.StatusOK)
	sendAnswer(ctx, w, resp.Body)
}

func setAudioSecondsMetadata(rc *models.RequestContext, providerSeconds float64, fileData []byte) {
	if providerSeconds > 0 && !math.IsInf(providerSeconds, 0) {
		rc.SetMetadata("audio_seconds", formatAudioSeconds(providerSeconds))
	} else if secs, ok := wavDurationSeconds(fileData); ok {
		rc.SetMetadata("audio_seconds", formatAudioSeconds(secs))
	} else {
		rc.DeleteMetadata("audio_seconds")
	}
}

func formatAudioSeconds(seconds float64) string {
	return strconv.FormatFloat(seconds, 'f', 6, 64)
}

func wavDurationSeconds(data []byte) (float64, bool) {
	return models.WAVDurationSeconds(data)
}

// createSpeech makes the speech call of rc on provider, with its options (sendWithOptions).
func createSpeech(ctx context.Context, rc *models.RequestContext, provider providers.Provider, sp providers.SpeechProvider) (sound io.ReadCloser, contentType string, characters int, err error) {
	rc.EndSelectedGuardrailRequest()
	asked := rc.SpeechRequest
	sound, _, err = sendWithOptions(rc, provider, models.SpeechCall, asked.Options.Names(), asked.LeftOut, func(names []string) (io.ReadCloser, error) {
		sent := *asked
		sent.Options = asked.Options.Only(names)
		characters = sent.Characters() // the last call is the one that is answered
		var audio io.ReadCloser
		var err error
		audio, contentType, err = sp.CreateSpeech(ctx, &sent)
		return audio, err
	})
	return sound, contentType, characters, err
}

// StreamSpeech handles POST /v1/audio/speech/stream.
// Returns TTS audio as base64-encoded SSE chunks.
func (h *Handlers) StreamSpeech(w http.ResponseWriter, r *http.Request) {
	rc := models.AcquireRequestContext()
	defer rc.Release()
	defer rc.RunFinalizers()
	defer h.releaseAccountPoolReservation(rc)
	w, finishIdempotency := h.captureIdempotency(w, r, rc)
	defer finishIdempotency()
	w = saysCharge(w, rc)

	rc.RequestID = models.GetRequestID(r.Context())
	rc.TraceID = w.Header().Get("x-agentcc-trace-id")
	rc.EndpointType = "speech_stream"
	rc.Metadata["client_ip"] = middleware.ClientIP(r)
	rc.RequestHeaders = cloneRequestHeaders(r)
	body, err := io.ReadAll(io.LimitReader(r.Body, h.maxBodySize+1))
	if err != nil {
		models.WriteError(w, bodyReadRefusal(err, "read_error", "Failed to read request body"))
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

	var req models.SpeechRequest
	if err := json.Unmarshal(body, &req); err != nil {
		models.WriteError(w, models.ErrBadRequest("invalid_json", "Invalid JSON in request body: "+models.DescribeJSONError(err)))
		return
	}
	if req.Model == "" {
		models.WriteError(w, models.ErrBadRequest("missing_model", "model is required"))
		return
	}
	if req.Input == "" {
		models.WriteError(w, models.ErrBadRequest("missing_input", "input is required"))
		return
	}
	if req.Voice == "" {
		models.WriteError(w, models.ErrBadRequest("missing_voice", "voice is required"))
		return
	}

	rc.Model = req.Model
	rc.SpeechRequest = &req
	// The checks on the request read its text (rc.PassThrough, in the chat
	// shape), and a check's rewrite of it goes into the input, which the provider
	// gets; X-Guardrail-Policy applies here as on chat.
	rc.PassThrough = requestview.Speech(&req)

	setAuthMetadataFromRequest(rc, r)
	applyCallerMetadata(rc, r, nil)
	readGuardrailPolicyHeader(rc, r)

	// Resolve timeout and apply.
	timeout := h.resolveTimeout(rc, r)
	ctx, cancel := withRequestTimeout(r.Context(), r, timeout, true)
	defer cancel()
	rc.Metadata["timeout_ms"] = fmt.Sprintf("%d", timeout.Milliseconds())

	// Resolve per-org config.
	if !middleware.ApplyInternalServiceIdentity(r.Context(), rc) {
		h.peekKeyOrgID(rc)
	}
	if apiErr := h.admitBundleNonChatEndpoint(r, rc, rc.EndpointType); apiErr != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, apiErr))
		return
	}
	orgID, orgCfg := h.resolveOrgConfig(rc)
	if orgID != "" {
		rc.Metadata["org_id"] = orgID
	}
	h.applyOrgModelMapOverrides(orgCfg, rc)
	if apiErr := h.enforceKeyModelACL(ctx, rc); apiErr != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, apiErr))
		return
	}
	req.Model = rc.Model

	callerModel := rc.Model
	if !h.enforceAccessGroups(w, r, rc) {
		return
	}
	req.Model = rc.Model
	if h.idempotencyBegin(w, r, rc, body) {
		return
	}

	// Resolve provider (BYOK-first, then managed fallback when eligible).
	provider, upstreamModel, err := h.resolveNonChatProvider(ctx, rc, orgID, orgCfg, req.Model, true)
	if err != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, err))
		return
	}
	req.Model = upstreamModel
	if !h.enforceQualifiedModelAccess(w, ctx, rc, orgCfg, callerModel) {
		return
	}
	if apiErr := h.admitRoute(rc, orgCfg, req.Model, provider); apiErr != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, apiErr))
		return
	}
	if rc.Metadata["billing_mode"] == billingManaged {
		if v := h.checkManagedModalityEligibility(rc, orgCfg, rc.Provider, req.Model, provider); v != nil {
			models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, v.apiError()))
			return
		}
	}

	// Type-assert to SpeechProvider.
	sp, ok := provider.(providers.SpeechProvider)
	if !ok {
		models.WriteError(w, &models.APIError{
			Status:  http.StatusNotImplemented,
			Type:    models.ErrTypeServer,
			Code:    "not_supported",
			Message: fmt.Sprintf("Provider %q does not support text-to-speech", publicProviderLabel(rc, rc.Provider)),
		})
		return
	}
	if refusal := h.callCapGate(ctx, r, rc, body, orgCfg); refusal != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, refusal))
		return
	}
	if refusal := h.keepOptions(ctx, r, body, provider, models.SpeechCall, &req.Options, &req.LeftOut); refusal != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, refusal))
		return
	}

	sse := streaming.NewSSEWriter(w, inLine(ctx, rc, nil))
	if sse == nil {
		models.WriteError(w, models.ErrInternal("streaming not supported by server"))
		return
	}
	if _, asked := req.Options["stream_format"]; asked { // this route packs sound, not a provider's events
		delete(req.Options, "stream_format")
		req.LeftOut = append(req.LeftOut, "stream_format")
	}
	h.selectSpeech(r, rc, &req)
	rc.GuardrailOutputUnsupported = "HTTP speech output is binary audio, not inspectable text"

	// Post-plugins run once the stream has ended, when the audio size is known.
	rc.IsStream = true
	var audioStream io.ReadCloser
	var contentType string
	var characters int
	if err := h.processInputInspection(ctx, rc, "audio.speech.stream", func(ctx context.Context, rc *models.RequestContext) error {
		attemptCtx, finish := h.beginAttempt(ctx, rc, models.AttemptPrimary, "", rc.Provider, rc.SpeechRequest.Model, credentialType(rc), provider)
		var traced dispatchTrace
		var callErr error
		audioStream, contentType, characters, callErr = createSpeech(traced.trace(attemptCtx), rc, provider, sp)
		if callErr != nil {
			unanswered := credentialType(rc) == models.CredentialManaged && traced.isNonChatUnanswered(attemptCtx, callErr)
			finish(nil, nil, callErr)
			if unanswered {
				markDispatchedWithoutUsage(rc, latestAttemptID(rc))
			}
			return callErr
		}
		finish(audioStream, nil, nil)
		recordServedBy(rc, provider)
		return nil
	}); err != nil {
		models.WriteErrorFromError(w, err)
		return
	}
	if audioStream == nil {
		// A pre-plugin short-circuited without an error; speech has nothing cached to serve.
		models.WriteError(w, models.ErrInternal("no audio stream from provider"))
		return
	}
	defer audioStream.Close()
	models.StreamStarted(ctx)

	rc.ResolvedModel = rc.SpeechRequest.Model
	rc.SetMetadata("input_characters", strconv.Itoa(characters))
	rc.SetMetadata("response_content_type", contentType)
	h.setAgentccHeaders(w, rc)
	sse.WriteHeaders()

	sent := 0
	finalize := func(detach bool) {
		rc.SetMetadata("response_size_bytes", strconv.Itoa(sent))
		pluginCtx := ctx
		if detach {
			pluginCtx = context.Background()
		}
		h.engine.RunPostPlugins(pluginCtx, rc)
	}

	buf := make([]byte, 16*1024)
	index := 0
	for {
		n, readErr := audioStream.Read(buf)
		if n > 0 {
			data, _ := json.Marshal(models.AudioStreamChunk{
				Index:       index,
				ContentType: contentType,
				Data:        base64.StdEncoding.EncodeToString(buf[:n]),
			})
			if writeErr := sse.WriteRaw(data); writeErr != nil {
				// Client gone, audio still synthesized — detach from its context.
				finalize(true)
				return
			}
			sent += n
			index++
		}
		if readErr == io.EOF {
			break
		}
		if readErr != nil {
			if ctx.Err() != nil {
				// The client left, or the request reached its deadline; only
				// the second has anyone to tell (streamDeadlineError).
				if apiErr := streamDeadlineError(ctx, ctx, rc); apiErr != nil {
					rc.AddError(apiErr)
					sse.WriteError(apiErr)
				}
				finalize(true)
				return
			}
			// Headers are already sent, so a cut-off clip is reported in-band
			// instead of being closed out as complete, and recorded as the
			// upstream failure it is (502, or 504 for a provider that went
			// silent), not the read error's 200. The client gets a fixed
			// message; the read error can name the URL the provider was
			// called with, so only the operator log keeps it, with its
			// credentials removed.
			slog.Warn("error reading audio stream", "request_id", rc.RequestID, "error", rc.LoggedError(readErr))
			apiErr := common.ReadError(readErr, 0, "speech stream read")
			if apiErr.Status != http.StatusGatewayTimeout {
				apiErr = models.ErrUpstreamProvider(0, "failed to read speech stream")
			}
			rc.AddError(apiErr)
			sse.WriteError(apiErr)
			finalize(false)
			return
		}
	}

	done, _ := json.Marshal(models.AudioStreamChunk{Index: index, Done: true})
	sse.RelayRaw(done)
	sse.WriteDone()
	finalize(false)
}
