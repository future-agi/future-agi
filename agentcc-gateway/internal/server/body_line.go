package server

import (
	"log/slog"
	"net/http"
	"runtime"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// newBodyLine is the line of server.max_waiting_bodies, nil when that is off. One
// CPU stays free of large bodies, for the checks of all other calls.
func newBodyLine(cfg config.ServerConfig) *middleware.BodyLine {
	if cfg.MaxWaitingBodies <= 0 {
		return nil
	}
	places := max(runtime.GOMAXPROCS(0)-1, 1)
	slog.Info("large request bodies wait for their turn", "decoded_at_once", places, "max_waiting", cfg.MaxWaitingBodies)
	return middleware.NewBodyLine(places, cfg.MaxWaitingBodies, cfg.MaxInFlight)
}

// waitToDecode reads the body of a model call and holds it until its turn in line
// comes. It goes in front of everything that decodes such a body, and behind
// KeyAuth and MaxInFlightBodyBytes: a caller without a valid key takes no turn,
// and a body has its room before it is read. A nil line lets every body through.
func waitToDecode(line *middleware.BodyLine, maxBodySize int64) func(http.Handler) http.Handler {
	return func(next http.Handler) http.Handler {
		if line == nil {
			return next
		}
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Method != http.MethodPost || r.Body == nil || !isModelCallPath(r.URL.Path) {
				next.ServeHTTP(w, r)
				return
			}
			limit := bodyReadLimit(maxBodySize)
			raw, err := peekBody(r, limit)
			if err != nil {
				models.WriteError(w, bodyReadRefusal(err, "invalid_request", "failed to read request body"))
				return
			}
			r.Body.Close()
			if int64(len(raw)) > limit {
				next.ServeHTTP(w, r) // the handler refuses it for its size
				return
			}
			ctx, leave, ok := line.Enter(w, r, raw)
			if !ok {
				return
			}
			defer leave()
			next.ServeHTTP(w, r.WithContext(ctx))
		})
	}
}
