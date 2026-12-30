package wire

import (
	"errors"
	"net/http"
	"strings"
	"testing"
)

func TestSameOriginRejectsUserinfoAndNonHTTPAndNormalizesHTTPOrigin(t *testing.T) {
	for _, tc := range []struct {
		name     string
		stream   string
		endpoint string
	}{
		{"https_userinfo", "https://example.test/stream", "https://user:pass@example.test/message"},
		{"https_username_only", "https://example.test/stream", "https://user@example.test/message"},
		{"http_userinfo", "http://example.test/stream", "http://user:pass@example.test/message"},
		{"ftp_from_https", "https://example.test/stream", "ftp://example.test/message"},
		{"ftp_same_scheme", "ftp://example.test/stream", "ftp://example.test/message"},
		{"file_with_userinfo", "file://example.test/stream", "file://user@example.test/message"},
		{"file_without_userinfo", "file://example.test/stream", "file://example.test/message"},
		{"javascript_scheme", "https://example.test/stream", "javascript:alert(1)"},
		{"different_host", "https://example.test/stream", "https://other.test/message"},
		{"different_port", "https://example.test/stream", "https://example.test:8443/message"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got, err := sameOrigin(tc.stream, tc.endpoint); err == nil {
				t.Fatalf("sameOrigin(%q, %q) = %q, want error", tc.stream, tc.endpoint, got)
			}
		})
	}
	for _, tc := range []struct {
		stream   string
		endpoint string
	}{
		{"https://EXAMPLE.test:443/stream", "https://example.test/message"},
		{"http://EXAMPLE.test:80/stream", "http://example.test/message"},
		{"https://example.test/stream", "/message?session_id=abc"},
	} {
		if _, err := sameOrigin(tc.stream, tc.endpoint); err != nil {
			t.Fatalf("sameOrigin(%q, %q): %v", tc.stream, tc.endpoint, err)
		}
	}
}

func TestReadJSONBodyRefusesOverflow(t *testing.T) {
	if _, err := readJSONBody(strings.NewReader("12345"), 4); !errors.Is(err, ErrTooLarge) {
		t.Fatalf("readJSONBody overflow error = %v, want ErrTooLarge", err)
	}
	got, err := readJSONBody(strings.NewReader("1234"), 4)
	if err != nil || string(got) != "1234" {
		t.Fatalf("readJSONBody exact body = %q, %v", got, err)
	}
}

func TestIsJSONUsesMediaType(t *testing.T) {
	for _, tc := range []struct {
		contentType string
		want        bool
	}{
		{"application/json; charset=utf-8", true},
		{"application/problem+json", true},
		{"application/jsonx", false},
		{"text/plain", false},
	} {
		h := http.Header{"Content-Type": []string{tc.contentType}}
		if got := IsJSON(h); got != tc.want {
			t.Errorf("IsJSON(%q) = %v, want %v", tc.contentType, got, tc.want)
		}
	}
}
