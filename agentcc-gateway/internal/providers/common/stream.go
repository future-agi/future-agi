package common

import (
	"context"
	"io"
	"mime"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// StreamBuffer is how much of a stream an adapter reads at first. It is small, so that a relay
// that waits for its turn often still reads often, and the provider does not see a client that
// has stopped.
const StreamBuffer = 16 << 10

// DoStream sends req as client.Do does, for an answer that is streamed.
// client.Timeout then bounds the wait for the answer to begin, from there that for
// its first event, and each wait for more of it, where client.Do ends the whole
// answer at it, also one that still arrives. What the provider sends only to keep
// the connection open is no event (KeepsAlive), but any other is, whether the
// gateway knows its form or not. The body reports its waits to the request's own
// limit too (models.WithStreamLimit). Every adapter sends its streamed calls with
// it.
func DoStream(client *http.Client, req *http.Request) (*http.Response, error) {
	limit := client.Timeout
	// An explicit per-model or caller timeout (already clamped to
	// server.max_request_timeout) raises the stream idle/startup ceiling above a
	// shorter provider default (e.g. OpenAI 60s, Anthropic/Gemini/Bedrock 120s).
	// Calls without an explicit timeout keep client.Timeout unchanged.
	if limit > 0 {
		if explicit, ok := models.ExplicitTimeout(req.Context()); ok && explicit > limit {
			limit = explicit
		}
	}
	if limit <= 0 {
		resp, err := client.Do(req)
		if err == nil {
			ctx, cancel := context.WithCancel(req.Context())
			resp.Body = &streamBody{ReadCloser: resp.Body, ctx: ctx, cancel: cancel, events: eventsOf(ctx, kindOf(resp))}
		}
		return resp, err
	}
	ctx, cancel := models.WithStreamLimit(req.Context(), limit)
	unbounded := *client
	unbounded.Timeout = 0
	resp, err := unbounded.Do(req.WithContext(ctx))
	if err != nil {
		cancel()
		return resp, err
	}
	models.StreamOpened(ctx)
	kind := kindOf(resp)
	body := &streamBody{ReadCloser: resp.Body, ctx: ctx, cancel: cancel, begins: anyByte, events: eventsOf(ctx, kind)}
	if kind == "text/event-stream" {
		body.begins = new(firstEvent).in
	}
	resp.Body = body
	return resp, nil
}

// eventsOf counts the events of a stream. The limits of its call rest while it waits.
func eventsOf(ctx context.Context, kind string) *answer.Events {
	return answer.NewEvents(ctx, kind, func() func() { return models.StreamPaused(ctx) })
}

// kindOf is the media type of resp, empty when its bytes are encoded.
func kindOf(resp *http.Response) string {
	if resp.Header.Get("Content-Encoding") != "" {
		return ""
	}
	kind, _, _ := mime.ParseMediaType(resp.Header.Get("Content-Type"))
	return kind
}

// anyByte is the begin of a stream that is not one of server-sent events.
func anyByte([]byte) bool { return true }

// streamBody is the body of a streamed answer. Its reads say when they wait for
// the provider, which is what the limits on a stream measure. A large event waits for
// memory in them, and that is no wait for the provider.
type streamBody struct {
	io.ReadCloser
	ctx    context.Context
	cancel context.CancelFunc
	// begins reports whether the stream begins with these bytes, for the limit
	// of ctx. Nil once it has, or when ctx has only the request's limit.
	begins func(p []byte) bool
	events *answer.Events
}

func (b *streamBody) Read(p []byte) (int, error) {
	if err := b.events.Next(b.ctx); err != nil {
		return 0, err
	}
	models.StreamWait(b.ctx)
	n, err := b.ReadCloser.Read(b.events.UpTo(p))
	models.StreamGot(b.ctx, n > 0)
	if n > 0 && b.begins != nil && b.begins(p[:n]) {
		b.begins = nil
		models.StreamStarted(b.ctx)
	}
	if noRoom := b.events.Arrived(b.ctx, p[:n]); noRoom != nil {
		return 0, noRoom // the reader decodes what it gets, also beside an error
	}
	return n, b.events.Failed(err)
}

func (b *streamBody) Close() error {
	defer b.events.Close() // a read that waits for memory ends with ctx
	defer b.cancel()
	return b.ReadCloser.Close()
}
