package models

import (
	"net/url"
	"strings"
	"testing"
)

// r4Case is one input for the round 4 regressions. Only its id and LEAK/OK
// are reported: no credential-shaped value is written to the test log.
type r4Case struct{ id, in string }

// r4Check fails the case when a synthetic credential body survives redaction
// or the text before the query value is not kept as written.
func r4Check(t *testing.T, c r4Case, keep string, redact func(string) string) {
	t.Helper()
	got := redact(c.in)
	if strings.Contains(got, "SYNTH") {
		t.Errorf("%s: LEAK", c.id)
		return
	}
	if !strings.HasPrefix(got, keep) {
		t.Errorf("%s: OK, but the text before the value changed", c.id)
	}
}

func r4Cut(s string) string { return RedactCutText(s, true) }

// R3-depth-3: a query value that starts with a scheme-relative token-shaped
// word, then a "/" and a later "@" before a dotted host, is rewritten by the
// scheme-relative fallback. A %-encoded credential URL later in the same
// value must still lose its credential.
func TestRedactFixFwdR4_R3Depth3(t *testing.T) {
	const keep = `https://h.invalid/cb?next=`
	enc1 := url.QueryEscape("https://u:SYNTHR3D301@h.invalid/")
	enc2 := url.QueryEscape(url.QueryEscape("https://u:SYNTHR3D302@h.invalid/"))
	encTok := url.QueryEscape("https://h.invalid/?access_token=SYNTHR3D303")
	encUser := url.QueryEscape("//SYNTHR3D304@h.invalid/")
	for _, c := range []r4Case{
		{"R3-depth-3/decoy-then-adjacent-encoded", keep + `//dec0y1234/x@cdn.invalid/a` + enc1},
		{"R3-depth-3/decoy-then-literal-pair-encoded", keep + `//dec0y1234/x@cdn.invalid/a?u=` + enc1},
		{"R3-depth-3/decoy-then-encoded-pair", keep + `//dec0y1234/x@cdn.invalid/a%3Fu%3D` + enc1},
		{"R3-depth-3/decoy-then-double-encoded", keep + `//dec0y1234/x@cdn.invalid/a%3Fu%3D` + enc2},
		{"R3-depth-3/decoy-then-encoded-token-pair", keep + `//dec0y1234/x@cdn.invalid/a%3Fu%3D` + encTok},
		{"R3-depth-3/decoy-then-encoded-scheme-relative", keep + `//dec0y1234/x@cdn.invalid/a%3Fu%3D` + encUser},
		{"R3-depth-3/decoy-then-encoded-pair-then-plain-pair", keep + `//dec0y1234/x@cdn.invalid/a%3Fu%3D` + enc1 + `&alt=media`},
	} {
		t.Run(c.id, func(t *testing.T) {
			r4Check(t, c, keep, RedactCredentials)
			r4Check(t, r4Case{c.id + "/cut", c.in}, "", r4Cut)
			r4Check(t, r4Case{c.id + "/message", "fetch failed: " + c.in + " (image_url)"}, "fetch failed: "+keep, RedactCredentials)
		})
	}
}

// SRS-1: a scheme-relative userinfo with a "/" in its password, rewritten
// by the slash branch, must not end the reading of the value: a %-encoded
// credential URL later in the same value still loses its credential.
func TestRedactFixFwdR4_SRS1(t *testing.T) {
	const keep = `https://h.invalid/cb?next=`
	enc1 := url.QueryEscape("https://u:SYNTHSRS102@h.invalid/")
	enc2 := url.QueryEscape(url.QueryEscape("https://u:SYNTHSRS103@h.invalid/"))
	encTok := url.QueryEscape("https://h.invalid/?key=SYNTHSRS104")
	for _, c := range []r4Case{
		{"SRS-1/slash-password-then-adjacent-encoded", keep + `//u:SYNTHSRS101/x@cdn.invalid/a` + enc1},
		{"SRS-1/slash-password-then-literal-pair-encoded", keep + `//u:SYNTHSRS101/x@cdn.invalid/a?u=` + enc1},
		{"SRS-1/slash-password-then-encoded-pair", keep + `//u:SYNTHSRS101/x@cdn.invalid/a%3Fu%3D` + enc1},
		{"SRS-1/slash-password-then-double-encoded", keep + `//u:SYNTHSRS101/x@cdn.invalid/a%3Fu%3D` + enc2},
		{"SRS-1/slash-password-then-encoded-token-pair", keep + `//u:SYNTHSRS101/x@cdn.invalid/a%3Fu%3D` + encTok},
	} {
		t.Run(c.id, func(t *testing.T) {
			r4Check(t, c, keep, RedactCredentials)
			r4Check(t, r4Case{c.id + "/cut", c.in}, "", r4Cut)
			r4Check(t, r4Case{c.id + "/message", "fetch failed: " + c.in + " (image_url)"}, "fetch failed: "+keep, RedactCredentials)
		})
	}
}
