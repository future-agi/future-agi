package openai

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptrace"
	"strings"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// closedIdleConnWindow is the maximum time after writing a request on a reused
// connection within which an immediate transport error is treated as an
// already-closed idle connection rather than a request the upstream took.
const closedIdleConnWindow = time.Second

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
	var reused atomic.Bool
	var wroteAt atomic.Pointer[time.Time]
	trace := &httptrace.ClientTrace{
		GotConn: func(info httptrace.GotConnInfo) { reused.Store(info.Reused) },
		WroteRequest: func(info httptrace.WroteRequestInfo) {
			if info.Err == nil {
				now := time.Now()
				wroteAt.Store(&now)
			}
		},
	}
	resp, err := call(req.WithContext(httptrace.WithClientTrace(req.Context(), trace)))
	if err == nil || req.Context().Err() != nil || !isPreResponseTransportError(err) || req.GetBody == nil {
		return resp, err
	}
	// Only repeat transparently when the request was never written, or when a
	// reused idle connection failed immediately. A request written on a fresh
	// connection (or on a reused connection that worked before dropping) may
	// have been executed by the upstream, so surface the error to the gateway's
	// attempt accounting and retry layer instead of sending an uncounted repeat.
	if at := wroteAt.Load(); at != nil && (!reused.Load() || time.Since(*at) > closedIdleConnWindow) {
		return resp, err
	}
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
