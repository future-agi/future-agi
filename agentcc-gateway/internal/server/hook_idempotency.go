package server

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

type idempotencyHolder struct {
	idempotencyOnce  sync.Once
	idempotencyStore redisstate.IdempotencyStore
}

func (h *Handlers) serviceIdempotencyStore() redisstate.IdempotencyStore {
	h.idempotencyOnce.Do(func() {
		if h.idempotencyStore == nil {
			h.idempotencyStore = redisstate.NewMemoryIdempotencyStore(4096, time.Now)
		}
	})
	return h.idempotencyStore
}

func validIdempotencyKey(key string) bool {
	if len(key) == 0 || len(key) > 128 {
		return false
	}
	for i := 0; i < len(key); i++ {
		c := key[i]
		if (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == ':' || c == '_' || c == '.' || c == '-' {
			continue
		}
		return false
	}
	return true
}

// The fingerprint binds the EXACT request bytes, the billing mode and the response dialect. Exact bytes,
// not a canonical form: a generic decoder would merge duplicate JSON members that the typed request decoder
// keeps, and the resolved model would follow mutable alias and rollout configuration; FA retries resend the
// identical body. The body must still be valid JSON. No request body is stored or logged.
func idempotencyFingerprint(body []byte, mode, endpoint, workspace string) (string, error) {
	if !json.Valid(body) {
		return "", errInvalidIdempotencyBody
	}
	bodySum := sha256.Sum256(body)
	// The claim is scoped by (org, key); the workspace is part of the request,
	// so a key reused in another workspace of the org is refused (422), never
	// answered with the first workspace's stored response.
	canonical, err := json.Marshal(struct {
		Body      string `json:"body_sha256"`
		Mode      string `json:"billing_mode"`
		Endpoint  string `json:"endpoint"`
		Workspace string `json:"workspace_id"`
	}{hex.EncodeToString(bodySum[:]), mode, endpoint, workspace})
	if err != nil {
		return "", err
	}
	sum := sha256.Sum256(canonical)
	return hex.EncodeToString(sum[:]), nil
}

var errInvalidIdempotencyBody = errors.New("invalid JSON body")

func writeIdempotencyError(w http.ResponseWriter, rc *models.RequestContext, err *models.APIError) {
	setFailedChargeEvidenceHeaders(w, rc)
	models.WriteError(w, err)
}

// idempotencyBegin is call-order step 9. Only the authenticated internal
// service principal participates; ordinary keys and spoofed metadata remain
// exact no-ops. Claims happen before any upstream dispatch or credit hold.
func (h *Handlers) idempotencyBegin(w http.ResponseWriter, r *http.Request, rc *models.RequestContext, body []byte) (handled bool) {
	h.observeHook(hookIdempotencyBegin, rc)
	if rc.Flags.AdmissionDryRun != nil {
		return false
	}
	org, service := middleware.InternalServiceOrg(r.Context())
	if !service {
		return false
	}
	keys := r.Header.Values("Idempotency-Key")
	if len(keys) != 1 || !validIdempotencyKey(keys[0]) {
		writeIdempotencyError(w, rc, models.ErrBadRequest("idempotency_key_required", "A valid Idempotency-Key is required"))
		return true
	}
	if rc.InternalService == nil || rc.InternalService.OrgID != org {
		writeIdempotencyError(w, rc, idempotencyUnavailable())
		return true
	}
	fingerprint, err := idempotencyFingerprint(body, rc.Billing.ModeRestriction, rc.EndpointType, rc.InternalService.WorkspaceID)
	if err != nil {
		writeIdempotencyError(w, rc, models.ErrBadRequest("invalid_json", "Invalid request body"))
		return true
	}
	owner := middleware.NewID()
	ctx, cancel := context.WithTimeout(r.Context(), 2*time.Second)
	defer cancel()
	entry, claimed, err := h.serviceIdempotencyStore().Claim(ctx, org, keys[0], fingerprint, owner)
	if err != nil {
		writeIdempotencyError(w, rc, idempotencyUnavailable())
		return true
	}
	if claimed {
		rc.Billing.IdempotencyKey = keys[0]
		rc.Billing.IdempotencyClaim = owner
		return false
	}
	if entry.Fingerprint != fingerprint {
		writeIdempotencyError(w, rc, models.ErrIdempotencyReused("Idempotency-Key was used for a different request"))
		return true
	}
	if entry.State == redisstate.IdempotencyInProgress {
		writeIdempotencyError(w, rc, models.ErrIdempotencyConflict("Request with this Idempotency-Key is in progress"))
		return true
	}
	if entry.State != redisstate.IdempotencyFinished {
		writeIdempotencyError(w, rc, idempotencyUnavailable())
		return true
	}
	rc.Billing.IdempotentReplay = true
	w.Header().Set("x-agentcc-idempotent-replay", "true")
	if entry.NonReplayable != "" {
		code := "idempotency_response_not_replayable"
		if entry.NonReplayable == "idempotency_stream_not_replayable" {
			code = entry.NonReplayable
		}
		// The original request completed: it was dispatched and may have been
		// charged, and the tombstone keeps no billing record. Never present this
		// answer as a free refusal before dispatch: the charge is unknown and
		// billable, and the dispatch evidence stays.
		rc.Billing.Charge = models.ChargeEvidence{Finalized: true, Known: false, Billable: true}
		setChargeEvidenceHeaders(w, rc)
		models.MarkDispatched(r.Context())
		models.WriteError(w, &models.APIError{Status: http.StatusConflict, Type: models.ErrTypeInvalidRequest, Code: code, Message: "The completed request cannot be replayed; it will not be executed again"})
		return true
	}
	if entry.Status < 200 || entry.Status > 599 {
		writeIdempotencyError(w, rc, idempotencyUnavailable())
		return true
	}
	for name, values := range idempotencyResponseHeaders(entry.Headers) {
		w.Header()[name] = append([]string(nil), values...)
	}
	// A replayed upstream error is NOT a newly refused-before-dispatch
	// request. Preserve the original dispatch evidence in RequestID's writer.
	if entry.Headers.Get(models.HeaderDispatched) != "false" {
		models.MarkDispatched(r.Context())
	}
	w.WriteHeader(entry.Status)
	_, _ = w.Write(entry.Body)
	return true
}

func idempotencyUnavailable() *models.APIError {
	return &models.APIError{Status: http.StatusServiceUnavailable, Type: models.ErrTypeInvalidRequest, Code: "idempotency_unavailable", Message: "Idempotency state is unavailable", RetryAfterSec: 1}
}

// idempotencyFinish observes step 18, but publication waits for the terminal
// response capture. That includes the actual error body, headers set by step
// 19, translated Messages bodies, and dispatch evidence from the outer writer.
// A stream keeps only a terminal tombstone (409 idempotency_stream_not_replayable).
// A crash/panic or failed store write leaves in_progress until the original
// 24-hour TTL. It must never release a possibly dispatched request.
func (h *Handlers) idempotencyFinish(rc *models.RequestContext, status int, hdr http.Header, body []byte) {
	h.observeHook(hookIdempotencyFinish, rc)
	if rc.Flags.AdmissionDryRun != nil {
		return
	}
	b := &rc.Billing
	if rc.InternalService == nil || b.IdempotencyClaim == "" || b.IdempotencyCapturing || b.IdempotentReplay {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	store := h.serviceIdempotencyStore()
	var err error
	if status >= http.StatusBadRequest && hdr.Get(models.HeaderDispatched) == "false" {
		err = store.Release(ctx, rc.InternalService.OrgID, b.IdempotencyKey, b.IdempotencyClaim)
	} else {
		entry := redisstate.IdempotencyEntry{Status: status, Headers: idempotencyResponseHeaders(hdr), Body: body}
		if rc.IsStream {
			entry.NonReplayable = "idempotency_stream_not_replayable"
		} else if body == nil {
			entry.NonReplayable = "idempotency_response_not_replayable"
		}
		err = store.Finish(ctx, rc.InternalService.OrgID, b.IdempotencyKey, b.IdempotencyClaim, entry)
	}
	if err != nil {
		// Neither errors from the store nor request/response bodies are logged.
		slog.Warn("idempotency outcome persistence failed", "request_id", rc.RequestID)
	}
	b.IdempotencyClaim = ""
}

// Only stable, billing/response contract headers are replayed. In particular,
// never persist cookies, authorization, caller metadata or arbitrary upstream
// headers. Latency and transport headers belong to the new HTTP exchange.
func idempotencyResponseHeaders(headers http.Header) http.Header {
	out := make(http.Header)
	for _, name := range []string{
		"Content-Type", "Retry-After", models.HeaderDispatched,
		"X-Agentcc-Request-Id", "X-Agentcc-Billing-Mode", "X-Agentcc-Cost",
		"X-Agentcc-Charge", "X-Agentcc-Charge-Known", "X-Agentcc-Charge-Billable",
		"X-Agentcc-Cost-Source", "X-Agentcc-Model-Used", "X-Agentcc-Provider",
		"X-Agentcc-Upstream-Provider", "X-Agentcc-Translation-Drops",
	} {
		if values := headers.Values(name); len(values) > 0 {
			out[http.CanonicalHeaderKey(name)] = append([]string(nil), values...)
		}
	}
	return out
}
