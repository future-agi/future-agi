package openai

import (
	"strings"
	"testing"
)

// A request-build error names the base URL by its scheme and host only. When
// the host can be read only after an "@" past the first "/", "?" or "#" of a
// base URL net/url cannot parse, that text may be a key from the path, query
// or fragment, so it is named only when it has the shape of a host name.
func TestBaseURLOriginNamesOnlyAHostShapedHost(t *testing.T) {
	for _, tc := range []struct {
		name, baseURL, want string
	}{
		{"plain", "https://provider.invalid/v1", "https://provider.invalid"},
		{"port_left_out", "https://Provider.Invalid:8443/v1", "https://provider.invalid"},
		{"userinfo_left_out", "https://svc:SYNTHPW0701%zz@provider.invalid", "https://provider.invalid"},
		{"password_with_slash", "https://svc:SYNTHPW0702/slash@provider.invalid", "https://provider.invalid"},
		{"password_with_question_mark", "https://svc:SYNTHPW0703?qs@provider.invalid", "https://provider.invalid"},
		{"ipv4_after_late_at", "http://svc:SYNTHPW0704/x@127.0.0.1:1", "http://127.0.0.1"},
		{"ipv6_after_late_at", "http://svc:SYNTHPW0705/x@[::1]:1", "http://[::1]"},
		{"localhost_after_late_at", "http://svc:SYNTHPW0706/x@localhost:1", "http://localhost"},
		{"key_in_query_after_at", "https://provider.invalid/v1%zz?key=u@sk-proj_SYNTHKEY0707", baseURLUnreadable},
		{"key_in_path_after_at", "https://provider.invalid:abc/v1/x@sk_live_SYNTHKEY0708", baseURLUnreadable},
		{"token_in_fragment_after_at", "https://provider.invalid/v1%zz#@eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJTWU5USDA3MDkifQ.c2lnbmF0dXJl", baseURLUnreadable},
		{"dotless_key_after_at", "https://provider.invalid/v1%zz?a=b@SYNTHKEY0710abcdef", baseURLUnreadable},
		{"numeric_last_label_after_at", "https://provider.invalid/v1%zz?a=b@synth.0711", baseURLUnreadable},
		{"long_label_after_at", "https://provider.invalid/v1%zz?a=b@" + strings.Repeat("k", 64) + ".com", baseURLUnreadable},
		{"no_scheme", "provider.invalid/v1", baseURLUnreadable},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := baseURLOrigin(tc.baseURL); got != tc.want {
				t.Fatalf("baseURLOrigin(%q) = %q, want %q", tc.baseURL, got, tc.want)
			}
			msg := requestBuildError("assistants", tc.baseURL).Message
			for _, secret := range []string{"SYNTH", "sk-proj", "sk_live", "eyJ", "0711", "kkkk"} {
				if strings.Contains(msg, secret) {
					t.Errorf("the caller's message holds %q: %q", secret, msg)
				}
			}
		})
	}
}
