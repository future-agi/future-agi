package server

import (
	"context"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// answersTakeTurns lets the large answers of the requests to next be worked on in
// turn, on the places of line. It goes behind KeyAuth, which names whose turn it is.
func answersTakeTurns(line *middleware.BodyLine) func(http.Handler) http.Handler {
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			next.ServeHTTP(w, r.WithContext(answer.WithTurns(r.Context(), line.AnswerTurns(r.Context()))))
		})
	}
}

// answerInTurn runs work on body, an answer that a provider sent, in its turn (answer.InTurn).
func answerInTurn(ctx context.Context, body []byte, work func()) {
	answer.InTurn(ctx, len(body), work)
}

// inspectOutput is completeOutputInspection in the turn of the answer.
func inspectOutput(ctx context.Context, rc *models.RequestContext) {
	answer.InTurn(ctx, 0, func() { completeOutputInspection(rc) })
}

// writeAnswer writes v, the answer to the request of ctx, as a json.Encoder does. The
// turn ends before the client gets the first byte.
func writeAnswer(ctx context.Context, w http.ResponseWriter, v any) {
	if body, err := answer.Encode(ctx, v); err == nil {
		_, _ = w.Write(body)
	}
}
