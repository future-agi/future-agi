package streaming

import (
	"bytes"
	"strings"
	"testing"
)

// RedactEvent removes a URL credential from an upstream's error event in
// every synthetic form models.RedactCredentials covers, and changes nothing
// else in the event.
func TestRedactEvent_RemovesURLCredentialsAndKeepsTheFraming(t *testing.T) {
	cases := []struct{ name, url string }{
		{"key", "https://provider.invalid/v1beta/models/m:streamGenerateContent?alt=sse&key=SYNTHKEY0001"},
		{"sig", "https://provider.invalid/blob/c?sv=2024-11-04&sig=SYNTHSIG0002"},
		{"api_key", "https://provider.invalid/v1/chat?api_key=SYNTHAPIKEY0003"},
		{"access_token", "https://provider.invalid/v1/files?access_token=SYNTHACCESS0004"},
		{"user and password", "https://svc-account:SYNTHPASS0005@provider.invalid/v1/messages"},
		{"user only", "https://SYNTHUSERTOKEN0006@provider.invalid/v1/messages"},
		{"bad escape", "https://provider.invalid/v1/x?key=SYNTHBADESC0007&q=%zz"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			raw := "event: error\ndata: {\"type\":\"error\", \"error\":{\"type\":\"api_error\",\"message\":\"call to " +
				tc.url + " denied\"}}\n\n"
			got := RedactEvent(Event{Raw: []byte(raw), Name: "error"})
			if bytes.Contains(got.Raw, []byte("SYNTH")) {
				t.Fatalf("the credential survived:\n%s", got.Raw)
			}
			if got.Name != "error" {
				t.Errorf("name = %q, want error", got.Name)
			}
			for _, keep := range []string{"event: error\ndata: {\"type\":\"error\", \"error\":{\"type\":\"api_error\",\"message\":\"call to https://", "provider.invalid", " denied\"}}\n\n"} {
				if !bytes.Contains(got.Raw, []byte(keep)) {
					t.Errorf("%q was lost:\n%s", keep, got.Raw)
				}
			}
		})
	}
}

// A URL the upstream wrote with JSON escapes is read as the client reads it.
func TestRedactEvent_EscapedURL(t *testing.T) {
	for _, raw := range []string{
		`data: {"error":{"message":"https:\/\/provider.invalid\/v1?key=SYNTHESC0001 refused","code":403}}` + "\n\n",
		`data: {"error":{"message":"https://provider.invalid/v1?alt=sse&key=SYNTHESC0002 refused","code":403}}` + "\n\n",
	} {
		got := RedactEvent(Event{Raw: []byte(raw)})
		if bytes.Contains(got.Raw, []byte("SYNTH")) {
			t.Errorf("the credential survived:\n%s", got.Raw)
		}
		if !bytes.HasSuffix(got.Raw, []byte(` refused","code":403}}`+"\n\n")) {
			t.Errorf("the rest of the event changed:\n%s", got.Raw)
		}
	}
}

// Data that is not JSON, and a quote left open, are redacted as text.
func TestRedactEvent_TextData(t *testing.T) {
	for _, raw := range []string{
		"event: error\ndata: upstream failed: Post https://provider.invalid/v1?key=SYNTHTXT0001: EOF\n\n",
		"event: error\ndata: upstream failed: \"Post https://provider.invalid/v1?key=SYNTHTXT0002: EOF\n\n",
	} {
		got := RedactEvent(Event{Raw: []byte(raw), Name: "error"})
		if bytes.Contains(got.Raw, []byte("SYNTH")) {
			t.Errorf("the credential survived:\n%s", got.Raw)
		}
		if !strings.HasSuffix(string(got.Raw), ": EOF\n\n") {
			t.Errorf("the framing changed:\n%q", got.Raw)
		}
	}
}

// An event with no credential is returned as it came, byte for byte.
func TestRedactEvent_LeavesAPlainEventAlone(t *testing.T) {
	for _, raw := range []string{
		"event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\",\"message\":\"Overloaded\"}}\n\n",
		"event: error\r\ndata: {\"error\": {\"message\": \"call to https://provider.invalid/v1/messages failed \\u0026 retried\", \"code\": 500}}\r\n\r\n",
		"data: {\"error\":{\"message\":\"unterminated \\\"quote\",\"x\":\"a\\\\\"}}\n\n",
	} {
		got := RedactEvent(Event{Raw: []byte(raw), Name: "error"})
		if string(got.Raw) != raw {
			t.Errorf("a plain event was rewritten:\n  in:  %q\n  out: %q", raw, got.Raw)
		}
	}
}
