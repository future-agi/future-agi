package server

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/scheduled"
)

func writeScheduledStoreUnavailable(w http.ResponseWriter, err error) {
	slog.Warn("scheduled store unavailable", "error", err)
	models.WriteError(w, &models.APIError{
		Status:  http.StatusServiceUnavailable,
		Type:    models.ErrTypeServer,
		Code:    "store_unavailable",
		Message: "Scheduled store unavailable, try again",
	})
}

// scheduledSubmitRequest is the API request body for submitting a scheduled job.
type scheduledSubmitRequest struct {
	ScheduledAt string            `json:"scheduled_at"` // RFC3339
	Delay       string            `json:"delay"`        // Go duration string
	Request     json.RawMessage   `json:"request"`
	WebhookURL  string            `json:"webhook_url"`
	Metadata    map[string]string `json:"metadata"`
}

// admitScheduledCaller checks the same credentials and IP rules as the async
// result routes before returning the owner used by the scheduled store.
func (h *Handlers) admitScheduledCaller(w http.ResponseWriter, r *http.Request) (asyncCallerInfo, bool) {
	if _, inCtx := middleware.KeyIdentity(r.Context()); !inCtx && !middleware.IsLicenseAuthorized(r.Context()) && h.keyStore != nil {
		if raw := middleware.RequestAPIKey(r); raw != "" {
			key, authErr := h.keyStore.AuthenticateContext(r.Context(), raw)
			if errors.Is(authErr, auth.ErrAuthStoreUnavailable) {
				models.WriteError(w, middleware.ErrAuthStoreUnavailable())
				return asyncCallerInfo{}, false
			}
			if key != nil {
				id := h.keyStore.Identity(key)
				var caller asyncCallerInfo
				caller.orgID = id.OrgID
				if id.OrgID != "" {
					caller.principal = "org:" + id.OrgID
				} else {
					caller.principal = "key:" + id.KeyID
				}
				caller.rawKey = raw
				caller.identity = key.ScheduledIdentity()
				if err := h.resultNetworkAdmission(r, &caller); err != nil {
					models.WriteError(w, err)
					return asyncCallerInfo{}, false
				}
				return caller, true
			}
		}
	}
	caller, ok := h.asyncCaller(w, r)
	if !ok {
		return asyncCallerInfo{}, false
	}
	if err := h.resultNetworkAdmission(r, &caller); err != nil {
		models.WriteError(w, err)
		return asyncCallerInfo{}, false
	}
	// asyncCaller admits requests without a key store only when license auth
	// is also disabled. All callers then share this deployment's scheduled jobs.
	if h.keyStore == nil {
		caller.principal = "local"
	}
	return caller, true
}

func errScheduledNotConfigured() *models.APIError {
	return errEndpointNotConfigured("Scheduled completions are not available in this build: scheduled jobs are not org-scoped, billed or attributed")
}

// SubmitScheduled handles POST /v1/scheduled.
func (h *Handlers) SubmitScheduled(w http.ResponseWriter, r *http.Request) {
	if h.scheduledStore == nil {
		models.WriteError(w, errScheduledNotConfigured())
		return
	}

	caller, ok := h.admitScheduledCaller(w, r)
	if !ok {
		return
	}

	// The replay reads the body, not these headers.
	if refusal := capGateBatchSubmit(r); refusal != nil {
		refusal.Message = capGateScheduledMessage
		models.WriteError(w, refusal)
		return
	}

	var req scheduledSubmitRequest
	var body json.RawMessage
	err := json.NewDecoder(r.Body).Decode(&body)
	if err == nil {
		err = json.Unmarshal(body, &req)
	}
	if err != nil {
		models.WriteError(w, bodyReadRefusal(err, "invalid_json", "Invalid JSON: "+models.DescribeJSONError(err)))
		return
	}
	req.Request = bytes.Clone(models.FieldValue(body, "request")) // as the metadata rule reads it

	if len(req.Request) == 0 {
		models.WriteError(w, models.ErrBadRequest("missing_request", "request field is required"))
		return
	}

	// Parse scheduled time.
	var scheduledAt time.Time
	if req.ScheduledAt != "" {
		var err error
		scheduledAt, err = time.Parse(time.RFC3339, req.ScheduledAt)
		if err != nil {
			models.WriteError(w, models.ErrBadRequest("invalid_time", "scheduled_at must be RFC3339 format: "+err.Error()))
			return
		}
	} else if req.Delay != "" {
		delay, err := time.ParseDuration(req.Delay)
		if err != nil {
			models.WriteError(w, models.ErrBadRequest("invalid_delay", "delay must be a Go duration string: "+err.Error()))
			return
		}
		if delay < 10*time.Second {
			models.WriteError(w, models.ErrBadRequest("delay_too_short", "minimum delay is 10s"))
			return
		}
		scheduledAt = time.Now().Add(delay)
	} else {
		models.WriteError(w, models.ErrBadRequest("missing_schedule", "either scheduled_at or delay is required"))
		return
	}

	if scheduledAt.Before(time.Now()) {
		models.WriteError(w, models.ErrBadRequest("past_time", "scheduled_at must be in the future"))
		return
	}

	maxAhead := h.scheduledMaxAhead
	if maxAhead <= 0 {
		maxAhead = 168 * time.Hour // 7 days
	}
	if scheduledAt.After(time.Now().Add(maxAhead)) {
		models.WriteError(w, models.ErrBadRequest("too_far_ahead",
			fmt.Sprintf("scheduled_at must be within %s", maxAhead)))
		return
	}

	// Extract model from the request for display.
	var partial struct {
		Model string `json:"model"`
	}
	json.Unmarshal(req.Request, &partial)

	// OrgID stays empty, so max_pending_jobs keeps counting every pending job
	// together as before; ownership is the Principal.
	job := &scheduled.ScheduledJob{
		ID:            scheduled.NewJobID(),
		Principal:     caller.principal,
		Submitter:     caller.identity,
		SubmitterHash: caller.keyHash,
		ClientIP:      trustedClientIP(r, h.resultIPACL.TrustedProxies),
		Headers:       scheduledReplayHeaders(r),
		Status:        scheduled.StatusPending,
		ScheduledAt:   scheduledAt,
		CreatedAt:     time.Now(),
		UpdatedAt:     time.Now(),
		Request:       req.Request,
		Model:         partial.Model,
		MaxAttempts:   h.scheduledRetryAttempts,
		WebhookURL:    req.WebhookURL,
		Metadata:      req.Metadata,
	}

	// A job can become due before the submit response has finished encoding.
	queued := *job
	if err := h.scheduledStore.Create(&queued); err != nil {
		if errors.Is(err, scheduled.ErrOrgLimitExceeded) {
			models.WriteError(w, &models.APIError{
				Status:  http.StatusTooManyRequests,
				Type:    "rate_limit_error",
				Code:    "too_many_jobs",
				Message: "Maximum pending scheduled jobs exceeded",
			})
			return
		}
		var storeErr *scheduled.StoreError
		if errors.As(err, &storeErr) {
			writeScheduledStoreUnavailable(w, err)
			return
		}
		models.WriteError(w, models.ErrInternal("Failed to create scheduled job: "+err.Error()))
		return
	}

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusCreated)
	json.NewEncoder(w).Encode(job)
}

