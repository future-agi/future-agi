package common

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"io"
	"net"
	"net/url"
	"os"
	"syscall"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// TimedOut reports whether a failed provider call ran out of time, rather than
// failing for a reason the upstream chose.
//
// Two clocks can end a call and only one of them shows up on ctx. The
// request's own deadline does. The provider's http.Client.Timeout does not: it
// aborts the call and leaves ctx untouched, so err is the only evidence the
// second clock expired. A caller that asks ctx alone therefore reads a
// provider ceiling as an upstream failure and answers 502.
//
// This classifies; it does not stop a retry. Both SDKs retry 504 as readily as
// 502, this gateway's own retry and failover lists hold both, and the
// Anthropic stream-start loop retries either. What a correct status buys is the
// ability to tell a timeout from an upstream failure — in a log, in a metric,
// and in a client that chooses to treat them differently. Suppressing the
// duplicate work needs a retry policy that excludes timeouts, which is a
// separate change.
func TimedOut(ctx context.Context, err error) bool {
	return ctx.Err() != nil || timedOut(err)
}

// ReadTimedOut reports whether an error alone indicates a timeout.
func ReadTimedOut(err error) bool {
	return timedOut(err)
}

// timedOut asks the error alone, which is all there is to ask once a response
// has started: a body or a stream that stalls fails on a deadline the error
// carries, and the request context may still be live.
func timedOut(err error) bool {
	if errors.Is(err, context.DeadlineExceeded) || errors.Is(err, os.ErrDeadlineExceeded) {
		return true
	}
	var netErr net.Error
	return errors.As(err, &netErr) && netErr.Timeout()
}

// ReadError classifies a failure to read a provider's response.
//
// The call that produced it already returned headers, so the earlier
// classification at the Do boundary never sees this one. A body or stream that
// stalls until a deadline is a timeout, and reporting it as an upstream
// failure makes it a 502 that an SDK retries — on a request that has already
// spent its budget.
func ReadError(err error, status int, label string) *models.APIError {
	if timedOut(err) {
		return models.ErrGatewayTimeout(label + " timed out")
	}
	return models.ErrUpstreamProvider(status, fmt.Sprintf("%s: %s", label, readCause(err)))
}

// readCause is the text of a read failure. A failure of the connection is
// named by its category (TransportCause): its text can carry the upstream's
// URL or address. Any other failure, such as an event over the size limit, a
// short body or a canceled read, keeps its own text, which names neither.
func readCause(err error) string {
	var urlErr *url.Error
	var netErr net.Error
	var opErr *net.OpError
	var dnsErr *net.DNSError
	if errors.As(err, &urlErr) || errors.As(err, &netErr) || errors.As(err, &opErr) ||
		errors.As(err, &dnsErr) || errors.Is(err, io.ErrUnexpectedEOF) ||
		errors.Is(err, syscall.ECONNRESET) || errors.Is(err, syscall.ECONNREFUSED) {
		return TransportCause(err)
	}
	return err.Error()
}

// TransportCause maps a provider transport or read error to a fixed failure
// category so neither the configured URL nor any dial address or userinfo
// reaches the caller or request logs.
func TransportCause(err error) string {
	if err == nil {
		return ""
	}
	for {
		var urlErr *url.Error
		if errors.As(err, &urlErr) && urlErr.Err != nil {
			err = urlErr.Err
			continue
		}
		break
	}
	switch {
	case errors.Is(err, context.Canceled):
		return "request canceled"
	case timedOut(err):
		return "upstream request timed out"
	case errors.Is(err, io.EOF), errors.Is(err, io.ErrUnexpectedEOF):
		return "upstream connection closed"
	case errors.Is(err, syscall.ECONNREFUSED):
		return "connection refused"
	case errors.Is(err, syscall.ECONNRESET):
		return "connection reset"
	case errors.Is(err, syscall.EHOSTUNREACH), errors.Is(err, syscall.ENETUNREACH):
		return "host unreachable"
	}
	var dnsErr *net.DNSError
	if errors.As(err, &dnsErr) {
		return "DNS lookup failed"
	}
	var unknownAuth x509.UnknownAuthorityError
	var hostErr x509.HostnameError
	var certInvalid x509.CertificateInvalidError
	var tlsRecord tls.RecordHeaderError
	if errors.As(err, &unknownAuth) || errors.As(err, &hostErr) || errors.As(err, &certInvalid) || errors.As(err, &tlsRecord) {
		return "TLS handshake failed"
	}
	return "upstream connection failed"
}
