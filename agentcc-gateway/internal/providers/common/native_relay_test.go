package common

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"os"
	"slices"
	"strings"
	"syscall"
	"testing"
)

// relayFailures is the fixed set of texts NativeRelayFailure reports.
var relayFailures = []string{
	RelayTimedOut,
	RelayConnectionRefused,
	RelayConnectionReset,
	RelayHostNotFound,
	RelayHostLookupFailed,
	RelayTLSHandshakeFailed,
	RelayInvalidAddress,
	RelayRequestNotSent,
}

// relayPathKey is shaped like an Anthropic key, for a base URL's path.
var relayPathKey = "sk-ant-" + strings.Repeat("Ab3", 13) + "Z"

// url.Parse reads a base URL whose password holds a '/' with the userinfo's
// head as the host and the port: relayUser and relayPassword.
const (
	relayUser     = "native-relay-user"
	relayPassword = "424242424"
)

// relayResolver is the DNS server the lookup errors below name.
const relayResolver = "10.0.0.53"

// relayURLPieces are the parts of the URLs called below that a reported
// failure must not hold: the path's key and its other segments, the
// userinfo's pieces, the hosts, IP addresses and ports dialed, and the URL
// syntax around them.
var relayURLPieces = []string{
	relayPathKey, "/v1/messages",
	relayUser, relayPassword,
	"127.0.0.1", ":1", relayResolver, ":53",
	"://", "@",
}

// rawTexts are err's own text and, when err holds a *url.Error, the text of
// the cause that error wraps.
func rawTexts(err error) []string {
	if err == nil {
		return nil
	}
	texts := []string{err.Error()}
	var urlErr *url.Error
	if errors.As(err, &urlErr) && urlErr.Err != nil {
		texts = append(texts, urlErr.Err.Error())
	}
	return texts
}

// assertFixedFailure checks that got, what NativeRelayFailure reported for
// err, is want, one of relayFailures, and holds no piece of the URL called
// and none of err's own text.
func assertFixedFailure(t *testing.T, got, want string, err error) {
	t.Helper()
	if !slices.Contains(relayFailures, want) {
		t.Fatalf("want %q is not one of the fixed texts", want)
	}
	if got != want {
		t.Errorf("NativeRelayFailure = %q, want %q", got, want)
	}
	for _, piece := range relayURLPieces {
		if strings.Contains(got, piece) {
			t.Errorf("NativeRelayFailure = %q, holds %q from the URL called", got, piece)
		}
	}
	for _, raw := range rawTexts(err) {
		if strings.Contains(got, raw) {
			t.Errorf("NativeRelayFailure = %q, holds the error's own text %q", got, raw)
		}
	}
}

// A relay reports a call that got no response by the kind of failure alone:
// each kind as its own constant, from a fixed set, and none of the error's own
// text. So neither the URL a *url.Error quotes nor the host, port, IP or
// pieces of userinfo its cause names reach the caller, however the error is
// wrapped. Every text in the set is reported for some kind of failure.
func TestNativeRelayFailureReportsTheKindOfFailureOnly(t *testing.T) {
	called := "http://" + relayUser + ":" + relayPassword + "/" + relayPathKey + "@127.0.0.1:1/v1/messages?key=" + relayPathKey
	sent := func(cause error) error { return &url.Error{Op: "Post", URL: called, Err: cause} }
	dialed := func(cause error) error {
		return sent(&net.OpError{Op: "dial", Net: "tcp", Addr: &net.TCPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 1}, Err: cause})
	}
	refused := &os.SyscallError{Syscall: "connect", Err: syscall.ECONNREFUSED}
	reported := map[string]bool{}
	for _, tc := range []struct {
		name string
		err  error
		want string
	}{
		{"a refused connection", dialed(refused), RelayConnectionRefused},
		{"a refused connection, wrapped", fmt.Errorf("sending: %w", dialed(refused)), RelayConnectionRefused},
		{"a reset connection", sent(&net.OpError{Op: "read", Net: "tcp", Err: &os.SyscallError{Syscall: "read", Err: syscall.ECONNRESET}}), RelayConnectionReset},
		{"a host that does not exist, the userinfo's head", dialed(&net.DNSError{Err: "no such host", Name: relayUser, Server: relayResolver + ":53", IsNotFound: true}), RelayHostNotFound},
		{"a failed lookup", dialed(&net.DNSError{Err: "server misbehaving", Name: relayUser, Server: relayResolver + ":53"}), RelayHostLookupFailed},
		{"a lookup that timed out", dialed(&net.DNSError{Err: "i/o timeout", Name: relayUser, Server: relayResolver + ":53", IsTimeout: true}), RelayTimedOut},
		{"the request's deadline", sent(context.DeadlineExceeded), RelayTimedOut},
		{"a connection deadline", sent(&net.OpError{Op: "read", Net: "tcp", Err: os.ErrDeadlineExceeded}), RelayTimedOut},
		{"a certificate not verified", sent(&tls.CertificateVerificationError{Err: x509.UnknownAuthorityError{}}), RelayTLSHandshakeFailed},
		{"an answer that is not TLS", sent(tls.RecordHeaderError{Msg: "first record does not look like a TLS handshake"}), RelayTLSHandshakeFailed},
		{"an alert from the server", sent(&net.OpError{Op: "remote error", Err: tls.AlertError(42)}), RelayTLSHandshakeFailed},
		{"a port out of range, the password's head", dialed(&net.AddrError{Err: "invalid port", Addr: relayPassword}), RelayInvalidAddress},
		{"a *url.Error with no cause", &url.Error{Op: "Post", URL: called}, RelayRequestNotSent},
		{"any other failure", sent(errors.New("unexpected failure calling " + called)), RelayRequestNotSent},
		{"no error", nil, RelayRequestNotSent},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := NativeRelayFailure(tc.err)
			reported[got] = true
			assertFixedFailure(t, got, tc.want, tc.err)
		})
	}
	for _, text := range relayFailures {
		if !reported[text] {
			t.Errorf("no failure above is reported as %q", text)
		}
	}
}

