package models

import (
	"strings"
	"testing"
	"time"
)

// Close variants of the redactor's earlier fixes: each credential goes where
// it stands, and every other byte stays.
func TestRedactFinal4_CloseVariants(t *testing.T) {
	for _, tt := range []struct{ name, in, want string }{
		// Userinfo.
		{"password with a space", `provider_https://u:SYNTH PWsp401@h.invalid/x`, `provider_https://u:REDACTED@h.invalid/x`},
		{"password with a quote", `provider_https://u:SYNTH"PWq402@h.invalid/x`, `provider_https://u:REDACTED@h.invalid/x`},
		{"password with a backslash", `provider_https://u:SYNTH\PWbs403@h.invalid/x`, `provider_https://u:REDACTED@h.invalid/x`},
		{"password with a line break", "provider_https://u:SYNTH\nPWnl404@h.invalid/x", `provider_https://u:REDACTED@h.invalid/x`},
		{"scheme-relative userinfo", `see //u:SYNTHPWsl405@h.invalid/x`, `see //u:REDACTED@h.invalid/x`},
		{"user-only token with a slash",
			`Post "https://SYNTHTOK406/x@provider.invalid/v1/chat/completions": dial tcp: lookup SYNTHTOK406: no such host`,
			`Post "https://REDACTED@provider.invalid/v1/chat/completions": dial tcp: lookup REDACTED: no such host`},
		{"numeric password front with a slash",
			`Post "https://svc:12345/SYNTHPWnum407@provider.invalid/v1/chat/completions": dial tcp`,
			`Post "https://svc:REDACTED@provider.invalid/v1/chat/completions": dial tcp`},
		// A soft terminator in the path or a fragment.
		{"comma in the path", `https://h.invalid/v1/a,b?key=SYNTHC411`, `https://h.invalid/v1/a,b?key=REDACTED`},
		{"apostrophe in the path", `https://h.invalid/v1/it's?key=SYNTHC412`, `https://h.invalid/v1/it's?key=REDACTED`},
		{"escaped comma in the path", `https:\/\/h.invalid\/v1\/a,b?key=SYNTHC413`, `https:\/\/h.invalid\/v1\/a,b?key=REDACTED`},
		{"fragment with no query", `https://h.invalid/p#a,b&access_token=SYNTHC414`, `https://h.invalid/p#a,b&access_token=REDACTED`},
		// Pairs that are not "name=" between a soft terminator and the credential.
		{"flag", `https://h.invalid/o?q=a,b&flag&key=SYNTHC415`, `https://h.invalid/o?q=a,b&flag&key=REDACTED`},
		{"two ampersands", `https://h.invalid/o?q=a,b&&key=SYNTHC416`, `https://h.invalid/o?q=a,b&&key=REDACTED`},
		{"bracketed name", `https://h.invalid/o?q=a,b&x[0]=1&key=SYNTHC417`, `https://h.invalid/o?q=a,b&x[0]=1&key=REDACTED`},
		{"empty name", `https://h.invalid/o?q=a,b&=1&key=SYNTHC418`, `https://h.invalid/o?q=a,b&=1&key=REDACTED`},
		{"name with a space", `https://h.invalid/o?q=a,b&x y=1&key=SYNTHC419`, `https://h.invalid/o?q=a,b&x y=1&key=REDACTED`},
		{"long value", `https://h.invalid/o?q=a,` + strings.Repeat("x", 1100) + `&key=SYNTHC420`,
			`https://h.invalid/o?q=a,` + strings.Repeat("x", 1100) + `&key=REDACTED`},
		// Names no exact list holds.
		{"camelCase", `https://h.invalid/cb?accessToken=SYNTHA431`, `https://h.invalid/cb?accessToken=REDACTED`},
		{"camelCase fragment", `https://h.invalid/cb#accessToken=SYNTHA432`, `https://h.invalid/cb#accessToken=REDACTED`},
		{"api_token", `https://h.invalid/cb?api_token=SYNTHA433`, `https://h.invalid/cb?api_token=REDACTED`},
		{"auth_token", `https://h.invalid/cb?auth_token=SYNTHA434`, `https://h.invalid/cb?auth_token=REDACTED`},
		{"session_token", `https://h.invalid/cb?session_token=SYNTHA435`, `https://h.invalid/cb?session_token=REDACTED`},
		{"clientSecret", `https://h.invalid/cb?clientSecret=SYNTHA436`, `https://h.invalid/cb?clientSecret=REDACTED`},
		{"refreshToken", `https://h.invalid/cb?refreshToken=SYNTHA437`, `https://h.invalid/cb?refreshToken=REDACTED`},
		{"X-Amz-Credential", `https://h.invalid/x?X-Amz-Signature=SYNTHSIG438&X-Amz-Credential=SYNTHCRED438`,
			`https://h.invalid/x?X-Amz-Signature=REDACTED&X-Amz-Credential=REDACTED`},
		{"key[]", `https://h.invalid/x?key[]=SYNTHKEY439`, `https://h.invalid/x?key[]=REDACTED`},
		{"oauth code", `https://h.invalid/cb?code=SYNTHCODE440&state=xyz`, `https://h.invalid/cb?code=REDACTED&state=xyz`},
		{"lowercase compound", `https://h.invalid/cb?accesstoken=SYNTHA441&userpassword=SYNTHA441B`, `https://h.invalid/cb?accesstoken=REDACTED&userpassword=REDACTED`},
		{"_id_token", `https://h.invalid/cb?openid_id_token=SYNTHA442`, `https://h.invalid/cb?openid_id_token=REDACTED`},
		// Nested URLs.
		{"nested twice encoded", `https://h.invalid/cb?next=https%253A%252F%252Fu%253ASYNTHA451%2540h%252F`,
			`https://h.invalid/cb?next=https%253A%252F%252Fu%253AREDACTED%2540h%252F`},
		{"nested scheme-relative", `https://h.invalid/cb?next=//u:SYNTHA452@h/`, `https://h.invalid/cb?next=//u:REDACTED@h/`},
	} {
		t.Run(tt.name, func(t *testing.T) {
			got := RedactCredentials(tt.in)
			if strings.Contains(got, "SYNTH") {
				t.Errorf("a credential survived: %q", got)
			}
			if got != tt.want {
				t.Errorf("got  %q\nwant %q", got, tt.want)
			}
		})
	}
}

