package common

import (
	"errors"
	"fmt"
	"net/url"
	"strings"
	"testing"
)

// A native relay reports a call that got no response by the cause alone. The
// URL a *url.Error quotes is left out, with whatever its path and query hold,
// however the *url.Error is wrapped or nested.
func TestNativeRelayFailureLeavesOutTheURL(t *testing.T) {
	pathKey := "sk-ant-" + strings.Repeat("Ab3", 13) + "Z"
	called := "http://127.0.0.1:1/" + pathKey + "/v1/messages?key=" + pathKey
	cause := errors.New("dial tcp 127.0.0.1:1: connect: connection refused")
	for _, tc := range []struct {
		name string
		err  error
		want string
	}{
		{"the error http.Client.Do returns", &url.Error{Op: "Post", URL: called, Err: cause}, cause.Error()},
		{"that error wrapped", fmt.Errorf("sending: %w", &url.Error{Op: "Post", URL: called, Err: cause}), cause.Error()},
		{"a *url.Error as the cause", &url.Error{Op: "Post", URL: called, Err: &url.Error{Op: "Get", URL: called, Err: cause}}, cause.Error()},
		{"a *url.Error with no cause", &url.Error{Op: "Post", URL: called}, unsentRequest},
		{"an error with no *url.Error in it", errors.New(`Post "` + called + `": connection refused`), unsentRequest},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := NativeRelayFailure(tc.err)
			if got != tc.want {
				t.Errorf("NativeRelayFailure = %q, want %q", got, tc.want)
			}
			if strings.Contains(got, pathKey) || strings.Contains(got, "://") {
				t.Errorf("NativeRelayFailure = %q, want no part of the URL called", got)
			}
		})
	}
}
