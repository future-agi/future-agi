package server

import (
	"context"
	"net/http"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/config"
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

// newAnswerMemory is the memory for answers, nil without a limit. It borrows what the
// bodies of requests do not need.
func newAnswerMemory(cfg *config.Config, bodies *middleware.BodyBudget) *answer.Memory {
	own, ofBodies := cfg.AnswerBytes()
	memory := answer.NewMemory(own)
	if memory != nil {
		memory.KeepSmall(cfg.SmallAnswerBytes())
	}
	if memory != nil && bodies.Loan(ofBodies, 1) != nil {
		// A text that arrives leaves soon. A slow client can stay for minutes.
		memory.Borrow(bodies.Loan(ofBodies, 6), bodies.Loan(ofBodies, 4))
	}
	return memory
}

// answersTakeMemory lets the answers of the requests to next take their parts of memory,
// each until its request ends. It goes behind KeyAuth too.
func answersTakeMemory(memory *answer.Memory) func(http.Handler) http.Handler {
	return func(next http.Handler) http.Handler {
		if memory == nil {
			return next
		}
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			ctx, done := answer.WithMemory(r.Context(), memory, middleware.InFlightTenant(r.Context()), answerWeight(r.URL.Path))
			defer done()
			answer.WhenLate(ctx, func(late time.Duration, waits bool) { middleware.MoveWriteDeadline(w, r, late, waits) })
			next.ServeHTTP(w, r.WithContext(ctx))
		})
	}
}

// answerWeight is what an answer of the route needs, as measured. The gateway passes on
// a chat answer or embeddings without a second copy of the text.
func answerWeight(path string) answer.Weight {
	switch path {
	case "/v1/chat/completions", "/v1/embeddings":
		return answer.Weight{Work: 5, Sent: 2}
	}
	return answer.Weight{Work: 7, Sent: 3}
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

// sendAnswer writes text, the answer to the request of ctx. Nothing works on it after that.
func sendAnswer(ctx context.Context, w http.ResponseWriter, text []byte) {
	answer.Sent(ctx)
	_, _ = w.Write(text)
}
