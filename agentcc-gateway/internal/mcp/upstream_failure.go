package mcp

import (
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"strings"
	"syscall"

	"github.com/futureagi/agentcc-gateway/internal/mcp/contentbounds"
	"github.com/futureagi/agentcc-gateway/internal/mcp/egress"
	"github.com/futureagi/agentcc-gateway/internal/mcp/upstream/ratelimit"
	"github.com/futureagi/agentcc-gateway/internal/mcp/upstream/wire"
	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

// upstream_failure.go says how an MCP server failed, for a server's last_error
// and for the log. What the server itself wrote is not the gateway's to pass on.
// So the words are not the error's text with something taken out: they are
// chosen here by what the error is, and an error that nothing here knows is only
// "failed".
//
// The backend rebuilds a last_error from the same words before a member reads
// it (agentcc/services/mcp_server_health.py): new words need a line there too.

// OwnError is an error whose whole text is the gateway's own fixed sentence, so
// it can be shown as it is.
type OwnError string

func (e OwnError) Error() string { return string(e) }

// errProtocolVersion is a server that chose a protocol version the gateway does
// not speak.
var errProtocolVersion = errors.New("the server chose a protocol version that the gateway does not speak")

// stepError is a failure of one step with a server, such as "tools/list".
type stepError struct {
	step string
	err  error
}

func (e *stepError) Error() string { return e.step + ": " + e.err.Error() }
func (e *stepError) Unwrap() error { return e.err }

// AtStep is err, a failure of step. step is the gateway's own word.
func AtStep(step string, err error) error { return &stepError{step: step, err: err} }

// faultError keeps the kind of a network fault beside an error whose causes
// were replaced when its address was removed.
type faultError struct {
	kind string
	error
}

func (e *faultError) Unwrap() error { return e.error }

// withFault is shown, with the kind of network fault that raw is.
func withFault(raw, shown error) error {
	if kind := networkFault(raw); kind != "" {
		return &faultError{kind: kind, error: shown}
	}
	return shown
}

// UpstreamFailure is err, a server's failure to connect or to list, for
// last_error: the step that failed, the scheme and host of address, and what
// happened.
func UpstreamFailure(err error, address string) string {
	if own := ownSentence(err); own != "" {
		return own
	}
	step := failedStep(err)
	if step == "" {
		step = "connect"
	}
	if host := schemeAndHost(address); host != "" {
		step += " " + host
	}
	return step + ": " + failureWords(err)
}

// loggedFailure is the same for a log line, which names the server and the step
// itself.
func loggedFailure(err error) string {
	if own := ownSentence(err); own != "" {
		return own
	}
	if step := failedStep(err); step != "" {
		return step + ": " + failureWords(err)
	}
	return failureWords(err)
}

// ownSentence is the gateway's own refusal that err is, or "".
func ownSentence(err error) string {
	var denial *Denial
	if errors.As(err, &denial) {
		if denial.Code == "auth_required" {
			return credentialSentence(denial)
		}
		return "refused by the gateway (" + denial.Code + ")"
	}
	var own OwnError
	if errors.As(err, &own) {
		return string(own)
	}
	// An error of another package that has its own fixed sentence, or "".
	var said interface{ OwnWords() string }
	if errors.As(err, &said) {
		return said.OwnWords()
	}
	return ""
}

func failedStep(err error) string {
	var step *stepError
	if errors.As(err, &step) {
		return step.step
	}
	var rpc *rpcFailureError
	if errors.As(err, &rpc) {
		return rpc.method
	}
	return ""
}

// failureWords says what happened, by what err is.
func failureWords(err error) string {
	var (
		status  *HTTPStatusError
		stream  *wire.StatusError
		rpc     *rpcFailureError
		limited *ratelimit.Error
		refused *egress.RefusedError
		fault   *faultError
		bounds  *contentbounds.Error
	)
	switch {
	case errors.As(err, &status):
		return fmt.Sprintf("http %d", status.Status)
	case errors.As(err, &stream) && stream.Status != http.StatusOK:
		return fmt.Sprintf("http %d", stream.Status)
	case errors.Is(err, errSessionNotFound), errors.Is(err, wire.ErrSessionGone):
		return "http 404"
	case errors.As(err, &rpc):
		// The specification reserves these codes. Any other number is the
		// server's own.
		if rpc.code >= -32768 && rpc.code <= -32000 {
			return fmt.Sprintf("JSON-RPC error %d", rpc.code)
		}
		return "JSON-RPC error"
	case errors.As(err, &limited):
		return "rate limited"
	case errors.As(err, &refused):
		return refused.Error() // the gateway's words, without the address
	case errors.Is(err, egress.ErrRedirectScheme), errors.Is(err, netguard.ErrRedirectRefused):
		return "redirect refused"
	case errors.Is(err, egress.ErrTooManyRedirects), errors.Is(err, errTooManyRedirects):
		return "too many redirects"
	case errors.Is(err, wire.ErrTooLarge), errors.Is(err, ErrResultTooLarge), errors.Is(err, ErrUpstreamMessageTooLarge):
		return "the answer is too large"
	case errors.Is(err, errProtocolVersion):
		return "the gateway does not speak its protocol version"
	case errors.As(err, &fault):
		return fault.kind
	}
	if kind := networkFault(err); kind != "" {
		return kind
	}
	switch {
	case errors.Is(err, wire.ErrSessionClosed), errors.Is(err, errStdioUpstreamExited), errors.Is(err, errStdioTransportClosed):
		return "connection closed"
	case errors.Is(err, errUndecodable), errors.Is(err, wire.ErrNoAnswer), errors.As(err, &bounds), errors.As(err, &stream):
		return "no readable answer"
	}
	return "failed"
}

// networkFault is the kind of network fault that err is, or "".
func networkFault(err error) string {
	var (
		timeout net.Error
		dns     *net.DNSError
		cert    *tls.CertificateVerificationError
		record  tls.RecordHeaderError
		alert   tls.AlertError
	)
	switch {
	case errors.Is(err, context.DeadlineExceeded), errors.As(err, &timeout) && timeout.Timeout():
		return "timed out"
	case errors.As(err, &dns):
		return "no such host"
	case errors.Is(err, syscall.ECONNREFUSED):
		return "connection refused"
	case errors.Is(err, syscall.EHOSTUNREACH), errors.Is(err, syscall.ENETUNREACH):
		return "network unreachable"
	case errors.As(err, &cert):
		return "certificate not accepted"
	case errors.As(err, &record), errors.As(err, &alert):
		return "TLS failed"
	case errors.Is(err, syscall.ECONNRESET), errors.Is(err, syscall.EPIPE),
		errors.Is(err, io.EOF), errors.Is(err, io.ErrUnexpectedEOF), errors.Is(err, net.ErrClosed):
		return "connection closed"
	}
	return ""
}

// schemeAndHost is all of a server's address that can be shown: the path, the
// query and the user part can be a credential. It is "" for an address with an
// "@" behind its host, since where the user part of such an address was meant
// to end is not certain.
func schemeAndHost(address string) string {
	u, err := url.Parse(address)
	if err != nil || u.Host == "" || strings.Contains(u.Path+u.RawQuery+u.Fragment, "@") {
		return ""
	}
	return u.Scheme + "://" + u.Host
}
