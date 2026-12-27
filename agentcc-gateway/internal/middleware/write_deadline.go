package middleware

import (
	"net/http"
	"time"
)

// ExtendWriteDeadline moves the write deadline that Timeout has set for r by late, for an
// answer that is here and that the gateway has let wait so long: the client still gets it.
func ExtendWriteDeadline(w http.ResponseWriter, r *http.Request, late time.Duration) {
	if end, ok := r.Context().Deadline(); ok {
		setWriteDeadline(w, time.Until(end)+late)
	}
}
