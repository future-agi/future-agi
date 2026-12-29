package models

import (
	"net/url"
	"strings"
	"testing"
)

// echoCase is one message for the echo-order regressions. Only its id and
// LEAK/OK are reported: no credential-shaped value is written to the test
// log. parts are the synthetic credential bodies (and their pieces) that
// must not survive anywhere in the redacted message.
type echoCase struct {
	id    string
	in    string
	parts []string
}

func checkEchoCase(t *testing.T, c echoCase, redact func(string) string) {
	t.Helper()
	got := redact(c.in)
	for _, p := range c.parts {
		if strings.Contains(got, p) {
			t.Errorf("%s: LEAK", c.id)
			return
		}
	}
}

// encodeN %-encodes s n times, as a URL nested n layers deep in a query
// value is written.
func encodeN(s string, n int) string {
	for range n {
		s = url.QueryEscape(s)
	}
	return s
}

// echoOrderCases builds messages where a credential removed early in the
// message is a piece of a longer credential removed later, and the longer
// one is repeated in plain text after its URL (as Go's "lookup" error
// does). The echo must go whole whichever credential was found first.
func echoOrderCases() []echoCase {
	const head = `https://h.invalid/cb?next=//u:SYNTHAPWD01@cdn.invalid/a%3Fu%3D`
	var cases []echoCase
	for n := 1; n <= 3; n++ {
		short := []string{"", "SYNTHBSHT1", "SYNTHBSHT2", "SYNTHBSHT3"}[n]
		nested := head + encodeN("https://u:"+short+"@h.invalid/", n)
		tail := "QXTAILPART" + string(rune('0'+n))
		front := "QXFRONTPRT" + string(rune('0'+n))
		long := short + tail
		cases = append(cases, echoCase{
			id:    "nested-password-is-front-of-later-echoed-password/n" + string(rune('0'+n)),
			in:    "fetch failed: " + nested + " then https://u:" + long + "@db.invalid/ lookup " + long + ": no such host",
			parts: []string{short, tail, long},
		})
		long = front + short
		cases = append(cases, echoCase{
			id:    "nested-password-is-end-of-later-echoed-password/n" + string(rune('0'+n)),
			in:    "fetch failed: " + nested + " then https://u:" + long + "@db.invalid/ lookup " + long + ": no such host",
			parts: []string{short, front, long},
		})
	}
	// The scheme-relative userinfo's password is found first at every
	// version; a later password that holds it must still go whole.
	for n := 1; n <= 3; n++ {
		nested := head + encodeN("https://u:SYNTHCTLB0@h.invalid/", n)
		tail := "QXCTLTAIL" + string(rune('0'+n))
		front := "QXCTLFRNT" + string(rune('0'+n))
		long := "SYNTHAPWD01" + tail
		cases = append(cases, echoCase{
			id:    "scheme-relative-password-is-front-of-later-echoed-password/n" + string(rune('0'+n)),
			in:    "fetch failed: " + nested + " then https://u:" + long + "@db.invalid/ lookup " + long + ": no such host",
			parts: []string{"SYNTH", tail, long},
		})
		long = front + "SYNTHAPWD01"
		cases = append(cases, echoCase{
			id:    "scheme-relative-password-is-end-of-later-echoed-password/n" + string(rune('0'+n)),
			in:    "fetch failed: " + nested + " then https://u:" + long + "@db.invalid/ lookup " + long + ": no such host",
			parts: []string{"SYNTH", front, long},
		})
	}
	// Two plain URLs: the shorter password comes first and is the front,
	// the end, or the middle of the later one, which is echoed.
	for _, c := range []struct{ id, short, long, extra string }{
		{"earlier-password-is-front-of-later-echoed-password", "SYNTHPLN01", "SYNTHPLN01QXPLNTAIL1", "QXPLNTAIL1"},
		{"earlier-password-is-end-of-later-echoed-password", "SYNTHPLN02", "QXPLNFRNT2SYNTHPLN02", "QXPLNFRNT2"},
		{"earlier-password-is-middle-of-later-echoed-password", "SYNTHPLN03", "QXPLNFRNT3SYNTHPLN03QXPLNTAIL3", "QXPLNTAIL3"},
	} {
		cases = append(cases, echoCase{
			id:    c.id,
			in:    "dial https://u:" + c.short + "@a.invalid/ failed; dial https://u:" + c.long + "@b.invalid/ failed: lookup " + c.long + ": no such host",
			parts: []string{"SYNTH", c.extra, "QXPLNFRNT3"},
		})
	}
	// Two removed credentials whose echoes overlap in the message: the end
	// of one is the start of the other. Every byte of either goes.
	cases = append(cases, echoCase{
		id:    "overlapping-echoes-of-two-passwords",
		in:    "dial https://u:SYNTHOVLAP1QXOVSHARED@a.invalid/ and https://u:QXOVSHAREDSYNTHOVLAP2@b.invalid/ failed: lookup SYNTHOVLAP1QXOVSHAREDSYNTHOVLAP2",
		parts: []string{"SYNTH", "QXOVSHARED", "OVLAP"},
	})
	// A credential whose echo repeats so that two copies overlap.
	cases = append(cases, echoCase{
		id:    "self-overlapping-echo-of-a-password",
		in:    "dial https://u:QXSELFQXSELF@a.invalid/ failed: lookup QXSELFQXSELFQXSELF",
		parts: []string{"QXSELF"},
	})
	return cases
}

