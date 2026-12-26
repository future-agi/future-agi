package server

import (
	"context"
	"io"
	"log/slog"
	"net/http"
	"runtime"
	"strings"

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

// newBodyLine is the line of server.max_waiting_bodies, nil when that is off. One
// CPU stays free of large bodies, for the checks of all other calls.
func newBodyLine(cfg config.ServerConfig) *middleware.BodyLine {
	if cfg.MaxWaitingBodies <= 0 {
		return nil
	}
	places := max(runtime.GOMAXPROCS(0)-1, 1)
	slog.Info("large request bodies wait for their turn", "decoded_at_once", places, "max_waiting", cfg.MaxWaitingBodies)
	return middleware.NewBodyLine(places, cfg.MaxWaitingBodies, cfg.MaxInFlightCeiling())
}

// listsOf names the API whose lists the body of r has, see middleware.RoomForEntries.
// It is "" for a call that is no model call, token-count call, or batch of them.
func listsOf(r *http.Request) string {
	switch path := r.URL.Path; {
	case r.Method != http.MethodPost || r.Body == nil:
		return ""
	case isModelCallPath(path), path == "/v1/batches":
		return path
	case path == "/v1/count_tokens":
		return "/v1/chat/completions"
	case path == "/v1/messages/count_tokens":
		return "/v1/messages"
	case strings.HasPrefix(path, middleware.GenAIRoot+"/") && isGenAIListAction(path):
		return middleware.GenAIRoot
	default:
		return ""
	}
}

func isGenAIListAction(path string) bool {
	lower := strings.ToLower(path)
	return strings.HasSuffix(lower, "generatecontent") ||
		strings.HasSuffix(lower, ":counttokens") ||
		strings.HasSuffix(lower, ":embedcontent")
}

// waitToDecode reads the body of a model call, gets the room that its list entries
// need, and holds it until its turn in line comes. It goes in front of the metadata
// checks and the handlers, which decode it, and behind KeyAuth and
// MaxInFlightBodyBytes: a caller without a valid key takes no turn, and a body has
// its room before it is read. A nil line lets every body through. What a handler or a
// check refuses without the line, it refuses with it.
func waitToDecode(line *middleware.BodyLine, maxBodySize int64, checks func(*http.Request) middleware.CallerChecks) func(http.Handler) http.Handler {
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			lists := listsOf(r)
			if lists == "" {
				next.ServeHTTP(w, r)
				return
			}
			if headerMetadataError(r, make(map[string]struct{})) != nil {
				next.ServeHTTP(w, r)
				return
			}
			limit := bodyReadLimit(maxBodySize)
			if r.URL.Path == "/v1/batches" {
				limit = maxBatchBodySize
			}
			raw, err := peekBody(r, limit)
			if err != nil {
				r.Body = &unreadBody{Closer: r.Body, err: err}
				next.ServeHTTP(w, r)
				return
			}
			r.Body.Close()
			if int64(len(raw)) > limit {
				next.ServeHTTP(w, r) // the handler refuses it for its size
				return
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
