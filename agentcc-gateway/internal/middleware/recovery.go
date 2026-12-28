package middleware

import (
	"bufio"
	"errors"
	"log/slog"
	"net"
	"net/http"
	"runtime"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// writerSentinel tracks whether WriteHeader has been called.
type writerSentinel struct {
	http.ResponseWriter
	headersSent bool
}

func (w *writerSentinel) WriteHeader(code int) {
	w.headersSent = true
	w.ResponseWriter.WriteHeader(code)
}

func (w *writerSentinel) Write(b []byte) (int, error) {
	w.headersSent = true
	return w.ResponseWriter.Write(b)
}

// Unwrap allows http.ResponseController to find wrapped interfaces.
func (w *writerSentinel) Unwrap() http.ResponseWriter {
	return w.ResponseWriter
}

// Flush retains http.Flusher compatibility; controllers use FlushError so a
// failed buffered flush is not mistaken for successful delivery.
func (w *writerSentinel) Flush() {
	_ = w.FlushError()
}

func (w *writerSentinel) FlushError() error {
	err := http.NewResponseController(w.ResponseWriter).Flush()
	// A supported flush commits headers, even when delivering them fails.
	if !errors.Is(err, http.ErrNotSupported) {
		w.headersSent = true
	}
	return err
}

// Hijack delegates to the underlying ResponseWriter so WebSocket handlers can take over the
// connection; gorilla/websocket asserts http.Hijacker directly rather than unwrapping.
func (w *writerSentinel) Hijack() (net.Conn, *bufio.ReadWriter, error) {
	w.headersSent = true
	return http.NewResponseController(w.ResponseWriter).Hijack()
}

// Recovery wraps a handler with panic recovery.
func Recovery(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ws := &writerSentinel{ResponseWriter: w}
		defer func() {
			if rec := recover(); rec != nil {
				if rec == http.ErrAbortHandler {
					// The handler could not send all of its answer: the server closes the
					// connection, so the client does not take a part for the whole.
					panic(rec)
				}
				buf := make([]byte, 4096)
				n := runtime.Stack(buf, false)
				slog.Error("panic recovered",
					"panic", rec,
					"stack", string(buf[:n]),
					"method", r.Method,
					"path", r.URL.Path,
					"request_id", models.GetRequestID(r.Context()),
				)
				// Only write an error response if headers haven't been sent yet.
				if !ws.headersSent {
					models.WriteError(w, models.ErrInternal("internal server error"))
				}
			}
		}()
		next.ServeHTTP(ws, r)
	})
}
