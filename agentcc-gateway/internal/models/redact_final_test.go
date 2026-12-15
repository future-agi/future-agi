package models

import (
	"strings"
	"testing"
)

// redactCase is one message and the exact text RedactCredentials must turn it
// into: only the credential is replaced, every other byte stays.
type redactCase struct {
	name    string
	in      string
	want    string
	secrets []string
}

func runRedactCases(t *testing.T, cases []redactCase) {
	t.Helper()
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got := RedactCredentials(tc.in)
			for _, s := range tc.secrets {
				if strings.Contains(got, s) {
					t.Errorf("the credential %q survived:\n in:  %s\n out: %s", s, tc.in, got)
				}
			}
			if got != tc.want {
				t.Errorf("got  %s\nwant %s", got, tc.want)
			}
		})
	}
}

// URLs that net/url refuses to parse: a bad %-escape in the userinfo or the
// host, or a port that is not a number. This is exactly the text of the error
// Go returns for a misconfigured base_url, and it was returned as written,
// credential included. The redactor fails closed: the userinfo and the
// sensitive query values go by pattern.
func TestRedactCredentials_AURLThatDoesNotParse(t *testing.T) {
	runRedactCases(t, []redactCase{
		{name: "password with a bad escape",
			in:      `parse "https://svc:SYNTHPW0101%zz@provider.invalid/v1/assistants": invalid URL escape "%zz"`,
			want:    `parse "https://svc:REDACTED@provider.invalid/v1/assistants": invalid URL escape "%zz"`,
			secrets: []string{"SYNTHPW0101"}},
		{name: "user-only token with a bare percent",
			in:      `parse "https://SYNTHUT0102%@provider.invalid/v1/vector_stores": invalid URL escape "%"`,
			want:    `parse "https://REDACTED@provider.invalid/v1/vector_stores": invalid URL escape "%"`,
			secrets: []string{"SYNTHUT0102"}},
		{name: "password with a port that is not a number",
			in:      `parse "https://svc:SYNTHPW0103@provider.invalid:abc/v1": invalid port ":abc" after host`,
			want:    `parse "https://svc:REDACTED@provider.invalid:abc/v1": invalid port ":abc" after host`,
			secrets: []string{"SYNTHPW0103"}},
		{name: "key in the query with a port that is not a number",
			in:      `parse "https://provider.invalid:abc/v1?alt=sse&key=SYNTHQK0104": invalid port ":abc" after host`,
			want:    `parse "https://provider.invalid:REDACTED/v1?REDACTED": invalid port ":REDACTED" after host`,
			secrets: []string{"SYNTHQK0104"}},
		{name: "sig and a bad escape in the userinfo",
			in:      `Get https://u:SYNTHPW0105%zz@provider.invalid/v1?sig=SYNTHSG0105&alt=1: boom`,
			want:    `Get https://u:REDACTED@provider.invalid/v1?REDACTED: boom`,
			secrets: []string{"SYNTHPW0105", "SYNTHSG0105"}},
		{name: "access_token with a bad escape in the host",
			in:      `parse "https://provider%zz.invalid/v1?access_token=SYNTHAT0106": invalid URL escape "%zz"`,
			want:    `parse "https://provider%zz.invalid/v1?REDACTED": invalid URL escape "%zz"`,
			secrets: []string{"SYNTHAT0106"}},
		{name: "api_key with a port that is not a number",
			in:      `parse "https://provider.invalid:8x/v1?api_key=SYNTHAK0107": invalid port ":8x" after host`,
			want:    `parse "https://provider.invalid:REDACTED/v1?REDACTED": invalid port ":REDACTED" after host`,
			secrets: []string{"SYNTHAK0107"}},
		{name: "token and a key with a bad escape",
			in:      `parse "https://SYNTHUT0108%@provider.invalid/v1?key=SYNTHBK0108%zz": invalid URL escape "%"`,
			want:    `parse "https://REDACTED@provider.invalid/v1?REDACTED": invalid URL escape "%"`,
			secrets: []string{"SYNTHUT0108", "SYNTHBK0108"}},
		// A port that is not a number may be the front of a password cut at
		// a "#", so it fails closed too.
		{name: "a port that is not a number and no userinfo",
			in:   `parse "https://provider.invalid:abc/v1": invalid port ":abc" after host`,
			want: `parse "https://provider.invalid:REDACTED/v1": invalid port ":REDACTED" after host`},
		{name: "control: a bad escape in the path and no credential",
			in:   `parse "https://provider.invalid/v1/%zz": invalid URL escape "%zz"`,
			want: `parse "https://provider.invalid/v1/%zz": invalid URL escape "%zz"`},
	})
}

