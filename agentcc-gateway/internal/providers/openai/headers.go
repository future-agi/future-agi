package openai

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"strings"
	"syscall"

	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// do is the dispatch point for every OpenAI-compatible route, including
// OpenRouter and Azure v1 endpoints. Apply config defaults after per-call
// headers are set and before handing the request to the HTTP client, retrying
// once on a fresh connection after a pre-response transport error (e.g. HTTP/2 GOAWAY).
func (p *Provider) do(req *http.Request) (*http.Response, error) {
	return p.send(req, func(req *http.Request) (*http.Response, error) {
		return p.httpClient.Do(req)
	})
}

// doStream is do for an answer that is streamed (common.DoStream).
func (p *Provider) doStream(req *http.Request) (*http.Response, error) {
	return p.send(req, func(req *http.Request) (*http.Response, error) {
		return common.DoStream(p.httpClient, req)
	})
}

func (p *Provider) send(req *http.Request, call func(*http.Request) (*http.Response, error)) (*http.Response, error) {
	p.headers.Apply(req)
	resp, err := call(req)
	if err == nil || req.Context().Err() != nil || !isPreResponseTransportError(err) || req.GetBody == nil {
		return resp, err
	}
	// Every route relies on this one repeat, whether the connection was fresh or
	// reused and however long the upstream had the request. The upstream may have
	// worked on it: when the repeat ends without an answer too, the server counts
	// the attempt as sent (dispatchMarks.earlier).
	//
	// The log names the kind of failure only: err quotes the whole URL
	// called, and its cause the host and port dialed, any of which can hold
	// a piece of the base URL's credentials.
	slog.Warn("retrying upstream request once after pre-response transport error",
		"provider", p.id, "error", common.NativeRelayFailure(err))
	p.httpClient.CloseIdleConnections()
	retryBody, bodyErr := req.GetBody()
	if bodyErr != nil {
		return nil, err
	}
	retryReq := req.Clone(req.Context())
	retryReq.Body = retryBody
	retryReq.Close = true
	return call(retryReq)
}

func isPreResponseTransportError(err error) bool {
	if err == nil {
		return false
	}
	if errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) {
		return false
	}
	if errors.Is(err, io.EOF) ||
		errors.Is(err, io.ErrUnexpectedEOF) ||
		errors.Is(err, syscall.ECONNRESET) ||
		errors.Is(err, syscall.ECONNREFUSED) ||
		errors.Is(err, syscall.EPIPE) {
		return true
	}
	msg := err.Error()
	return strings.Contains(msg, "GOAWAY") ||
		strings.Contains(msg, "server sent GOAWAY") ||
		strings.Contains(msg, "connection reset by peer") ||
		strings.Contains(msg, "broken pipe") ||
		strings.Contains(msg, "http2: client connection lost") ||
		strings.Contains(msg, "http2: server closed idle connection")
}
