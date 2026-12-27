package common

import (
	"context"
	"errors"
	"io"
	"mime"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// DoStream sends req as client.Do does, for an answer that is streamed.
// client.Timeout then bounds the wait for the answer to begin, from there that for
// its first event, and each wait for more of it, where client.Do ends the whole
// answer at it, also one that still arrives. What the provider sends only to keep
// the connection open is no event (KeepsAlive), but any other is, whether the
// gateway knows its form or not. The body reports its waits to the request's own
// limit too (models.WithStreamLimit). Every adapter sends its streamed calls with
// it.
func DoStream(client *http.Client, req *http.Request) (*http.Response, error) {
	if client.Timeout <= 0 {
		resp, err := client.Do(req)
		if err == nil {
			resp.Body = &streamBody{ReadCloser: resp.Body, ctx: req.Context(), cancel: func() {}, events: answer.NewEvents(req.Context(), eventsOf(resp))}
		}
		return resp, err
	}
	ctx, cancel := models.WithStreamLimit(req.Context(), client.Timeout)
	unbounded := *client
	unbounded.Timeout = 0
	resp, err := unbounded.Do(req.WithContext(ctx))
	if err != nil {
		cancel()
		return resp, err
	}
	models.StreamOpened(ctx)
	kind := eventsOf(resp)
	body := &streamBody{ReadCloser: resp.Body, ctx: ctx, cancel: cancel, begins: anyByte, events: answer.NewEvents(ctx, kind)}
	if kind == "text/event-stream" {
		body.begins = new(firstEvent).in
	}
	resp.Body = body
	return resp, nil
}

// eventsOf is the media type of resp, empty when its bytes are encoded.
func eventsOf(resp *http.Response) string {
	if resp.Header.Get("Content-Encoding") != "" {
		return ""
	}
	kind, _, _ := mime.ParseMediaType(resp.Header.Get("Content-Type"))
	return kind
}

// StreamFailed reports whether err, which ended the stream of ctx, is for the caller of the
// adapter. When ctx has ended, the server knows it, but not that the stream has waited for
// memory until then.
func StreamFailed(ctx context.Context, err error) bool {
	return ctx.Err() == nil || errors.Is(ctx.Err(), context.DeadlineExceeded) && answer.HasWaited(err)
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
	b.events.Next()
	models.StreamWait(b.ctx)
	n, err := b.ReadCloser.Read(p)
	models.StreamGot(b.ctx, n > 0)
	if n > 0 && b.begins != nil && b.begins(p[:n]) {
		b.begins = nil
		models.StreamStarted(b.ctx)
	}
	if noRoom := b.events.Arrived(b.ctx, p[:n]); noRoom != nil {
		return 0, noRoom
	}
	return n, b.events.Failed(err)
}

func (b *streamBody) Close() error {
	defer b.events.Close() // it can wait for a read that ends with ctx
	defer b.cancel()
	return b.ReadCloser.Close()
}
