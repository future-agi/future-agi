package server

import (
	"context"
	"fmt"
	"net/http"
	"net/url"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/requestview"
)

// ---------------------------------------------------------------------------
// Helper: resolve VectorStoresProvider
// ---------------------------------------------------------------------------

func (h *Handlers) resolveVectorStoresProvider(ctx context.Context, rc *models.RequestContext) (providers.VectorStoresProvider, error) {
	provider, err := h.resolveOpenAIProvider(ctx, rc)
	if err != nil {
		return nil, err
	}
	_, orgCfg := h.resolveOrgConfig(rc)
	if apiErr := h.admitRoute(rc, orgCfg, rc.Model, provider); apiErr != nil {
		return nil, apiErr
	}

	vsp, ok := provider.(providers.VectorStoresProvider)
	if !ok {
		return nil, &models.APIError{
			Status:  http.StatusNotImplemented,
			Type:    models.ErrTypeServer,
			Code:    "not_supported",
			Message: fmt.Sprintf("Provider %q does not support the Vector Stores API", rc.Provider),
		}
	}
	return vsp, nil
}

// ---------------------------------------------------------------------------
// Helper: proxy a Vector Stores API request
// ---------------------------------------------------------------------------

func (h *Handlers) proxyVectorStores(w http.ResponseWriter, r *http.Request, method, upstreamPath string, body []byte, queryParams url.Values, operation string) {
	h.proxyVectorStoresChecked(w, r, method, upstreamPath, body, queryParams, operation, nil)
}

// proxyVectorStoresChecked is proxyVectorStores for a body whose text the
// model reads (a search's query): view reads it, for the checks on the
// request, before the provider is called. view is nil for a body the checks
// do not read. The request runs the pipeline (runPassedThrough).
func (h *Handlers) proxyVectorStoresChecked(w http.ResponseWriter, r *http.Request, method, upstreamPath string, body []byte, queryParams url.Values, operation string, view func([]byte) *requestview.View) {
	rc := h.setupPassedThroughRC(r, "vector_stores", operation)
	// A delete runs the pipeline (authenticated, rate-limited, logged), but
	// no budget or credit limit refuses it: a key out of budget can still
	// delete the storage it pays to keep.
	rc.Flags.NoSpend = method == http.MethodDelete
	defer rc.Release()

	timeout := h.resolveTimeout(rc, r)
	ctx, cancel := context.WithTimeout(r.Context(), timeout)
	defer cancel()

	vsp, err := h.resolveVectorStoresProvider(ctx, rc)
	if err != nil {
		models.WriteErrorFromError(w, providerFailure(rc, err))
		return
	}
	var checked *requestview.View
	if view != nil {
		checked = view(body)
	}

	var respBody []byte
	var respHeaders http.Header
	statusCode := 0
	err = h.runPassedThrough(ctx, r, rc, body, checked, func(ctx context.Context, send []byte) (int, error) {
		var proxyErr error
		respBody, statusCode, respHeaders, proxyErr = vsp.ProxyVectorStoresRequest(ctx, method, upstreamPath, send, queryParams)
		if proxyErr != nil {
			return 0, proxyErr
		}
		if statusCode == 0 {
			statusCode = http.StatusOK
		}
		return statusCode, nil
	})
	if err != nil {
		// An error quoting a credential goes out with the fixed message (see
		// withheldProviderError), named for its provider as any other.
		models.WriteErrorFromError(w, providerFailure(rc, withheldProviderError(rc, statusCode, err)))
		return
	}
	if failure := withheldNativeFailure(rc, statusCode, respBody); failure != nil {
		h.setAgentccHeaders(w, rc)
		models.WriteError(w, failure)
		return
	}
	if statusCode == 0 {
		models.WriteError(w, errNoPassedThroughAnswer())
		return
	}

	h.setAgentccHeaders(w, rc)
	forwardAssistantsHeaders(w, rc, respHeaders)

	// A failed run, run step or vector store file carries the upstream's
	// last_error: served with its credentials removed, the request's own
	// provider credentials and every registered value included.
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(statusCode)
	w.Write(redactAnswerErrors(respBody, rc.ProviderSecrets()...))
}

// ===========================================================================
// Vector Stores CRUD
// ===========================================================================

// CreateVectorStore handles POST /v1/vector_stores.
func (h *Handlers) CreateVectorStore(w http.ResponseWriter, r *http.Request) {
	body, ok := h.readAssistantsBody(w, r)
	if !ok {
		return
	}
	h.proxyVectorStores(w, r, "POST", "/v1/vector_stores", body, nil, "vector_stores.create")
}

