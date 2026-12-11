package common

import (
	"errors"
	"io"
	"net/http"
	"net/url"
	"time"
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

// unsentRequest is NativeRelayFailure's text for an error that names no
// cause it can report.
const unsentRequest = "the request could not be sent"

// NativeRelayFailure is the text a native relay reports for err, the error of
// a call that got no response from the upstream. http.Client.Do returns it as
// a *url.Error, whose text quotes the whole URL called, and a base URL's path
// or query can hold a credential. This is the cause that error wraps instead,
// such as "dial tcp 127.0.0.1:1: connect: connection refused", which names at
// most the host and port dialed. An error with no *url.Error in it, or one
// with no cause, is reported as unsentRequest.
func NativeRelayFailure(err error) string {
	var urlErr *url.Error
	if !errors.As(err, &urlErr) || urlErr.Err == nil {
		return unsentRequest
	}
	cause := urlErr.Err
	for errors.As(cause, &urlErr) {
		if urlErr.Err == nil {
			return unsentRequest
		}
		cause = urlErr.Err
	}
	return cause.Error()
}

// ReadNativeRelayResponse returns only the status for a provider rejection.
// The relay does not need the body to map it to a protocol-specific error.
func ReadNativeRelayResponse(resp *http.Response, label string) ([]byte, int, error) {
	defer resp.Body.Close()
	if resp.StatusCode < http.StatusOK || resp.StatusCode >= http.StatusMultipleChoices {
		return nil, resp.StatusCode, nil
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, 10*1024*1024))
	if err != nil {
		return nil, resp.StatusCode, ReadError(err, resp.StatusCode, label)
	}
	return body, resp.StatusCode, nil
}
