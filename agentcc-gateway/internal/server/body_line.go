package server

import (
	"context"
	"io"
	"log/slog"
	"net/http"
	"runtime"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

// unreadBody is a body that could not be read. Its handler gets the same error, and
// never the part that came: that could be a valid body.
type unreadBody struct {
	io.Closer
	err error
}

func (b *unreadBody) Read([]byte) (int, error) { return 0, b.err }

// newBodyLine is the line for large answers, and for the large request bodies of
// server.max_waiting_bodies. There is a place for each CPU, and with more
// than one CPU, one of them stays free of bodies.
func newBodyLine(cfg config.ServerConfig) *middleware.BodyLine {
	places := runtime.GOMAXPROCS(0)
	bodies := max(places-1, 1)
	slog.Info("large answers and request bodies wait for their turn", "at_once", places, "bodies_at_once", bodies, "max_waiting_bodies", cfg.MaxWaitingBodies)
	return middleware.NewBodyLine(places, bodies, cfg.MaxWaitingBodies, cfg.MaxInFlightCeiling())
}

// waitToDecode reads a body with lists that are decoded, gets the room that their
// entries need, and holds it until its turn in line comes. It goes in front of the metadata
// checks and the handlers, which decode it, and behind KeyAuth and
// MaxInFlightBodyBytes: a caller without a valid key takes no turn, and a body has
// its room before it is read. A nil line lets every body through. What a handler or a
// check refuses without the line, it refuses with it.
func waitToDecode(line *middleware.BodyLine, maxBodySize int64, checks func(*http.Request) middleware.CallerChecks, preDecode ...preDecodeCheck) func(http.Handler) http.Handler {
	var gate preDecodeCheck
	if len(preDecode) > 0 {
		gate = preDecode[0]
	}
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			lists := middleware.EntryLists(r.URL.Path)
			if lists == "" || r.Method != http.MethodPost || r.Body == nil {
				next.ServeHTTP(w, r)
				return
			}
			if headerMetadataError(r, make(map[string]struct{})) != nil {
				next.ServeHTTP(w, r)
				return
			}
			if gate.beforeRead != nil {
				if apiErr := gate.beforeRead(r); apiErr != nil {
					writePreDecodeError(w, r, apiErr)
					return
				}
			}
			limit := bodyReadLimit(maxBodySize)
			if r.URL.Path == "/v1/batches" {
				limit = maxBatchBodySize
			}
			raw, err := peekBody(r, limit)
			if err != nil {
				if middleware.AnsweredBodyWithoutRoom(w, r) {
					return
				}
				r.Body = &unreadBody{Closer: r.Body, err: err}
				next.ServeHTTP(w, r)
				return
			}
			r.Body.Close()
			if int64(len(raw)) > limit {
				next.ServeHTTP(w, r) // the handler refuses it for its size
				return
			}
			if gate.afterRead != nil {
				if apiErr := gate.afterRead(r, raw); apiErr != nil {
					writePreDecodeError(w, r, apiErr)
					return
				}
			}
			if !middleware.RoomForEntries(w, r, lists, func() middleware.CallerChecks { return checks(r) }, raw) {
				return
			}
			if line == nil {
				next.ServeHTTP(w, r)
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

// checksOfCaller tells what the guardrails do with the requests of a caller.
func checksOfCaller(engine *pipeline.Engine) func(*http.Request) middleware.CallerChecks {
	return func(r *http.Request) middleware.CallerChecks {
		id, _ := middleware.KeyIdentity(r.Context())
		return checksOfKey(r.Context(), engine, id)
	}
}

func checksOfKey(ctx context.Context, engine *pipeline.Engine, id auth.Identity) middleware.CallerChecks {
	if engine == nil {
		return middleware.NoChecks
	}
	plugin, ok := engine.Plugin("guardrails").(*guardrails.GuardrailPlugin)
	if !ok {
		return middleware.NoChecks
	}
	switch read, rewrite := plugin.ChecksOnRequests(ctx, id.OrgID, id.KeyID); {
	case rewrite:
		return middleware.RewritingChecks
	case read:
		return middleware.ReadingChecks
	default:
		return middleware.NoChecks
	}
}
