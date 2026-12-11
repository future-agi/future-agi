package common

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"io"
	"net"
	"net/http"
	"os"
	"syscall"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

type nativeRelayTransport struct {
	base http.RoundTripper
}

func (t nativeRelayTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	resp, err := t.base.RoundTrip(req)
	if resp != nil && resp.StatusCode >= http.StatusMultipleChoices && resp.StatusCode < http.StatusBadRequest {
		// The native relay needs the status, not a destination. http.Client
		// parses Location before it calls CheckRedirect.
		resp.Header.Del("Location")
	}
	return resp, err
}

// NewNativeRelayClient shares the provider's connection pool but returns the
// first response so the relay can map the provider's own status.
func NewNativeRelayClient(transport http.RoundTripper, timeout time.Duration) *http.Client {
	if transport == nil {
		transport = http.DefaultTransport
	}
	return &http.Client{
		Transport: nativeRelayTransport{base: transport},
		Timeout:   timeout,
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
}

// The fixed set of texts NativeRelayFailure and RelayReadFailure report: one
// for each kind of failure they tell apart; RelayRequestNotSent for any other
// failure of a call that got no response; and RelayResponseIncomplete for any
// other failure to read what an upstream sent after its status. They return
// nothing else.
const (
	RelayTimedOut           = "timed out"
	RelayConnectionRefused  = "connection refused"
	RelayConnectionReset    = "connection reset"
	RelayHostNotFound       = "host not found"
	RelayHostLookupFailed   = "host lookup failed"
	RelayTLSHandshakeFailed = "TLS handshake failed"
	RelayInvalidAddress     = "invalid address"
	RelayRequestNotSent     = "the request could not be sent"
	RelayEventTooLarge      = "a stream event was too large"
	RelayResponseIncomplete = "the response ended early"
)

// NativeRelayFailure is the text a relay reports for err, the error of a call
// that got no response from the upstream: one of the Relay constants above,
// naming the kind of failure, and none of err's own text. http.Client.Do
// returns a *url.Error, whose text quotes the whole URL called. Its cause can
// name the host and port dialed, and when url.Parse read part of a base URL's
// userinfo as the host and port (a password with a '/' in it, say), it names
// those pieces of the userinfo. Any of them can hold a credential.
func NativeRelayFailure(err error) string {
	var netErr net.Error
	var dnsErr *net.DNSError
	var addrErr *net.AddrError
	switch {
	case err == nil:
		return RelayRequestNotSent
	case errors.Is(err, context.DeadlineExceeded) || errors.Is(err, os.ErrDeadlineExceeded) ||
		(errors.As(err, &netErr) && netErr.Timeout()):
		return RelayTimedOut
	case errors.Is(err, syscall.ECONNREFUSED):
		return RelayConnectionRefused
	case errors.Is(err, syscall.ECONNRESET):
		return RelayConnectionReset
	case errors.As(err, &dnsErr):
		if dnsErr.IsNotFound {
			return RelayHostNotFound
		}
		return RelayHostLookupFailed
	case tlsFailure(err):
		return RelayTLSHandshakeFailed
	case errors.As(err, &addrErr):
		return RelayInvalidAddress
	}
	return RelayRequestNotSent
}

// tlsFailure reports whether err is a failed TLS handshake: a certificate the
// client could not verify, an alert from the server, or an answer that is not
// TLS at all.
func tlsFailure(err error) bool {
	var verification *tls.CertificateVerificationError
	var record tls.RecordHeaderError
	var alert tls.AlertError
	var unknownAuthority x509.UnknownAuthorityError
	var hostname x509.HostnameError
	var invalid x509.CertificateInvalidError
	return errors.As(err, &verification) || errors.As(err, &record) || errors.As(err, &alert) ||
		errors.As(err, &unknownAuthority) || errors.As(err, &hostname) || errors.As(err, &invalid)
}

// RelayReadFailure is the text a relay reports for err, a failure to read what
// an upstream sent after its status: one of the Relay constants above, and
// none of err's own text, as NativeRelayFailure gives it. A stream event over
// streaming.MaxEventBytes is RelayEventTooLarge. Any failure of no kind told
// apart, such as a body that ends before its length or an HTTP/2 stream
// reset, is RelayResponseIncomplete: the request was sent and answered, so
// RelayRequestNotSent would not describe it.
func RelayReadFailure(err error) string {
	if errors.Is(err, streaming.ErrEventTooLarge) {
		return RelayEventTooLarge
	}
	if kind := NativeRelayFailure(err); kind != RelayRequestNotSent {
		return kind
	}
	return RelayResponseIncomplete
}

// RelayReadError is the error for err, a failure to read what a relayed
// upstream sent after its status: the body of an answer, or the rest of a
// stream. what names it, such as "anthropic response" or "assistants
// stream". It has the status, type and code ReadError gives the same failure,
// and names the kind of failure only (see RelayReadFailure): a read error's
// own text names the connection's two addresses, and the remote one can be
// pieces of a base URL's userinfo that url.Parse read as a host and a port.
func RelayReadError(err error, status int, what string) *models.APIError {
	if timedOut(err) {
		return models.ErrGatewayTimeout("reading " + what + " timed out")
	}
	return models.ErrUpstreamProvider(status, what+" could not be read: "+RelayReadFailure(err))
}

// ReadNativeRelayResponse returns only the status for a provider rejection.
// The relay does not need the body to map it to a protocol-specific error.
// what names the answer for a failed read (see RelayReadError).
func ReadNativeRelayResponse(resp *http.Response, what string) ([]byte, int, error) {
	defer resp.Body.Close()
	if resp.StatusCode < http.StatusOK || resp.StatusCode >= http.StatusMultipleChoices {
		return nil, resp.StatusCode, nil
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, 10*1024*1024))
	if err != nil {
		return nil, resp.StatusCode, RelayReadError(err, resp.StatusCode, what)
	}
	return body, resp.StatusCode, nil
}