func TestRedactCredentialsRemovesEchoWhicheverCredentialWasFoundFirst(t *testing.T) {
	for _, c := range echoOrderCases() {
		checkEchoCase(t, c, RedactCredentials)
		checkEchoCase(t, echoCase{c.id + "/cut", c.in, c.parts}, func(s string) string { return RedactCutText(s, true) })
	}
}

// The result does not depend on the order the credentials were found in:
// the same credentials listed in any order redact a message the same way.
func TestRedactSecretEchoesDoesNotDependOnOrder(t *testing.T) {
	msg := "lookup SYNTHORD01QXORDTAIL and QXORDFRONTSYNTHORD01 and SYNTHORD01 and QXORDFRONTSYNTHORD01QXORDTAIL"
	secrets := []string{"SYNTHORD01", "SYNTHORD01QXORDTAIL", "QXORDFRONTSYNTHORD01", "QXORDFRONTSYNTHORD01QXORDTAIL"}
	want := redactSecretEchoes(msg, secrets)
	for _, p := range []string{"SYNTH", "QXORD"} {
		if strings.Contains(want, p) {
			t.Fatalf("order 0: LEAK")
		}
	}
	perms := [][]int{{3, 2, 1, 0}, {1, 0, 3, 2}, {2, 3, 0, 1}, {0, 3, 1, 2}}
	for k, p := range perms {
		got := redactSecretEchoes(msg, []string{secrets[p[0]], secrets[p[1]], secrets[p[2]], secrets[p[3]]})
		if got != want {
			t.Errorf("order %d: result differs", k+1)
		}
	}
}

// A nested value can be read for a credential only after a scheme-relative
// userinfo inside it was already replaced, so the credential recorded holds
// the marker where that userinfo's password was. Its plain-text echo, which
// holds the password itself, must still go whole: every part of it.
func TestRedactCredentialsRemovesEchoOfCredentialRecordedAfterARewrite(t *testing.T) {
	var cases []echoCase
	for _, c := range []struct{ id, front, sep, encSep, mid, pw string }{
		{"echo-of-credential-recorded-after-rewrite/slash", "SYNTHRWFR1", "/", "%2F", "QXRWMIDL01", "SYNTHRWPW1"},
		{"echo-of-credential-recorded-after-rewrite/short-front", "ab", "/", "%2F", "QXRWMIDL02", "SYNTHRWPW2"},
		{"echo-of-credential-recorded-after-rewrite/query", "SYNTHRWFR3", "?", "%3F", "QXRWMIDL03", "SYNTHRWPW3"},
		{"echo-of-credential-recorded-after-rewrite/fragment", "SYNTHRWFR4", "#", "%23", "QXRWMIDL04", "SYNTHRWPW4"},
	} {
		parts := []string{c.mid, c.pw}
		if len(c.front) >= minEchoLen {
			parts = append(parts, c.front)
		}
		cases = append(cases, echoCase{
			id:    c.id,
			in:    "GET https://o.invalid/cb?next=http%3A%2F%2Fhost%3A" + c.front + c.encSep + c.mid + "=//u:" + c.pw + "@h.invalid failed; saw " + c.front + c.sep + c.mid + "=//u:" + c.pw + " end",
			parts: parts,
		})
	}
	for _, c := range cases {
		checkEchoCase(t, c, RedactCredentials)
		checkEchoCase(t, echoCase{c.id + "/cut", c.in, c.parts}, func(s string) string { return RedactCutText(s, true) })
		checkEchoCase(t, echoCase{c.id + "/uncut", c.in, c.parts}, func(s string) string { return RedactCutText(s, false) })
	}
}

