package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/requestview"
)

// Search handles POST /v1/search.
func (h *Handlers) Search(w http.ResponseWriter, r *http.Request) {
	rc := models.AcquireRequestContext()
	defer rc.Release()

	rc.RequestID = models.GetRequestID(r.Context())
	rc.TraceID = w.Header().Get("x-agentcc-trace-id")
	rc.EndpointType = "search"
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

	var req models.SearchRequest
	if err := json.Unmarshal(body, &req); err != nil {
		models.WriteError(w, models.ErrBadRequest("invalid_json", "Invalid JSON in request body: "+models.DescribeJSONError(err)))
		return
	}

	if apiErr := req.Validate(); apiErr != nil {
		models.WriteError(w, apiErr)
		return
	}

	// Apply defaults.
	if req.MaxResults == 0 {
		req.MaxResults = 5
	}
	if req.MaxTokensPerPage == 0 {
		req.MaxTokensPerPage = 1024
	}

	// NOTE: do not overload rc.Model with req.SearchProvider — that would
	// trigger model-ACL in the auth plugin (403 on every search) and confuse
	// cost/RBAC/metrics plugins. The search provider is already carried
	// explicitly in rc.SearchRequest and passed to resolveProvider() below.
	rc.SearchRequest = &req
	// The checks on the request read its text (rc.PassThrough, in the chat
	// shape), and a check's rewrite of it goes into the query, which the provider
	// gets; X-Guardrail-Policy applies here as on chat.
	rc.PassThrough = requestview.Search(&req)

	setAuthMetadataFromRequest(rc, r)
	applyCallerMetadata(rc, r, nil)
	readGuardrailPolicyHeader(rc, r)

	// Resolve timeout.
	timeout := h.resolveTimeout(rc, r)
	ctx, cancel := context.WithTimeout(r.Context(), timeout)
	defer cancel()

	// Peek key org_id before resolving org config.
	h.peekKeyOrgID(rc)

	// Resolve per-org config.
	orgID, orgCfg := h.resolveOrgConfig(rc)
	if orgID != "" {
		rc.Metadata["org_id"] = orgID
	}
	h.applyOrgModelMapOverrides(orgCfg, rc)
	if refusal := h.stoppedRunRefusal(ctx, r, rc, body, orgCfg); refusal != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, refusal))
		return
	}

	// Resolve provider using search_provider as the provider key.
	provider, _, err := h.resolveProvider(ctx, rc, orgCfg, req.SearchProvider)
	if err != nil {
		if orgCfg != nil && orgID != "" && h.orgProviderCache != nil {
			if orgP, providerID, _ := h.resolveOrgProvider(rc, orgID, orgCfg, req.SearchProvider); orgP != nil {
				provider = orgP
				rc.Provider = providerID
				rc.Metadata["org_provider"] = "true"
				err = nil
			}
		}
		if err != nil {
			models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, err))
			return
		}
	} else if shouldApplyOrgProviderOverride(rc) {
		provider = h.overrideWithOrgKey(rc, orgID, orgCfg, provider)
	}
	if apiErr := h.keyProviderACL(rc); apiErr != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, apiErr))
		return
	}
	if apiErr := h.orgPolicyRefusal(rc, orgCfg, rc.Provider, req.SearchProvider, provider); apiErr != nil {
		models.WriteErrorFromError(w, h.routeRefusal(ctx, rc, apiErr))
		return
	}

	// Type-assert to SearchProvider.
	sp, ok := provider.(providers.SearchProvider)
	if !ok {
		models.WriteError(w, &models.APIError{
			Status:  http.StatusNotImplemented,
			Type:    models.ErrTypeServer,
			Code:    "not_supported",
			Message: fmt.Sprintf("Provider %q does not support search", rc.Provider),
		})
		return
	}

	providerCall := func(ctx context.Context, rc *models.RequestContext) error {
		resp, err := sp.Search(ctx, rc.SearchRequest)
		if err != nil {
			return err
		}
		rc.SearchResponse = resp
		return nil
	}

	if err := h.engine.Process(ctx, rc, providerCall); err != nil {
		models.WriteErrorFromError(w, providerFailure(rc, err))
		return
	}

	if rc.SearchResponse == nil {
		models.WriteError(w, models.ErrInternal("no response from search provider"))
		return
	}

	h.setAgentccHeaders(w, rc)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(rc.SearchResponse)
}
