package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// CreateEmbedding handles POST /v1/embeddings.
func (h *Handlers) CreateEmbedding(w http.ResponseWriter, r *http.Request) {
	rc := models.AcquireRequestContext()
	defer rc.Release()

	rc.RequestID = models.GetRequestID(r.Context())
	rc.TraceID = w.Header().Get("x-agentcc-trace-id")
	rc.EndpointType = "embedding"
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

	var req models.EmbeddingRequest
	if err := json.Unmarshal(body, &req); err != nil {
		models.WriteError(w, models.ErrBadRequest("invalid_json", "Invalid JSON in request body: "+err.Error()))
		return
	}
	if req.Model == "" {
		models.WriteError(w, models.ErrBadRequest("missing_model", "model is required"))
		return
	}

	rc.Model = req.Model
	rc.EmbeddingRequest = &req

	rc.Metadata["client_ip"] = h.clientIP(r)
	setAuthMetadataFromRequest(rc, r)

	// Resolve timeout and apply.
	timeout := h.resolveTimeout(rc, r)
	ctx, cancel := context.WithTimeout(r.Context(), timeout)
	defer cancel()
	rc.Metadata["timeout_ms"] = fmt.Sprintf("%d", timeout.Milliseconds())

	// Resolve per-org config.
	h.peekKeyOrgID(rc)
	orgID, orgCfg := h.resolveOrgConfig(rc)
	if orgID != "" {
		rc.Metadata["org_id"] = orgID
	}
	h.applyOrgModelMapOverrides(orgCfg, rc)

	callerModel := rc.Model
	if !h.enforceAccessGroups(w, r, rc) {
		return
	}
	req.Model = rc.Model

	// Resolve provider.
	provider, upstreamModel, err := h.resolveProvider(ctx, rc, req.Model)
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
	} else {
		req.Model = upstreamModel
		if shouldApplyOrgProviderOverride(rc) {
			provider = h.applyOrgProviderOverride(orgID, orgCfg, rc.Provider, provider)
		}
	}
	if !h.enforceQualifiedModelAccess(w, ctx, rc, orgCfg, callerModel) {
		return
	}

	// Type-assert to EmbeddingProvider.
	ep, ok := provider.(providers.EmbeddingProvider)
	if !ok {
		models.WriteError(w, &models.APIError{
			Status:  http.StatusNotImplemented,
			Type:    models.ErrTypeServer,
			Code:    "not_supported",
			Message: fmt.Sprintf("Provider %q does not support embeddings", rc.Provider),
		})
		return
	}

	// The provider forwards the typed request, not this inspection projection.
	var inspectable bool
	rc.SelectedGuardrailRequest, inspectable = embeddingGuardrailRequest(&req)
	if !inspectable {
		rc.GuardrailInputUnsupported = "embedding input is not text; token IDs and unsupported input forms cannot be inspected"
	}
	rc.GuardrailOutputUnsupported = "embedding output is a vector, not inspectable text"
	rc.UserID = req.User

	providerCall := func(ctx context.Context, rc *models.RequestContext) error {
		resp, err := ep.CreateEmbedding(ctx, rc.EmbeddingRequest)
		if err != nil {
			return err
		}
		// The cost plugin reads both from the instance that served: the
		// model it sent upstream, and its price table (see pinPriceTable).
		rc.EmbeddingServedModel = providers.EmbeddingModelName(ep, rc.EmbeddingRequest.Model)
		if n, ok := ep.(interface{ EmbeddingPriceTableName() string }); ok {
			rc.EmbeddingPriceTable = n.EmbeddingPriceTableName()
		}
		pinPriceTable(rc, provider)
		rc.EmbeddingResponse = resp
		return nil
	}

	if err := h.processInputInspection(ctx, rc, "embeddings.create", providerCall); err != nil {
		models.WriteErrorFromError(w, err)
		return
	}

	if rc.EmbeddingResponse == nil {
		models.WriteError(w, models.ErrInternal("no response from provider"))
		return
	}

	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(rc.EmbeddingResponse)
}
