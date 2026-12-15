package genaifmt

import (
	"net/http"
	"testing"
)

// Only the allowlisted caller headers are passed upstream; the caller's own
// key and every other x-goog-* header stay at the gateway, in any letter case.
func TestForwardedHeaders(t *testing.T) {
	h := http.Header{}
	h.Set("X-Goog-Api-Client", "genai-py/1.0")
	h.Set("X-Goog-Api-Key", "caller-key")
	h.Set("X-Goog-User-Project", "caller-project")
	h.Set("X-Goog-Iam-Authorization-Token", "caller-token")
	h.Set("Authorization", "Bearer caller-key")
	h["x-goog-api-key"] = []string{"caller-key-lower"}
	h["x-goog-request-params"] = []string{"caller-params"}

	got := ForwardedHeaders(h)
	if len(got) != 1 || got["X-Goog-Api-Client"] != "genai-py/1.0" {
		t.Fatalf("ForwardedHeaders = %v, want only X-Goog-Api-Client", got)
	}

	lower := http.Header{"x-goog-api-client": {"genai-js/2.0"}}
	if got := ForwardedHeaders(lower); got["X-Goog-Api-Client"] != "genai-js/2.0" {
		t.Errorf("lowercase x-goog-api-client: ForwardedHeaders = %v", got)
	}
	if got := ForwardedHeaders(http.Header{"X-Goog-Api-Client": {}}); len(got) != 0 {
		t.Errorf("header with no value: ForwardedHeaders = %v, want empty", got)
	}
}

func TestIsForwardedHeader(t *testing.T) {
	for name, want := range map[string]bool{
		"X-Goog-Api-Client":   true,
		"x-goog-api-client":   true,
		"X-GOOG-API-CLIENT":   true,
		"X-Goog-Api-Key":      false,
		"x-goog-api-key":      false,
		"X-Goog-User-Project": false,
		"Authorization":       false,
		"":                    false,
	} {
		if got := IsForwardedHeader(name); got != want {
			t.Errorf("IsForwardedHeader(%q) = %v, want %v", name, got, want)
		}
	}
}