// A failed read of what a relayed upstream sent after its status has the
// status, type and code ReadError gives the same failure, says what could not
// be read, and names the kind of failure only: exactly one of the fixed
// texts, and none of the read error's own text, such as the connection's
// addresses. A read that ran out of time keeps ReadError's message too.
func TestRelayReadErrorNamesTheKindOnly(t *testing.T) {
	reset := &net.OpError{
		Op:     "read",
		Net:    "tcp",
		Source: &net.TCPAddr{IP: net.IPv4(192, 0, 2, 7), Port: 5555},
		Addr:   &net.TCPAddr{IP: net.IPv4(10, 0, 0, 9), Port: 4242},
		Err:    &os.SyscallError{Syscall: "read", Err: syscall.ECONNRESET},
	}
	for _, tc := range []struct {
		name        string
		err         error
		wantMessage string
	}{
		{"a reset connection", reset, "assistants response could not be read: " + RelayConnectionReset},
		{"a read deadline", &net.OpError{Op: "read", Net: "tcp", Err: os.ErrDeadlineExceeded}, "reading assistants response timed out"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := RelayReadError(tc.err, 200, "assistants response")
			shared := ReadError(tc.err, 200, "reading assistants response")

			if got.Status != shared.Status || got.Type != shared.Type || got.Code != shared.Code {
				t.Errorf("error = %d %q %q, want ReadError's %d %q %q",
					got.Status, got.Type, got.Code, shared.Status, shared.Type, shared.Code)
			}
			if got.Message != tc.wantMessage {
				t.Errorf("message = %q, want %q", got.Message, tc.wantMessage)
			}
			for _, piece := range append(rawTexts(tc.err), "192.0.2.7", "5555", "10.0.0.9", "4242", "read tcp") {
				if strings.Contains(got.Message, piece) {
					t.Errorf("message = %q, holds %q from the read error", got.Message, piece)
				}
			}
		})
	}
}

// A real call to a base URL whose password holds a '/': url.Parse reads the
// userinfo's head as the host and the port, and the call fails on that port,
// out of range, before any lookup or connection. The error's cause names the
// port, the password's head; the reported failure is RelayInvalidAddress, and
// holds no piece of the URL and none of the error's own text.
func TestNativeRelayFailureForMisreadUserinfo(t *testing.T) {
	base := "http://" + relayUser + ":" + relayPassword + "/" + relayPathKey + "@127.0.0.1:1/v1"
	req, err := http.NewRequest(http.MethodPost, base+"/messages", nil)
	if err != nil {
		t.Fatal("the request could not be built")
	}
	// No proxy, so the call dials the host and port url.Parse read.
	client := &http.Client{Transport: &http.Transport{}}
	resp, err := client.Do(req)
	if err == nil {
		resp.Body.Close()
		t.Fatal("the call got a response")
	}

	assertFixedFailure(t, NativeRelayFailure(err), RelayInvalidAddress, err)
}
