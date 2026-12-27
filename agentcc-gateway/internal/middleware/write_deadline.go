package middleware

import (
	"net/http"
	"time"
)

// MoveWriteDeadline moves the write deadline that Timeout has set for r by late, for an
// answer that is here and that the gateway has let wait so long: the client still gets it.
// While an answer waits there is no deadline, as an HTTP/2 stream ends when it passes.
func MoveWriteDeadline(w http.ResponseWriter, r *http.Request, late time.Duration, waits bool) {
	end, ok := r.Context().Deadline()
	switch {
	case !ok:
	case waits:
		_ = http.NewResponseController(w).SetWriteDeadline(time.Time{})
	default:
		setWriteDeadline(w, time.Until(end)+late)
	}
}
