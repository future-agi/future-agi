package openai

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"strings"
	"syscall"
)

// do is the dispatch point for every OpenAI-compatible route, including
// OpenRouter and Azure v1 endpoints. Apply config defaults after per-call
// headers are set and before handing the request to the HTTP client, retrying
// once on a fresh connection after a pre-response transport error (e.g. HTTP/2 GOAWAY).
func (p *Provider) do(req *http.Request) (*http.Response, error) {
	p.headers.Apply(req)
	resp, err := p.httpClient.Do(req)
	if err == nil || req.Context().Err() != nil || !isPreResponseTransportError(err) || req.GetBody == nil {
		return resp, err
	}
	slog.Warn("retrying upstream request once after pre-response transport error",
		"provider", p.id, "error", err)
	p.httpClient.CloseIdleConnections()
	retryBody, bodyErr := req.GetBody()
	if bodyErr != nil {
		return nil, err
	}
	retryReq := req.Clone(req.Context())
	retryReq.Body = retryBody
	retryReq.Close = true
	return p.httpClient.Do(retryReq)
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