// The text next to the marker in a credential recorded after a rewrite can
// be shorter than minEchoLen: a short password front, or none, before a
// scheme-relative token. Where the echo holds that text right against the
// earlier credential, it goes with it.
func TestRedactCredentialsRemovesShortTextBesideTheEarlierCredentialInAnEcho(t *testing.T) {
	const pfx = "GET https://o.invalid/cb?next="
	mk := func(front, user, token string) string {
		return pfx + "http%3A%2F%2Fu%3A" + front + "=//" + user + token + "@h.invalid failed; saw " + front + "=//" + user + token + " end"
	}
	cases := []echoCase{
		{"short-front-before-token", mk("Qz", "", "SYNTHSHRT01"), []string{"SYNTH", "Qz=//"}},
		{"short-front-before-empty-user", mk("Q", ":", "SYNTHSHRT02"), []string{"SYNTH", "Q=//:"}},
		{"no-front-before-token", mk("", "", "SYNTHSHRT03"), []string{"SYNTH", "saw =//"}},
		{"short-front-before-token/nested-twice", pfx + encodeN(encodeN("http://u:", 1)+"Qz=//SYNTHSHRT04@h.invalid", 1) + " failed; saw Qz=//SYNTHSHRT04 end", []string{"SYNTH", "Qz=//"}},
	}
	for _, c := range cases {
		checkEchoCase(t, c, RedactCredentials)
		checkEchoCase(t, echoCase{c.id + "/cut", c.in, c.parts}, func(s string) string { return RedactCutText(s, true) })
		checkEchoCase(t, echoCase{c.id + "/uncut", c.in, c.parts}, func(s string) string { return RedactCutText(s, false) })
	}
}

// Every part of a removed credential that holds the marker, however short,
// goes where the echo holds it against the credential the marker stands
// for: in the middle, at either end, or when the part is itself a piece of
// the marker.
func TestRedactSecretEchoesRemovesShortPartsBesideAnEarlierCredential(t *testing.T) {
	const a, b = "SYNTHMKPA1", "SYNTHMKPB2"
	const x, y = "QXMKPRTX01", "QXMKPRTY02"
	for _, c := range []struct {
		id      string
		msg     string
		secrets []string
		parts   []string
	}{
		{"short-part-between-two-markers", "e " + x + a + "Qz" + b + y + " e", []string{a, b, x + redacted + "Qz" + redacted + y}, []string{"SYNTH", "QX", "Qz"}},
		{"short-part-before-the-marker", "e Qz=//" + a + x + " e", []string{a, "Qz=//" + redacted + x}, []string{"SYNTH", "QX", "Qz"}},
		{"short-part-after-the-marker", "e " + x + a + "Qz! e", []string{a, x + redacted + "Qz!"}, []string{"SYNTH", "QX", "Qz"}},
		{"part-that-is-a-piece-of-the-marker", "e REDACT" + a + " e", []string{a, "REDACT" + redacted}, []string{"SYNTH", "REDACTREDACTED"}},
	} {
		got := redactSecretEchoes(c.msg, c.secrets)
		for _, p := range c.parts {
			if strings.Contains(got, p) {
				t.Errorf("%s: LEAK", c.id)
				break
			}
		}
	}
}

