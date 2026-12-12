package openai

import (
	"strings"
	"testing"
)

// A request-build error names the base URL by its scheme and host only, read
// from the authority alone. An "@" in a path, query or fragment never makes
// the text after it the host: such a base URL is named by the fixed wording.
func TestBaseURLOriginReadsTheHostFromTheAuthorityOnly(t *testing.T) {
	for _, tc := range []struct {
		name, baseURL, want string
	}{
		{"plain", "https://provider.invalid/v1", "https://provider.invalid"},
		{"port_left_out", "https://Provider.Invalid:8443/v1", "https://provider.invalid"},
		{"userinfo_left_out", "https://svc:SYNTHPW0701%zz@provider.invalid", "https://provider.invalid"},
		{"password_with_space", "https://svc:SYNTH PW0702@provider.invalid", "https://provider.invalid"},
		{"ipv4_after_userinfo", "http://svc:SYNTHPW0703@127.0.0.1:1", "http://127.0.0.1"},
		{"ipv6_after_userinfo", "http://svc:SYNTHPW0704@[::1]:1", "http://[::1]"},
		{"password_with_slash", "https://svc:SYNTHPW0705/slash@provider.invalid", baseURLUnreadable},
		{"password_with_question_mark", "https://svc:SYNTHPW0706?qs@provider.invalid", baseURLUnreadable},
		{"host_shaped_text_in_query", "https://provider.invalid:abc/v1?u=x@abc.def", baseURLUnreadable},
		{"host_shaped_text_in_path", "https://provider.invalid/v1%zz/x@abc.def", baseURLUnreadable},
		{"host_shaped_text_in_fragment", "https://provider.invalid/v1%zz#x@abc.def", baseURLUnreadable},
		{"text_after_backslash", `https://provider.invalid\v1@0123456789abcdefSYNTH0707`, baseURLUnreadable},
		{"key_in_query_after_at", "https://provider.invalid/v1%zz?key=u@sk-proj_SYNTHKEY0708", baseURLUnreadable},
		{"key_in_path_after_at", "https://provider.invalid:abc/v1/x@sk_live_SYNTHKEY0709", baseURLUnreadable},
		{"token_in_fragment_after_at", "https://provider.invalid/v1%zz#@eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJTWU5USDA3MTAifQ.c2lnbmF0dXJl", baseURLUnreadable},
		{"no_scheme", "provider.invalid/v1", baseURLUnreadable},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := baseURLOrigin(tc.baseURL); got != tc.want {
				t.Fatalf("baseURLOrigin(%q) = %q, want %q", tc.baseURL, got, tc.want)
			}
			msg := requestBuildError("assistants", tc.baseURL).Message
			for _, secret := range []string{"SYNTH", "svc", "abc.def", "sk-proj", "sk_live", "eyJ", "0123456789abcdef"} {
				if strings.Contains(msg, secret) {
					t.Errorf("the caller's message holds %q: %q", secret, msg)
				}
			}
		})
	}
}
