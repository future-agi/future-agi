package common

import (
	"io"
	"net/http"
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
