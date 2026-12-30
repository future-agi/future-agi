package observedcatalog

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"syscall"
	"testing"
	"time"
)

type roundTripper func(*http.Request) (*http.Response, error)

func (f roundTripper) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

// useTransport makes sinks built during the test send through rt.
func useTransport(t *testing.T, rt http.RoundTripper) {
	t.Helper()
	previous := http.DefaultTransport
	t.Cleanup(func() { http.DefaultTransport = previous })
	http.DefaultTransport = rt
}

// Endpoint identity and scheme errors are configuration failures and must stop
// the consumer; an unreachable server is an outage and must be retried.
func TestSinkTransportFailureClassification(t *testing.T) {
	tlsServer := httptest.NewTLSServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	defer tlsServer.Close()
	plainServer := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	defer plainServer.Close()
	closed := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	closedURL := closed.URL
	closed.Close()
	mismatch := tlsServer.Client().Transport.(*http.Transport).Clone()
	mismatch.TLSClientConfig.ServerName = "trajectdb.mismatch.invalid"
	fail := func(err error) http.RoundTripper {
		return roundTripper(func(r *http.Request) (*http.Response, error) {
			_ = r.Body.Close()
			return nil, err
		})
	}

	for _, tc := range []struct {
		name      string
		url       string
		transport http.RoundTripper
		wantRetry bool
	}{
		{"untrusted certificate", tlsServer.URL, nil, false},
		{"hostname mismatch", tlsServer.URL, mismatch, false},
		{"HTTPS to plain HTTP", strings.Replace(plainServer.URL, "http://", "https://", 1), nil, false},
		{"certificate refused mid-way", "https://trajectdb.invalid", fail(&tls.CertificateVerificationError{Err: x509.UnknownAuthorityError{}}), false},
		{"connection refused", closedURL, nil, true},
		{"connection reset", "https://trajectdb.invalid", fail(syscall.ECONNRESET), true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if tc.transport != nil {
				useTransport(t, tc.transport)
			}
			err := newTestSink(t, TrajectDBConfig{URL: tc.url, Timeout: 2 * time.Second}).Insert(context.Background(), testBatch(t))
			var transient transientFailure
			if err == nil || !strings.Contains(err.Error(), "TrajectDB request failed") || errors.As(err, &transient) != tc.wantRetry {
				t.Fatalf("Insert: %v (retryable=%t)", err, errors.As(err, &transient))
			}
			if strings.Contains(err.Error(), tc.url) || strings.Contains(err.Error(), "127.0.0.1") {
				t.Fatalf("error exposes the endpoint: %v", err)
			}
		})
	}
}
