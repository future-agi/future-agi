package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"strconv"

	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/requestview"
)

// Rerank handles POST /v1/rerank. Its one upstream call is recorded as an
// attempt, and the search units the upstream billed are recorded on the
// request (models.RerankSearchUnitsMetadataKey) for the rerank price.
func (h *Handlers) Rerank(w http.ResponseWriter, r *http.Request) {
	rc := models.AcquireRequestContext()
	defer rc.Release()
	defer rc.RunFinalizers()
	defer h.releaseAccountPoolReservation(rc)
	w, finishIdempotency := h.captureIdempotency(w, r, rc)
	defer finishIdempotency()
	w = saysCharge(w, rc)

	rc.RequestID = models.GetRequestID(r.Context())
	rc.TraceID = w.Header().Get("x-agentcc-trace-id")
	rc.EndpointType = "rerank"
	rc.Metadata["client_ip"] = middleware.ClientIP(r)
	rc.RequestHeaders = cloneRequestHeaders(r)
	body, err := takeBody(r, h.maxBodySize)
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

	var req models.RerankRequest
	if err := json.Unmarshal(body, &req); err != nil {
		models.WriteError(w, models.ErrBadRequest("invalid_json", "Invalid JSON in request body: "+models.DescribeJSONError(err)))
		return
	}
	if req.Model == "" {
		models.WriteError(w, models.ErrBadRequest("missing_model", "model is required"))
		return
	}
	if req.Query == "" {
		models.WriteError(w, models.ErrBadRequest("missing_query", "query is required"))
		return
	}
	if len(req.Documents) == 0 {
		models.WriteError(w, models.ErrBadRequest("missing_documents", "documents is required and must not be empty"))
		return
	}

	rc.Model = req.Model
	rc.RerankRequest = &req
	// The checks on the request read its text (rc.PassThrough, in the chat
	// shape), and a check's rewrite of it goes into the query and the documents, which the provider
	// gets; X-Guardrail-Policy applies here as on chat.
	rc.PassThrough = requestview.Rerank(&req)

	setAuthMetadataFromRequest(rc, r)
	applyCallerMetadata(rc, r, nil)
	readGuardrailPolicyHeader(rc, r)
	// The billed search units are the upstream's to report.
	delete(rc.Metadata, models.RerankSearchUnitsMetadataKey)

	// Resolve timeout and apply.
	timeout := h.resolveTimeout(rc, r)
	ctx, cancel := context.WithTimeout(r.Context(), timeout)
	defer cancel()
	rc.Metadata["timeout_ms"] = fmt.Sprintf("%d", timeout.Milliseconds())

	// Peek key org_id before resolving org config.
	if !middleware.ApplyInternalServiceIdentity(r.Context(), rc) {
		h.peekKeyOrgID(rc)
	}
	if apiErr := h.admitBundleNonChatEndpoint(r, rc, rc.EndpointType); apiErr != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, apiErr))
		return
	}

	// Resolve per-org config.
	orgID, orgCfg := h.resolveOrgConfig(rc)
	if orgID != "" {
		rc.Metadata["org_id"] = orgID
	}
	// Agent, run and step come only from the typed agent context, which
	// needs the org config for its framework aliases.
	if apiErr := h.parseAgentContext(rc, r, nil); apiErr != nil {
		models.WriteError(w, apiErr)
		return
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

	// Type-assert to RerankProvider.
	rp, ok := provider.(providers.RerankProvider)
	if !ok {
		models.WriteError(w, &models.APIError{
			Status:  http.StatusNotImplemented,
			Type:    models.ErrTypeServer,
			Code:    "not_supported",
			Message: fmt.Sprintf("Provider %q does not support reranking", publicProviderLabel(rc, rc.Provider)),
		})
		return
	}
	if refusal := h.callCapGate(ctx, r, rc, body, orgCfg); refusal != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, refusal))
		return
	}

	providerCall := func(ctx context.Context, rc *models.RequestContext) error {
		var selected []providers.Provider
		if prov, ok := rp.(providers.Provider); ok {
			selected = append(selected, prov)
		}
		attemptCtx, finish := h.beginAttempt(ctx, rc, models.AttemptPrimary, "", rc.Provider, rc.RerankRequest.Model, credentialType(rc), selected...)
		var sent dispatchTrace
		resp, err := rp.Rerank(sent.trace(attemptCtx), rc.RerankRequest)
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
		finish(resp, resp.Usage, nil)
		if units := resp.SearchUnits(); units > 0 {
			rc.Metadata[models.RerankSearchUnitsMetadataKey] = strconv.Itoa(units)
		}
		recordServedBy(rc, provider)
		rc.RerankResponse = resp
		if credentialType(rc) == models.CredentialManaged {
			card := rc.Billing.ReservePrice
			if card != nil && !card.ExplicitFree && card.Request == 0 && card.Prompt > 0 && !resp.HasReportedCost() && resp.InputTokens() == 0 {
				markDispatchedWithoutUsage(rc, latestAttemptID(rc))
				rc.SetMetadata(usageUnreadableMetadataKey, creditsplugin.UsageDispatchedWithoutUsage)
			}
		}
		return nil
	}

	if err := h.engine.Process(ctx, rc, providerCall); err != nil {
		models.WriteErrorFromError(w, providerFailure(rc, err))
		return
	}

	if rc.RerankResponse == nil {
		models.WriteError(w, models.ErrInternal("no response from provider"))
		return
	}

	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	writeAnswer(ctx, w, rc.RerankResponse)
}
