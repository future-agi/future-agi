package models

import (
	"testing"
)

// anchorCase is an echo whose short parts chain from an earlier credential
// while another echo already covers some of them. Only its id and LEAK/OK
// are reported: no credential-shaped value is written to the test log.
type anchorCase struct {
	id      string
	msg     string
	secrets []string
	want    string
}

// anchorCases are echoes of a credential recorded after rewrites, whose
// short parts after the marker chain from the echo of the credential the
// marker stands for, while a longer credential (or its front, or a long
// part, or a longer short part) found in the same message already covers
// the first of them. Each must go whole: a part that matches where an echo
// is already marked still ends where the next part starts.
func anchorCases() []anchorCase {
	const e0 = "SYNTHANC01"
	frame := func(echo string) string { return "lookup saw " + echo + " end" }
	whole := frame(redacted)
	chain := e0 + "Wj1Kv2Xq3"
	return []anchorCase{
		{"part-covered-by-a-longer-credential", frame(chain),
			[]string{e0, redacted + "Wj1", redacted + "Kv2", redacted + "Xq3", "Wj1Kv2X"}, whole},
		{"part-covered-by-a-credential-that-covers-most-of-the-chain", frame(chain),
			[]string{e0, redacted + "Wj1", redacted + "Kv2", redacted + "Xq3", "Wj1Kv2Xq"}, whole},
		{"three-parts-past-a-covered-part", frame(chain + "Yr4"),
			[]string{e0, redacted + "Wj1", redacted + "Kv2", redacted + "Xq3", redacted + "Yr4", "Wj1Kv2X"}, whole},
		{"part-covered-by-a-longer-short-part-recorded-first", frame(e0 + "Wj1Kv2"),
			[]string{e0, redacted + "Wj1K", redacted + "Wj1", redacted + "Kv2"}, whole},
		{"part-covered-by-a-longer-short-part-recorded-last", frame(e0 + "Wj1Kv2"),
			[]string{e0, redacted + "Wj1", redacted + "Wj1K", redacted + "Kv2"}, whole},
		{"part-covered-by-the-front-of-a-credential", frame(chain),
			[]string{e0, redacted + "Wj1", redacted + "Kv2", redacted + "Xq3", "Wj1Kv2X?QXQXQX"}, whole},
		{"part-covered-by-a-long-part-of-a-credential-that-holds-the-marker", frame(chain),
			[]string{e0, redacted + "Wj1", redacted + "Kv2", redacted + "Xq3", redacted + "Wj1Kv2X"}, whole},
		{"part-covered-in-two-echoes", "lookup saw " + chain + " and " + chain + " end",
			[]string{e0, redacted + "Wj1", redacted + "Kv2", redacted + "Xq3", "Wj1Kv2X"},
			"lookup saw " + redacted + " and " + redacted + " end"},
		{"prefix-parts-where-the-longer-covers-the-anchor-of-the-next", frame(e0 + "Wj1Kv2"),
			[]string{e0, redacted + "Wj1Kv", redacted + "Wj", redacted + "1Kv2"}, whole},
		{"parts-before-the-echo-where-a-longer-short-part-covers-another", frame("Kv2Wj1" + e0),
			[]string{e0, "Wj1" + redacted, "2Wj1" + redacted, "Kv" + redacted}, whole},
	}
}

func TestRedactSecretEchoesChainsPartsPastAnAlreadyCoveredPart(t *testing.T) {
	for _, c := range anchorCases() {
		if got := redactSecretEchoes(c.msg, c.secrets); got != c.want {
			t.Errorf("%s: LEAK", c.id)
		}
	}
}

// The same echoes go whole in every order the credentials were recorded
// in, with the same output.
func TestRedactSecretEchoesChainsPartsPastACoveredPartInEveryOrder(t *testing.T) {
	for _, c := range anchorCases() {
		n := 0
		permute(c.secrets, func(order []string) {
			if got := redactSecretEchoes(c.msg, order); got != c.want {
				t.Errorf("%s/order-%03d: LEAK", c.id, n)
			}
			n++
		})
	}
}

// permute calls f with every order of items (Heap's algorithm).
func permute(items []string, f func([]string)) {
	a := append([]string(nil), items...)
	c := make([]int, len(a))
	f(a)
	for i := 0; i < len(a); {
		if c[i] < i {
			if i%2 == 0 {
				a[0], a[i] = a[i], a[0]
			} else {
				a[c[i]], a[i] = a[i], a[c[i]]
			}
			f(a)
			c[i]++
			i = 0
			continue
		}
		c[i] = 0
		i++
	}
}

// A credential the message holds only in one recorded spelling (the one
// decoded from a %-encoded URL in a query value, or the one read through
// a JSON escape) goes where the message repeats that spelling.
func TestRedactCredentialsRemovesEchoOfTheOnlySpellingRecorded(t *testing.T) {
	for _, c := range []echoCase{
		{"decoded-from-a-percent-encoded-nested-url",
			"fetch https://h.invalid/cb?next=" + encodeN("https://u:SYNTHSPL01@h2.invalid/", 1) + " failed; lookup SYNTHSPL01: no such host",
			[]string{"SYNTHSPL01"}},
		{"decoded-from-a-twice-encoded-nested-url",
			"fetch https://h.invalid/cb?next=" + encodeN("https://u:SYNTHSPL02@h2.invalid/", 2) + " failed; lookup SYNTHSPL02: no such host",
			[]string{"SYNTHSPL02"}},
		{"read-through-a-json-escape",
			`{"error":"fetch https:\/\/u:SYNTH\u0026SPL03@h.invalid\/ failed; lookup SYNTH&SPL03: no such host"}`,
			[]string{"SYNTH&SPL03", "SPL03"}},
	} {
		checkEchoCase(t, c, RedactCredentials)
	}
}