// An upstream error body used as the message is JSON, and a JSON encoder may
// write "/" as \/ or \u002f and "&" as \u0026. Such a URL has no literal "://"
// (or stops at the first backslash), so its credential went out as written.
// It is matched, redacted and written back in the same escaped form.
func TestRedactCredentials_AJSONEscapedURL(t *testing.T) {
	runRedactCases(t, []redactCase{
		{name: "escaped slashes and a key",
			in:      `{"error":{"message":"Post \"https:\/\/provider.invalid\/v1\/chat?key=SYNTHQK0201\": dial tcp: connection refused"}}`,
			want:    `{"error":{"message":"Post \"https:\/\/provider.invalid\/v1\/chat?key=REDACTED\": dial tcp: connection refused"}}`,
			secrets: []string{"SYNTHQK0201"}},
		{name: "escaped slashes and a password",
			in:      `{"error":{"message":"bad gateway https:\/\/svc:SYNTHPW0202@provider.invalid\/v1"}}`,
			want:    `{"error":{"message":"bad gateway https:\/\/svc:REDACTED@provider.invalid\/v1"}}`,
			secrets: []string{"SYNTHPW0202"}},
		{name: "escaped slashes and a user-only token",
			in:      `{"message":"https:\/\/SYNTHUT0203@provider.invalid\/v1 refused"}`,
			want:    `{"message":"https:\/\/REDACTED@provider.invalid\/v1 refused"}`,
			secrets: []string{"SYNTHUT0203"}},
		{name: "escaped slashes only in the scheme and a password",
			in:      `{"message":"https:\/\/svc:SYNTHPW0209@provider.invalid refused"}`,
			want:    `{"message":"https:\/\/svc:REDACTED@provider.invalid refused"}`,
			secrets: []string{"SYNTHPW0209"}},
		{name: "escaped ampersand before api_key",
			in:      `{"message":"https:\/\/provider.invalid\/v1?alt=sse\u0026api_key=SYNTHAK0204"}`,
			want:    `{"message":"https:\/\/provider.invalid\/v1?alt=sse\u0026api_key=REDACTED"}`,
			secrets: []string{"SYNTHAK0204"}},
		{name: "literal slashes and an escaped ampersand before access_token",
			in:      `{"message":"https://provider.invalid/v1?alt=sse\u0026access_token=SYNTHAT0205 expired"}`,
			want:    `{"message":"https://provider.invalid/v1?alt=sse\u0026access_token=REDACTED expired"}`,
			secrets: []string{"SYNTHAT0205"}},
		{name: "unicode-escaped slashes and a sig",
			in:      `{"message":"https:\u002f\u002fprovider.invalid\u002fv1?sig=SYNTHSG0206"}`,
			want:    `{"message":"https:\u002f\u002fprovider.invalid\u002fv1?sig=REDACTED"}`,
			secrets: []string{"SYNTHSG0206"}},
		{name: "escaped slashes and a key with a bad escape",
			in:      `{"message":"https:\/\/provider.invalid\/v1?key=SYNTHBK0207%zz"}`,
			want:    `{"message":"https:\/\/provider.invalid\/v1?REDACTED"}`,
			secrets: []string{"SYNTHBK0207"}},
		{name: "escaped slashes and a password with a bad escape",
			in:      `{"message":"https:\/\/svc:SYNTHPW0208%zz@provider.invalid\/v1"}`,
			want:    `{"message":"https:\/\/svc:REDACTED@provider.invalid\/v1"}`,
			secrets: []string{"SYNTHPW0208"}},
		{name: "control: an escaped URL without a credential",
			in:   `{"message":"see https:\/\/provider.invalid\/v1\/docs?alt=sse\u0026page=2 for details"}`,
			want: `{"message":"see https:\/\/provider.invalid\/v1\/docs?alt=sse\u0026page=2 for details"}`},
		{name: "control: escapes without a URL",
			in:   `{"message":"path a\/b and c:\\d\/e \u0026 key: value"}`,
			want: `{"message":"path a\/b and c:\\d\/e \u0026 key: value"}`},
	})
}