// GetScheduledJob handles GET /v1/scheduled/{job_id}.
func (h *Handlers) GetScheduledJob(w http.ResponseWriter, r *http.Request) {
	if h.scheduledStore == nil {
		models.WriteError(w, errScheduledNotConfigured())
		return
	}

	jobID := extractPathParam(r.URL.Path, "/v1/scheduled/")
	if jobID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_id", "job_id is required"))
		return
	}

	caller, ok := h.admitScheduledCaller(w, r)
	if !ok {
		return
	}

	// Another owner's job gets the same 404 as an unknown id.
	job, err := h.scheduledStore.GetForPrincipal(jobID, caller.principal)
	if err != nil {
		if errors.Is(err, scheduled.ErrJobNotFound) {
			models.WriteError(w, models.ErrNotFound("job_not_found", "Scheduled job not found"))
			return
		}
		writeScheduledStoreUnavailable(w, err)
		return
	}

	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(job)
}

// ListScheduledJobs handles GET /v1/scheduled.
func (h *Handlers) ListScheduledJobs(w http.ResponseWriter, r *http.Request) {
	if h.scheduledStore == nil {
		models.WriteError(w, errScheduledNotConfigured())
		return
	}

	status := r.URL.Query().Get("status")
	limit := 20
	if v := r.URL.Query().Get("limit"); v != "" {
		if l, err := strconv.Atoi(v); err == nil && l > 0 {
			limit = l
		}
	}
	if limit > 100 {
		limit = 100
	}

	caller, ok := h.admitScheduledCaller(w, r)
	if !ok {
		return
	}
	jobs, err := h.scheduledStore.ListByPrincipal(caller.principal, status, limit)
	if err != nil {
		var storeErr *scheduled.StoreError
		if errors.As(err, &storeErr) {
			writeScheduledStoreUnavailable(w, err)
			return
		}
		models.WriteError(w, models.ErrInternal("Failed to list jobs: "+err.Error()))
		return
	}

	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(map[string]interface{}{
		"object": "list",
		"data":   jobs,
	})
}

// CancelScheduledJob handles DELETE /v1/scheduled/{job_id}.
func (h *Handlers) CancelScheduledJob(w http.ResponseWriter, r *http.Request) {
	if h.scheduledStore == nil {
		models.WriteError(w, errScheduledNotConfigured())
		return
	}

	jobID := extractPathParam(r.URL.Path, "/v1/scheduled/")
	if jobID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_id", "job_id is required"))
		return
	}

	caller, ok := h.admitScheduledCaller(w, r)
	if !ok {
		return
	}

	// The owner check and the cancel happen in one store step: another owner's
	// job gets the same 404 as an unknown id and is never changed.
	job, err := h.scheduledStore.CancelForPrincipal(jobID, caller.principal)
	if errors.Is(err, scheduled.ErrJobNotCancellable) {
		models.WriteError(w, &models.APIError{
			Status:  http.StatusConflict,
			Type:    "invalid_request_error",
			Code:    "job_not_cancellable",
			Message: fmt.Sprintf("Job is %s and cannot be cancelled", job.Status),
		})
		return
	}
	if err != nil {
		if errors.Is(err, scheduled.ErrJobNotFound) {
			models.WriteError(w, models.ErrNotFound("job_not_found", "Scheduled job not found"))
			return
		}
		writeScheduledStoreUnavailable(w, err)
		return
	}

	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(job)
}

// extractPathParam extracts the trailing parameter from a URL path.
func extractPathParam(path, prefix string) string {
	if !strings.HasPrefix(path, prefix) {
		return ""
	}
	param := strings.TrimPrefix(path, prefix)
	param = strings.TrimSuffix(param, "/")
	return param
}