// ListVectorStores handles GET /v1/vector_stores.
func (h *Handlers) ListVectorStores(w http.ResponseWriter, r *http.Request) {
	qp := url.Values{}
	for _, key := range []string{"limit", "order", "after", "before"} {
		if v := r.URL.Query().Get(key); v != "" {
			qp.Set(key, v)
		}
	}
	h.proxyVectorStores(w, r, "GET", "/v1/vector_stores", nil, qp, "vector_stores.list")
}

// GetVectorStore handles GET /v1/vector_stores/{vector_store_id}.
func (h *Handlers) GetVectorStore(w http.ResponseWriter, r *http.Request) {
	vsID := r.URL.Query().Get("vector_store_id")
	if vsID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_id", "vector_store_id is required"))
		return
	}
	h.proxyVectorStores(w, r, "GET", "/v1/vector_stores/"+vsID, nil, nil, "vector_stores.get")
}

// UpdateVectorStore handles POST /v1/vector_stores/{vector_store_id}.
func (h *Handlers) UpdateVectorStore(w http.ResponseWriter, r *http.Request) {
	vsID := r.URL.Query().Get("vector_store_id")
	if vsID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_id", "vector_store_id is required"))
		return
	}
	body, ok := h.readAssistantsBody(w, r)
	if !ok {
		return
	}
	h.proxyVectorStores(w, r, "POST", "/v1/vector_stores/"+vsID, body, nil, "vector_stores.update")
}

// DeleteVectorStore handles DELETE /v1/vector_stores/{vector_store_id}.
func (h *Handlers) DeleteVectorStore(w http.ResponseWriter, r *http.Request) {
	vsID := r.URL.Query().Get("vector_store_id")
	if vsID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_id", "vector_store_id is required"))
		return
	}
	h.proxyVectorStores(w, r, "DELETE", "/v1/vector_stores/"+vsID, nil, nil, "vector_stores.delete")
}

// SearchVectorStore handles POST /v1/vector_stores/{vector_store_id}/search.
func (h *Handlers) SearchVectorStore(w http.ResponseWriter, r *http.Request) {
	vsID := r.URL.Query().Get("vector_store_id")
	if vsID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_id", "vector_store_id is required"))
		return
	}
	body, ok := h.readAssistantsBody(w, r)
	if !ok {
		return
	}
	h.proxyVectorStoresChecked(w, r, "POST", "/v1/vector_stores/"+vsID+"/search", body, nil, "vector_stores.search", requestview.VectorStoreSearch)
}

// ===========================================================================
// Vector Store Files
// ===========================================================================

// CreateVectorStoreFile handles POST /v1/vector_stores/{vector_store_id}/files.
func (h *Handlers) CreateVectorStoreFile(w http.ResponseWriter, r *http.Request) {
	vsID := r.URL.Query().Get("vector_store_id")
	if vsID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_id", "vector_store_id is required"))
		return
	}
	body, ok := h.readAssistantsBody(w, r)
	if !ok {
		return
	}
	h.proxyVectorStores(w, r, "POST", "/v1/vector_stores/"+vsID+"/files", body, nil, "vector_stores.files.create")
}

// ListVectorStoreFiles handles GET /v1/vector_stores/{vector_store_id}/files.
func (h *Handlers) ListVectorStoreFiles(w http.ResponseWriter, r *http.Request) {
	vsID := r.URL.Query().Get("vector_store_id")
	if vsID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_id", "vector_store_id is required"))
		return
	}
	qp := url.Values{}
	for _, key := range []string{"limit", "order", "after", "before", "filter"} {
		if v := r.URL.Query().Get(key); v != "" {
			qp.Set(key, v)
		}
	}
	h.proxyVectorStores(w, r, "GET", "/v1/vector_stores/"+vsID+"/files", nil, qp, "vector_stores.files.list")
}

// DeleteVectorStoreFile handles DELETE /v1/vector_stores/{vector_store_id}/files/{file_id}.
func (h *Handlers) DeleteVectorStoreFile(w http.ResponseWriter, r *http.Request) {
	vsID := r.URL.Query().Get("vector_store_id")
	fileID := r.URL.Query().Get("file_id")
	if vsID == "" || fileID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_id", "vector_store_id and file_id are required"))
		return
	}
	h.proxyVectorStores(w, r, "DELETE", "/v1/vector_stores/"+vsID+"/files/"+fileID, nil, nil, "vector_stores.files.delete")
}

// CreateVectorStoreFileBatch handles POST /v1/vector_stores/{vector_store_id}/file_batches.
func (h *Handlers) CreateVectorStoreFileBatch(w http.ResponseWriter, r *http.Request) {
	vsID := r.URL.Query().Get("vector_store_id")
	if vsID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_id", "vector_store_id is required"))
		return
	}
	body, ok := h.readAssistantsBody(w, r)
	if !ok {
		return
	}
	h.proxyVectorStores(w, r, "POST", "/v1/vector_stores/"+vsID+"/file_batches", body, nil, "vector_stores.file_batches.create")
}
