package server

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/batch"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

const (
	maxCallerBatchItems = 1000
	// maxBatchBodySize is the limit for the body of a batch, instead of max_request_body_size.
	maxBatchBodySize = 10 << 20
)

// registerCallerBatchRoutes exposes caller-scoped batch submission, listing,
// polling, and cancellation under /v1/batches for authenticated API keys.
func (s *Server) registerCallerBatchRoutes(router *Router) {
	router.Handle("POST", "/v1/batches", s.submitCallerBatchHandler)
	router.Handle("GET", "/v1/batches", s.listCallerBatchesHandler)
	router.Handle("GET", "/v1/batches/{batch_id}", s.getCallerBatchHandler)
	router.HandleInspected("POST", "/v1/batches/{batch_id}/cancel", s.cancelCallerBatchHandler, models.InspectionContract{
		Operation: "batches.cancel",
		Input:     models.InspectionNotApplicable,
		Output:    models.InspectionNotApplicable,
		Reason:    "batch cancellation stops a batch by identifier and returns status metadata only; it neither accepts nor returns model content",
	})
}

func (s *Server) submitCallerBatchHandler(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	id, _, ok := s.authenticateCallerKey(w, r)
	if !ok {
		return
	}
	if id.OrgID != "" && !s.batchOrgNetworkAdmission(w, r, id.OrgID) {
		return
	}
	if refusal := capGateBatchSubmit(r); refusal != nil {
		models.WriteError(w, refusal)
		return
	}

	idempotencyKey := r.Header.Get(batchIdempotencyKeyHeader)
	if idempotencyKey != "" && !validBatchIdempotencyKey(idempotencyKey) {
		models.WriteError(w, models.ErrBadRequest("invalid_idempotency_key", batchIdempotencyKeyRule))
		return
	}

	// The decoder stops at the end of the batch, so it does not see what is behind it.
	raw, err := peekBody(r, maxBatchBodySize)
	if err != nil {
		models.WriteError(w, bodyReadRefusal(err, "invalid_request", "invalid JSON: "+models.DescribeJSONError(err)))
		return
	}
	if len(raw) > maxBatchBodySize {
		models.WriteError(w, errRequestTooLarge(maxBatchBodySize))
		return
	}

	var body struct {
		Requests       []batchItem `json:"requests"`
		MaxConcurrency int         `json:"max_concurrency"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
		models.WriteError(w, bodyReadRefusal(err, "invalid_request", "invalid JSON: "+models.DescribeJSONError(err)))
		return
	}
	if len(body.Requests) == 0 {
		models.WriteError(w, models.ErrBadRequest("invalid_request", "requests array is required and must not be empty"))
		return
	}
	if len(body.Requests) > maxCallerBatchItems {
		models.WriteError(w, models.ErrBadRequest("invalid_request", fmt.Sprintf("requests array exceeds maximum of %d items", maxCallerBatchItems)))
		return
	}
	for _, item := range body.Requests {
		if item.request == nil {
			models.WriteError(w, models.ErrBadRequest("invalid_request", "requests must not contain null items"))
			return
		}
	}

	if idempotencyKey != "" {
		// The keyed id is scoped to the org; the submitting key's id is added so
		// another key of the same org never gets this key's batch.
		idempotencyKey = s.batchProcessor.KeyName(id) + "\x00" + idempotencyKey
	}
	caller, requests, refusal := s.roomForBatch(r.Context(), batch.CallerForAPIKey(r, id), id, idempotencyKey, body.Requests, body.MaxConcurrency)
	if refusal != nil {
		models.WriteError(w, refusal)
		return
	}
	traceID := w.Header().Get("x-agentcc-trace-id")
	var b *batch.Batch
	if idempotencyKey != "" {
		// A retry with the same Idempotency-Key gets the batch already
		// submitted and runs nothing new, on any replica (SubmitWithKeyAs).
		b, err = s.batchProcessor.SubmitWithKeyAs(r.Context(), caller, idempotencyKey, traceID, requests, body.MaxConcurrency)
		if errors.Is(err, batch.ErrIdempotencyKeyReused) {
			models.WriteError(w, models.ErrIdempotencyReused(batchIdempotencyKeyHeader+" was already used for a different batch request"))
			return
		}
		if errors.Is(err, batch.ErrIdempotencyKeyExpired) {
			models.WriteError(w, &models.APIError{Status: http.StatusConflict, Type: models.ErrTypeInvalidRequest, Code: "idempotency_key_expired",
				Message: batchIdempotencyKeyHeader + " was already used for a batch that is no longer stored; nothing was submitted"})
			return
		}
	} else {
		b, err = s.batchProcessor.SubmitFor(requests, body.MaxConcurrency, traceID, caller)
	}
	if writeBatchOutcomeUnknown(w, err) {
		return
	}
	if err != nil {
		writeBatchStateUnavailable(w, "the batch could not be stored, so none of it ran; submit it again shortly")
		return
	}

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusAccepted)
	json.NewEncoder(w).Encode(map[string]any{
		"object":          "batch",
		"id":              b.ID,
		"batch_id":        b.ID,
		"org_id":          b.OrgID,
		"key_id":          b.KeyID,
		"status":          b.GetStatus(),
		"total":           b.Total,
		"max_concurrency": b.MaxConc,
		"created_at":      b.CreatedAt,
	})
}

func (s *Server) listCallerBatchesHandler(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	id, _, ok := s.authenticateCallerKey(w, r)
	if !ok {
		return
	}
	if id.OrgID != "" && !s.batchOrgNetworkAdmission(w, r, id.OrgID) {
		return
	}
	rows, err := s.batchProcessor.ListForKey(id)
	if err != nil {
		writeBatchStateUnavailable(w, batchStateUnreadable)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(map[string]any{
		"object":  "list",
		"data":    rows,
		"batches": rows,
	})
}

func (s *Server) getCallerBatchHandler(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	id, _, ok := s.authenticateCallerKey(w, r)
	if !ok {
		return
	}
	if id.OrgID != "" && !s.batchOrgNetworkAdmission(w, r, id.OrgID) {
		return
	}
	batchID := r.URL.Query().Get("batch_id")
	if batchID == "" {
		models.WriteError(w, models.ErrBadRequest("invalid_request", "batch_id is required"))
		return
	}
	b, err := s.batchProcessor.GetForKey(r.Context(), batchID, id)
	if writeCallerBatchLookupError(w, err) {
		return
	}
	s.batchProcessor.WasRead(b, false)
	if writeBatch(w, r, b, map[string]interface{}{"object": "batch", "id": b.ID}, writeCallerBatchLookupError) {
		s.batchProcessor.WasRead(b, true)
	}
}

func (s *Server) cancelCallerBatchHandler(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	id, _, ok := s.authenticateCallerKey(w, r)
	if !ok {
		return
	}
	if id.OrgID != "" && !s.batchOrgNetworkAdmission(w, r, id.OrgID) {
		return
	}
	batchID := r.URL.Query().Get("batch_id")
	if batchID == "" {
		models.WriteError(w, models.ErrBadRequest("invalid_request", "batch_id is required"))
		return
	}
	b, err := s.batchProcessor.CancelForKey(batchID, id)
	if writeCallerBatchLookupError(w, err) {
		return
	}
	resp := batchCancelResponse(b)
	resp["object"] = "batch"
	resp["id"] = b.ID
	writeBatchJSON(w, resp)
}

// writeCallerBatchLookupError is writeBatchLookupError with the /v1 error
// object for a batch that does not exist, or that is another key's.
func writeCallerBatchLookupError(w http.ResponseWriter, err error) bool {
	if errors.Is(err, batch.ErrNotFound) {
		models.WriteError(w, models.ErrNotFound("batch_not_found", "batch not found"))
		return true
	}
	return writeBatchLookupError(w, err)
}
