package models

import (
	"strings"
	"testing"
)

func TestRedactCutText_AURLRunningToTheCut(t *testing.T) {
	cases := []struct{ name, in, want string }{
		{"mid_password", "refused: wss://svc:SYNTHPWcut05", "refused: REDACTED"},
		{"mid_user_only", "refused: wss://SYNTHTOKcut05", "refused: REDACTED"},
		{"password_with_comma", "refused: wss://svc:SYNTHPW,cut05", "refused: REDACTED"},
		{"password_with_quote", "refused: wss://svc:SYNTHPW'cut05", "refused: REDACTED"},
		{"mid_query_value", "x wss://provider.invalid/v1?model=a&key=SYNTHKEYcut", "x REDACTED"},
		{"mid_query_name", "x wss://provider.invalid/v1?model=a&ke", "x REDACTED"},
		{"escaped_mid_password", `{"m":"bad wss:\/\/svc:SYNTHPWcut05`, `{"m":"bad REDACTED`},
		{"escaped_partial_escape", `{"m":"bad wss:\/\/svc:SYNTHPWcut05\u00`, `{"m":"bad REDACTED`},
		{"escaped_partial_backslash", `{"m":"bad wss:\/\/svc:SYNTHPWcut05\`, `{"m":"bad REDACTED`},
		{"unicode_escaped_slashes", `{"m":"bad wss:\u002f\u002fsvc:SYNTHPWcut05`, `{"m":"bad REDACTED`},
		{"twice_escaped", `{"m":"{\"e\":\"bad wss:\\/\\/svc:SYNTHPWcut05`, `{"m":"{\"e\":\"bad REDACTED`},
		{"nested_after_earlier_url", "see https://a.invalid/x and wss://svc:SYNTHPWcut05", "see https://a.invalid/x and REDACTED"},
		{"earlier_unterminated_password", "wss://svc:SYNTHPW,more,u=https://h.invalid/x", "REDACTED"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			got := RedactCutText(c.in, true)
			if got != c.want {
				t.Errorf("RedactCutText(%q, true) = %q, want %q", c.in, got, c.want)
			}
			if strings.Contains(got, "SYNTH") {
				t.Errorf("credential survived: %q", got)
			}
		})
	}
}

func TestRedactCutText_Controls(t *testing.T) {
	// Text that is not cut is RedactCredentials' output.
	for _, in := range []string{
		"see https://provider.invalid/v1/status?model=nova-3",
		"wss://svc:SYNTHPW@provider.invalid/x",
		`{"m":"see https:\/\/provider.invalid\/docs"}`,
		"no url at all",
	} {
		if got, want := RedactCutText(in, false), RedactCredentials(in); got != want {
			t.Errorf("uncut %q = %q, want %q", in, got, want)
		}
	}
	// Cut text whose last URL ended before the cut keeps every byte.
	for _, in := range []string{
		"see https://provider.invalid/v1/status?model=nova-3 and then qqqq",
		`{"m":"see https:\/\/provider.invalid\/docs","d":"qqqq`,
		"see https://provider.invalid/x\nqq",
		"plain text cut mid wor",
		"ends at a scheme wss:/",
		"",
	} {
		if got := RedactCutText(in, true); got != in {
			t.Errorf("cut %q = %q, want it unchanged", in, got)
		}
	}
	// A cut text still has its complete URLs redacted.
	in := "see wss://svc:SYNTHPWfull@provider.invalid/x then qq"
	if got := RedactCutText(in, true); got != RedactCredentials(in) || strings.Contains(got, "SYNTH") {
		t.Errorf("cut %q = %q", in, got)
	}
}
