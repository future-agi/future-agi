package recognize

import "testing"

func TestEmail(t *testing.T) {
	runScrubCases(t, []scrubCase{
		{"email-pos-01", "contact user@example.com today", "contact <EMAIL_ADDRESS> today"},
		{"email-pos-02", "first.last+tag@example.org", "<EMAIL_ADDRESS>"},
		{"email-pos-03", "x@example.com", "<EMAIL_ADDRESS>"},
		{"email-pos-04", "a..b@example.net", "<EMAIL_ADDRESS>"},
		{"email-pos-05", "mail o'brien#x@example.com now", "mail o'brien#x@example.com now"},
		{"email-pos-06", "user@mail.my-host.example.com", "<EMAIL_ADDRESS>"},
		{"email-boundary-01", "+user@example.com", "+<EMAIL_ADDRESS>"},
		{"email-boundary-02", "mailto:user@example.com", "mailto:<EMAIL_ADDRESS>"},
		{"email-boundary-03", "mail user@example.com.", "mail <EMAIL_ADDRESS>."},
		{"email-nomatch-01", "write to user@localhost now", "write to user@localhost now"},
		{"email-tld-01", "user@example.invalid", "user@example.invalid"},
		{"email-tld-02", "user@mail.example.co.uk", "<EMAIL_ADDRESS>"},
		{"email-iphost-01", "user@192.0.2.10", "user@<IP_ADDRESS>"},
		{"email-iphost-02", "user@[192.0.2.1]", "user@[<IP_ADDRESS>]"},
		{"email-unicode-01", "josé@example.com", "<EMAIL_ADDRESS>"},
		{"email-unicode-02", "user@bücher.example.com", "<EMAIL_ADDRESS>"},
		{"email-upper-01", "USER@EXAMPLE.COM", "<EMAIL_ADDRESS>"},
		{"email-merge-space-01", "user1@example.com user2@example.com", "<EMAIL_ADDRESS>"},
		{"email-merge-space-02", "user1@example.com  user2@example.com", "<EMAIL_ADDRESS>"},
		{"email-merge-tab-01", "user1@example.com\tuser2@example.com", "<EMAIL_ADDRESS>\t<EMAIL_ADDRESS>"},
		{"email-merge-nbsp-01", "user1@example.com user2@example.com", "<EMAIL_ADDRESS> <EMAIL_ADDRESS>"},
		{"email-merge-comma-01", "user1@example.com, user2@example.com", "<EMAIL_ADDRESS>, <EMAIL_ADDRESS>"},
		{"email-merge-newline-01", "user1@example.com\nuser2@example.com", "<EMAIL_ADDRESS>\n<EMAIL_ADDRESS>"},
		{"email-merge-space-newline-01", "user1@example.com \nuser2@example.com", "<EMAIL_ADDRESS>"},
		{"mixed-merge-crosstype-01", "user@example.com 192.0.2.1", "<EMAIL_ADDRESS> <IP_ADDRESS>"},
		{"offset-cjk-01", "日本語のテキスト user@example.com", "日本語のテキスト <EMAIL_ADDRESS>"},
		{"offset-combining-01", "é user@example.com", "é <EMAIL_ADDRESS>"},
		{"word-before-symbol", "a+b@example.com", "<EMAIL_ADDRESS>"},
		{"slash-in-local-part", "a/b@example.com", "a/b@example.com"},
		{"private-suffix", "user@foo.dyndns.org", "<EMAIL_ADDRESS>"},
		{"suffix-only-host", "user@co.uk", "user@co.uk"},
	})
}

func TestEmailHasDomain(t *testing.T) {
	cases := []struct {
		match string
		want  bool
	}{
		{"user@example.com", true},
		{"USER@EXAMPLE.COM", true},
		{"user@mail.example.co.uk", true},
		{"user@bücher.example.com", true},
		{"user@example.xn--p1ai", true},
		{"user@пример.рф", true},
		{"user@example.XN--P1AI", true},
		{"user@example。РФ", true},
		// xn--com- is not a valid A-label; İT lowercases to i + combining dot + t.
		{"user@example.xn--com-", false},
		{"user@example.İT", false},
		{"user@foo.dyndns.org", true},
		// Ignoring the private rule leaves com as the suffix.
		{"user@blogspot.com", true},
		// *.ck consumes host.ck, but !www.ck leaves www as the domain.
		{"user@host.ck", false},
		{"user@sub.host.ck", true},
		{"user@www.ck", true},
		{"user@example.museum", true},
		{"user@example.invalid", false},
		{"user@co.uk", false},
		{"user@192.0.2.10", false},
		{"o'brien#x@example.com", false},
		{"a/b@example.com", false},
		{"a?b@example.com", false},
		{"user@localhost", false},
	}
	for i, c := range cases {
		if got := emailHasDomain(c.match); got != c.want {
			t.Errorf("domain check for case %d = %v, want %v", i, got, c.want)
		}
	}
}

func TestLenientNetloc(t *testing.T) {
	cases := map[string]string{
		"user@example.com":        "example.com",
		"a/b@example.com":         "a",
		"o'brien#x@example.com":   "o'brien",
		"//user@example.com":      "example.com",
		"user@example.com.":       "example.com",
		"user@[2001:db8::1]":      "[2001:db8::1]",
		"user@example.com:8080":   "example.com",
		"http://user@example.com": "example.com",
	}
	for in, want := range cases {
		if got := lenientNetloc(in); got != want {
			t.Errorf("lenientNetloc(%q) = %q, want %q", in, got, want)
		}
	}
}

func TestRedactMetadataNameEndsAddressAtSegment(t *testing.T) {
	for _, tc := range []struct{ text, want string }{
		{"alice@example.com.is_primary", "<EMAIL_ADDRESS>.is_primary"},
		{"alice@example.co.uk.is_primary", "<EMAIL_ADDRESS>.is_primary"},
		{"alice@mail.corp-zz.is_primary", "<EMAIL_ADDRESS>_primary"},
		{"alice@mail.corp-zz", "<EMAIL_ADDRESS>"},
		{"a@x.com.b@y.co.uk.flag", "<EMAIL_ADDRESS>.<EMAIL_ADDRESS>.flag"},
		{"app.version", "app.version"},
	} {
		got, limit := new(FindingBudget).RedactMetadataName(tc.text)
		if limit != WithinLimits || got != tc.want {
			t.Errorf("RedactMetadataName(%q) = %q, want %q", tc.text, got, tc.want)
		}
		// Content keeps the whole-candidate rule for the same text.
		if content, _ := new(FindingBudget).Redact(tc.text); content != tc.text {
			t.Errorf("Redact(%q) = %q, want it unchanged", tc.text, content)
		}
	}
}
