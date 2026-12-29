package wire

import (
	"errors"
	"net/http"
	"strings"
	"testing"
)

func TestSameOriginRejectsNonHTTPUserinfoAndNormalizesHTTPOrigin(t *testing.T) {
	if _, err := sameOrigin("file://example.test/stream", "file://user@example.test/message"); err == nil {
		t.Fatal("sameOrigin accepted userinfo on a non-HTTP endpoint")
	}
	for _, tc := range []struct {
		stream   string
		endpoint string
	}{
		{"https://EXAMPLE.test:443/stream", "https://example.test/message"},
		{"http://EXAMPLE.test:80/stream", "http://example.test/message"},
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
