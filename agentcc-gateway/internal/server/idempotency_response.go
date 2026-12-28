package server

import (
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// captureIdempotency is installed only on service chat/Messages handlers.
// The returned function must be deferred directly, before any handler return.
// Recording attempted writes, rather than only successful network writes,
// permits a lost-response retry without executing or charging again.
func (h *Handlers) captureIdempotency(w http.ResponseWriter, r *http.Request, rc *models.RequestContext) (http.ResponseWriter, func()) {
	if !middleware.IsInternalService(r.Context()) {
		return w, func() {}
	}
	capture := &idempotencyResponseWriter{ResponseWriter: w, rc: rc}
	rc.Billing.IdempotencyCapturing = true
	return capture, func() {
		if recovered := recover(); recovered != nil {
			// Do not publish a partial success or release uncertain dispatch.
			panic(recovered)
		}
		rc.RunFinalizers()
		rc.Billing.IdempotencyCapturing = false
		if capture.status == 0 {
			return // no terminal HTTP outcome; retain in_progress
		}
		body := capture.body
		if capture.overflow {
			body = nil
		}
		h.idempotencyFinish(rc, capture.status, capture.headers, body)
	}
}

type idempotencyResponseWriter struct {
	http.ResponseWriter
	rc       *models.RequestContext
	status   int
	headers  http.Header
	body     []byte
	overflow bool
}

func (w *idempotencyResponseWriter) WriteHeader(status int) {
	if status < 200 {
		w.ResponseWriter.WriteHeader(status)
		return
	}
	if w.status != 0 {
		return
	}
	w.status = status
	w.ResponseWriter.WriteHeader(status)
	// The request-id middleware stamps dispatch evidence during WriteHeader.
	w.headers = idempotencyResponseHeaders(w.ResponseWriter.Header())
}

func (w *idempotencyResponseWriter) Write(body []byte) (int, error) {
	if w.status == 0 {
		w.WriteHeader(http.StatusOK)
	}
	if w.rc.Billing.IdempotencyClaim != "" && !w.rc.IsStream && !w.overflow {
		if len(w.body)+len(body) > redisstate.IdempotencyMaxBody {
			w.body, w.overflow = nil, true
		} else {
			w.body = append(w.body, body...)
		}
	}
	return w.ResponseWriter.Write(body)
}

func (w *idempotencyResponseWriter) Flush() {
	_ = w.FlushError()
}

func (w *idempotencyResponseWriter) FlushError() error {
	if w.status == 0 {
		w.WriteHeader(http.StatusOK)
	}
	return http.NewResponseController(w.ResponseWriter).Flush()
}

func (w *idempotencyResponseWriter) Unwrap() http.ResponseWriter { return w.ResponseWriter }