// Text with no credential stays byte for byte.
func TestRedactFinal4_ControlsStay(t *testing.T) {
	for _, in := range []string{
		`https://h.invalid/cb?alt=media&page=2&sv=2020-01-01&api-version=2024-01-01&model=gpt-4o&q=hi&max_tokens=5&fields=id,name`,
		`https://h.invalid/o?keyword=a&author=b&passage=c&monkey=d&assignee=e&X-Amz-SignedHeaders=host&X-Amz-Expires=60`,
		`https://h.invalid/v1/a,b and more, it's fine`,
		`see https://h.invalid/v1/x, then https://h.invalid/y's page`,
		`connect to https://host:8080 and mail admin@example.com`,
		`https://host.invalid:8080 me@example.com`,
		`see https://medium.com/@user/post and https://api.invalid/users/john@example.com`,
		`// a comment, //nothing@ here: http://localhost/x@y.z`,
		`the request https://h.invalid/?q=1 failed; retry`,
	} {
		if got := RedactCredentials(in); got != in {
			t.Errorf("changed a message with no credential:\n in  %q\n got %q", in, got)
		}
	}
}

// Redacting stays linear in the message's length for the lookaheads past a
// soft terminator, a space in a query, and an authority.
func TestRedactFinal4_LinearTime(t *testing.T) {
	const n = 200000
	for _, in := range []string{
		"https://h.invalid/?q=" + strings.Repeat(",x://h/?q=", n/10),
		"https://h.invalid/p" + strings.Repeat(",a", n/2),
		"https://h.invalid/?q=" + strings.Repeat("a b ", n/4),
		"https://u:p" + strings.Repeat(" a", n/2),
		strings.Repeat(" //a", n/4),
		"https://h.invalid/?q=" + strings.Repeat("&a b", n/4),
	} {
		start := time.Now()
		RedactCredentials(in)
		if d := time.Since(start); d > 2*time.Second {
			t.Errorf("redacting %d bytes took %v", len(in), d)
		}
	}
}
