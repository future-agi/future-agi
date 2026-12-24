package common

import (
	"context"
	"io"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// DoStream sends req as client.Do does, for an answer that is streamed.
// client.Timeout then bounds the wait for the answer to begin (models.StreamOpened)
// and each wait for more of it, where client.Do ends the whole answer at it, also
// one that still arrives. The body reports its waits to the request's own limit too
// (models.WithStreamLimit). Every adapter sends its streamed calls with it.
func DoStream(client *http.Client, req *http.Request) (*http.Response, error) {
	if client.Timeout <= 0 {
		resp, err := client.Do(req)
		if err == nil {
			resp.Body = &streamBody{ReadCloser: resp.Body, ctx: req.Context(), cancel: func() {}}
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
	resp.Body = &streamBody{ReadCloser: resp.Body, ctx: ctx, cancel: cancel}
	return resp, nil
}

// streamBody is the body of a streamed answer. Its reads say when they wait for
// the provider, which is what the limits on a stream measure.
type streamBody struct {
	io.ReadCloser
	ctx    context.Context
	cancel context.CancelFunc
}

func (b *streamBody) Read(p []byte) (int, error) {
	models.StreamWait(b.ctx)
	n, err := b.ReadCloser.Read(p)
	models.StreamGot(b.ctx, n > 0)
	return n, err
}

func (b *streamBody) Close() error {
	defer b.cancel()
	return b.ReadCloser.Close()
}
