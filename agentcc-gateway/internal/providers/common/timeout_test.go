package common

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"os"
	"testing"
)

type timeoutErr struct{}

func (timeoutErr) Error() string   { return "i/o timeout" }
func (timeoutErr) Timeout() bool   { return true }
func (timeoutErr) Temporary() bool { return false }

func TestReadTimedOut(t *testing.T) {
	live := context.Background()
	canceled, cancel := context.WithCancel(live)
	cancel()

	const timeoutMessage = "read timed out"
	tests := []struct {
		name        string
		ctx         context.Context
		err         error
		readTimeout bool
		callTimeout bool
		message     string
	}{
		{"wrapped context deadline", live, fmt.Errorf("body: %w", context.DeadlineExceeded), true, true, timeoutMessage},
		{"wrapped OS deadline", live, fmt.Errorf("body: %w", os.ErrDeadlineExceeded), true, true, timeoutMessage},
		{"wrapped net timeout on live context", live, fmt.Errorf("body: %w", timeoutErr{}), true, true, timeoutMessage},
		// A read failure is answered by its kind, never its own text, which can
		// carry the upstream's address (TransportCause).
		{"wrapped cancellation", live, fmt.Errorf("body: %w", context.Canceled), false, false, "read: request canceled"},
		{"ordinary error", live, errors.New("short body"), false, false, "read: upstream connection failed"},
		// TimedOut historically treats any done context as a call timeout; neither read helper does.
		{"ordinary error on canceled context", canceled, errors.New("short body"), false, true, "read: upstream connection failed"},
		{"oversized stream event", live, fmt.Errorf("scan: %w", ErrStreamEventTooLarge), false, false, "read: scan: SSE event data exceeds 1 MiB"},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			if got := ReadTimedOut(tc.err); got != tc.readTimeout {
				t.Errorf("ReadTimedOut() = %v, want %v", got, tc.readTimeout)
			}
			if got := TimedOut(tc.ctx, tc.err); got != tc.callTimeout {
				t.Errorf("TimedOut() = %v, want %v", got, tc.callTimeout)
			}
			status, code := http.StatusBadGateway, "provider_200"
			if tc.readTimeout {
				status, code = http.StatusGatewayTimeout, "gateway_timeout"
			}
			got := ReadError(tc.err, http.StatusOK, "read")
			if got.Status != status || got.Code != code || got.Message != tc.message {
				t.Errorf("ReadError() = (%d, %q, %q), want (%d, %q, %q)", got.Status, got.Code, got.Message, status, code, tc.message)
			}
		})
	}
}

func TestTimedOut(t *testing.T) {
	done, cancel := context.WithCancel(context.Background())
	cancel()

	var netErr net.Error = timeoutErr{}

	tests := []struct {
		name string
		ctx  context.Context
		err  error
		want bool
	}{
		{"the request deadline expired", done, errors.New("whatever"), true},
		{"a client timeout, ctx still live", context.Background(), &url.Error{Op: "Post", Err: netErr}, true},
		{"a bare deadline error", context.Background(), context.DeadlineExceeded, true},
		{"an i/o deadline error", context.Background(), os.ErrDeadlineExceeded, true},
		{"connection refused", context.Background(), errors.New("connect: connection refused"), false},
		{"no error at all", context.Background(), nil, false},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			if got := TimedOut(tc.ctx, tc.err); got != tc.want {
				t.Errorf("TimedOut() = %v, want %v", got, tc.want)
			}
		})
	}
}
