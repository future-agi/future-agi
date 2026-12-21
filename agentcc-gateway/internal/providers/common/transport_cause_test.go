package common

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"net/url"
	"strings"
	"syscall"
	"testing"
)

func TestTransportCauseReturnsFixedFailureKinds(t *testing.T) {
	cases := []struct {
		name string
		err  error
		want string
	}{
		{
			name: "nested url error with ECONNREFUSED",
			err: fmt.Errorf("outer: %w", &url.Error{
				Op:  "Post",
				URL: "https://user:pass@upstream.example.test/v1/key-seg?key=secret",
				Err: &url.Error{
					Op:  "Get",
					URL: "https://redirect.example.test/token?k=abc",
					Err: syscall.ECONNREFUSED,
				},
			}),
			want: "connection refused",
		},
		{
			name: "dns error",
			err: &url.Error{
				Op:  "Post",
				URL: "https://secret-host.example.test/v1",
				Err: &net.DNSError{Name: "secret-host.example.test", Err: "no such host"},
			},
			want: "DNS lookup failed",
		},
		{
			name: "unexpected EOF",
			err:  &url.Error{Op: "Post", URL: "https://upstream.example.test", Err: io.ErrUnexpectedEOF},
			want: "upstream connection closed",
		},
		{
			name: "deadline exceeded",
			err:  &url.Error{Op: "Post", URL: "https://upstream.example.test", Err: context.DeadlineExceeded},
			want: "upstream request timed out",
		},
		{
			name: "ambiguous dial error",
			err:  errors.New("dial tcp vecuser:secret: refused"),
			want: "upstream connection failed",
		},
		{
			name: "nil inner url error",
			err:  &url.Error{Op: "Post", URL: "https://upstream.example.test"},
			want: "upstream connection failed",
		},
		{
			name: "nil error",
			err:  nil,
			want: "",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got := TransportCause(tc.err)
			if got != tc.want {
				t.Fatalf("got %q, want %q", got, tc.want)
			}
			for _, forbidden := range []string{"upstream.example.test", "redirect.example.test", "secret-host", "vecuser", "key-seg", "pass", "secret", "https://"} {
				if strings.Contains(got, forbidden) {
					t.Fatalf("TransportCause included %q: %q", forbidden, got)
				}
			}
		})
	}
}
