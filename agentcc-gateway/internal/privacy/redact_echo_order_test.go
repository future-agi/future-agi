package privacy_test

import (
	"net/url"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

func encodeTimes(s string, n int) string {
	for range n {
		s = url.QueryEscape(s)
	}
	return s
}

// The privacy scrubber removes the echo of a credential whole when a
// shorter credential found earlier in the message is a piece of it, and
// agrees with models. Only case ids and LEAK/OK are reported.
func TestPrivacyRedactsEchoWhicheverCredentialWasFoundFirst(t *testing.T) {
	const head = `could not fetch https://provider.invalid/cb?next=//u:SYNTHPAPW01@cdn.invalid/a%3Fu%3D`
	type pcase struct {
		id    string
		in    string
		parts []string
	}
	var cases []pcase
	for n := 1; n <= 3; n++ {
		d := string(rune('0' + n))
		short := "SYNTHPBSH" + d
		nested := head + encodeTimes("https://u:"+short+"@h.invalid/", n)
		tail, front := "QXPTAILPT"+d, "QXPFRONTP"+d
		for _, c := range []struct{ id, long, extra string }{
			{"nested-password-is-front-of-later-echoed-password/n" + d, short + tail, tail},
			{"nested-password-is-end-of-later-echoed-password/n" + d, front + short, front},
			{"scheme-relative-password-is-front-of-later-echoed-password/n" + d, "SYNTHPAPW01" + tail, tail},
			{"scheme-relative-password-is-end-of-later-echoed-password/n" + d, front + "SYNTHPAPW01", front},
		} {
			cases = append(cases, pcase{
				id:    c.id,
				in:    nested + " for image_url, then https://u:" + c.long + "@db.invalid/ lookup " + c.long + ": no such host",
				parts: []string{"SYNTH", c.extra},
			})
		}
	}
	cases = append(cases,
		pcase{"earlier-password-is-front-of-later-echoed-password",
			"dial https://u:SYNTHPPLN1@a.invalid/ failed; dial https://u:SYNTHPPLN1QXPPLTAIL@b.invalid/ failed: lookup SYNTHPPLN1QXPPLTAIL",
			[]string{"SYNTH", "QXPPLTAIL"}},
		pcase{"overlapping-echoes-of-two-passwords",
			"dial https://u:SYNTHPOVL1QXPOVSHRD@a.invalid/ and https://u:QXPOVSHRDSYNTHPOVL2@b.invalid/ failed: lookup SYNTHPOVL1QXPOVSHRDSYNTHPOVL2",
			[]string{"SYNTH", "QXPOVSHRD", "POVL"}},
	)
	for _, c := range cases {
		got := privacy.RedactCredentials(c.in, func(string) string { return "REDACTED" })
		want := models.RedactCredentials(c.in)
		for _, p := range c.parts {
			if strings.Contains(got, p) {
				t.Errorf("%s: privacy LEAK", c.id)
				break
			}
		}
		for _, p := range c.parts {
			if strings.Contains(want, p) {
				t.Errorf("%s: models LEAK", c.id)
				break
			}
		}
		if got != want {
			t.Errorf("%s: privacy and models disagree", c.id)
		}
	}
}

// The privacy scrubber removes, whole, the plain-text echo of a credential
// read from a nested value after a scheme-relative userinfo inside it was
// replaced, and agrees with models.
func TestPrivacyRedactsEchoOfCredentialRecordedAfterARewrite(t *testing.T) {
	for _, c := range []struct{ id, sep, encSep, front, mid, pw string }{
		{"echo-of-credential-recorded-after-rewrite/slash", "/", "%2F", "SYNTHPRWF1", "QXPRWMID01", "SYNTHPRWP1"},
		{"echo-of-credential-recorded-after-rewrite/query", "?", "%3F", "SYNTHPRWF2", "QXPRWMID02", "SYNTHPRWP2"},
	} {
		in := "GET https://o.invalid/cb?next=http%3A%2F%2Fhost%3A" + c.front + c.encSep + c.mid + "=//u:" + c.pw + "@h.invalid failed; saw " + c.front + c.sep + c.mid + "=//u:" + c.pw + " end"
		got := privacy.RedactCredentials(in, func(string) string { return "REDACTED" })
		want := models.RedactCredentials(in)
		for _, p := range []string{"SYNTH", c.mid} {
			if strings.Contains(got, p) {
				t.Errorf("%s: privacy LEAK", c.id)
				break
			}
		}
		for _, p := range []string{"SYNTH", c.mid} {
			if strings.Contains(want, p) {
				t.Errorf("%s: models LEAK", c.id)
				break
			}
		}
		if got != want {
			t.Errorf("%s: privacy and models disagree", c.id)
		}
	}
}

// The privacy scrubber also removes the short text that sits right against
// the earlier credential in such an echo, and agrees with models.
func TestPrivacyRemovesShortTextBesideTheEarlierCredentialInAnEcho(t *testing.T) {
	const pfx = "could not fetch https://provider.invalid/cb?next=http%3A%2F%2Fu%3A"
	for _, c := range []struct{ id, front, user, token, shown string }{
		{"short-front-before-token", "Qz", "", "SYNTHPSHT1", "Qz=//"},
		{"short-front-before-empty-user", "Q", ":", "SYNTHPSHT2", "Q=//:"},
	} {
		in := pfx + c.front + "=//" + c.user + c.token + "@h.invalid failed; saw " + c.front + "=//" + c.user + c.token + " end"
		got := privacy.RedactCredentials(in, func(string) string { return "REDACTED" })
		want := models.RedactCredentials(in)
		if strings.Contains(got, "SYNTH") || strings.Contains(got, c.shown) {
			t.Errorf("%s: privacy LEAK", c.id)
		}
		if strings.Contains(want, "SYNTH") || strings.Contains(want, c.shown) {
			t.Errorf("%s: models LEAK", c.id)
		}
		if got != want {
			t.Errorf("%s: privacy and models disagree", c.id)
		}
	}
}

// The privacy scrubber removes the echo of a credential recorded after
// chained rewrites, and agrees with models.
func TestPrivacyRemovesEchoOfACredentialRecordedAfterChainedRewrites(t *testing.T) {
	const pfx = "could not fetch https://provider.invalid/cb?next="
	for _, c := range []struct{ id, user, short, token string }{
		{"chained-rewrites/two-byte-part", "u", "Qz", "SYNTHPCHN1"},
		{"chained-rewrites/no-part", "u", "", "SYNTHPCHN2"},
	} {
		echo := "=//" + c.user + ":" + c.short + "=//" + c.token
		in := pfx + encodeTimes("http://w:", 2) + encodeTimes("=//"+c.user+":"+c.short, 1) + "=//" + c.token + "@h1.invalid failed; saw " + echo + " end"
		got := privacy.RedactCredentials(in, func(string) string { return "REDACTED" })
		want := models.RedactCredentials(in)
		if strings.Contains(got, "SYNTH") || strings.Contains(got, "saw =//") || strings.Contains(got, c.user+":") {
			t.Errorf("%s: privacy LEAK", c.id)
		}
		if strings.Contains(want, "SYNTH") || strings.Contains(want, "saw =//") || strings.Contains(want, c.user+":") {
			t.Errorf("%s: models LEAK", c.id)
		}
		if got != want {
			t.Errorf("%s: privacy and models disagree", c.id)
		}
	}
}