// echoFullyRemoved says the text between "saw " and " end" holds nothing
// but markers.
func echoFullyRemoved(out string) bool {
	i := strings.LastIndex(out, "saw ")
	if i < 0 {
		return true
	}
	rest := out[i+len("saw "):]
	j := strings.Index(rest, " end")
	if j < 0 {
		return false
	}
	return strings.ReplaceAll(rest[:j], redacted, "") == ""
}

// Rewrites can chain: a credential recorded after a rewrite holds a marker
// for one recorded after an earlier rewrite, which holds a marker of its
// own. Its echo must go whole, whatever short text each layer adds and in
// whichever order the credentials were recorded.
func TestRedactCredentialsRemovesEchoOfACredentialRecordedAfterChainedRewrites(t *testing.T) {
	const pfx = "GET https://o.invalid/cb?next="
	for _, c := range []struct{ id, front, user, short, token, inner string }{
		{"chained-rewrites/two-byte-part", "", "u", "Qz", "SYNTHCHN01", "=//"},
		{"chained-rewrites/no-part", "", "u", "", "SYNTHCHN02", "=//"},
		{"chained-rewrites/one-byte-part", "", "v", "Q", "SYNTHCHN03", "=//"},
		{"chained-rewrites/inner-user-and-password", "", "u", "", "SYNTHCHN04", "=//x:"},
		{"chained-rewrites/outer-front", "K", "u", "Qz", "SYNTHCHN05", "=//"},
	} {
		in := pfx + encodeN("http://w:"+c.front, 2) + encodeN("=//"+c.user+":"+c.short, 1) + c.inner + c.token + "@h1.invalid failed; saw " + c.front + "=//" + c.user + ":" + c.short + c.inner + c.token + " end"
		for _, r := range []struct {
			id string
			fn func(string) string
		}{{"", RedactCredentials}, {"/cut", func(s string) string { return RedactCutText(s, true) }}, {"/uncut", func(s string) string { return RedactCutText(s, false) }}} {
			if got := r.fn(in); strings.Contains(got, "SYNTH") || !echoFullyRemoved(got) {
				t.Errorf("%s%s: LEAK", c.id, r.id)
			}
		}
	}
}

func TestRedactSecretEchoesRemovesChainedShortPartsInAnyOrder(t *testing.T) {
	const e0 = "SYNTHCHD001"
	for _, c := range []struct {
		id      string
		echo    string
		secrets []string
	}{
		{"chain-of-parts-before", "Kv" + "Wj" + e0, []string{e0, "Wj" + redacted, "Kv" + redacted}},
		{"chain-of-parts-before/outer-recorded-first", "Kv" + "Wj" + e0, []string{e0, "Kv" + redacted, "Wj" + redacted}},
		{"chain-of-parts-after", e0 + "Wj" + "Kv", []string{e0, redacted + "Wj", redacted + "Kv"}},
		{"chain-of-parts-both-sides", "Kv" + "Wj" + e0 + "Xq" + "Yr", []string{e0, "Wj" + redacted + "Xq", "Kv" + redacted + "Yr"}},
		{"chain-of-parts-that-are-pieces-of-the-marker", "ACT" + "RED" + e0, []string{e0, "RED" + redacted, "ACT" + redacted}},
	} {
		if got := redactSecretEchoes("lookup saw "+c.echo+" end", c.secrets); strings.Contains(got, "SYNTH") || !echoFullyRemoved(got) {
			t.Errorf("%s: LEAK", c.id)
		}
	}
}

// Removing echoes never makes the message more than a third longer: every
// marker stands for at least minEchoLen bytes, short parts beside an echo
// included.
func TestRedactSecretEchoesKeepsOutputGrowthBounded(t *testing.T) {
	const e = "SYNTHGRW01"
	msg := strings.Repeat("X"+e+"Y", 1<<12)
	got := redactSecretEchoes(msg, []string{e, "X" + redacted + "Y"})
	if strings.Contains(got, "SYNTH") {
		t.Errorf("growth: LEAK")
	}
	if len(got)*minEchoLen > len(msg)*len(redacted) {
		t.Errorf("growth: output grew more than %d/%d", len(redacted), minEchoLen)
	}
}
