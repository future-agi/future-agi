package recognize

import (
	"net/netip"
	"regexp"
	"strings"
)

// IpRecognizer has three patterns, each scanned on its own and each checked by
// invalidate_result (ipaddress.ip_address must accept the match; here
// netip.ParseAddr):
//
//	I1 "IPv4", score 0.6:
//	\b(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\b
//
//	I2 "IPv6", score 0.6: \b( A1 | A2 | ... | A12 )\b with the twelve
//	alternatives below.
//
//	I3 "IPv6", score 0.1: the bare literal "::", no word boundaries.
var (
	ipv4RE = regexp.MustCompile(ipv4Pattern())
	ipv6RE = regexp.MustCompile(ipv6Pattern())
)

const (
	ipv4ScoreI1 = 0.6
	ipv6ScoreI2 = 0.6
	ipv6ScoreI3 = 0.1
)

// ipv4Pattern is I1. The match starts and ends with a digit, so both \b
// become one consumed non-word rune.
func ipv4Pattern() string {
	const octet = `(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)`
	return nonWordRE + octet + `\.` + octet + `\.` + octet + `\.` + octet + nonWordRE
}

// ipv6Alt is one alternative of I2 and whether its last character is a word
// character (a hex digit, a decimal digit or a zone letter) or ':'.
type ipv6Alt struct {
	body    string
	endWord bool
}

// ipv6Pattern is I2. A leading \b before ':' needs a word rune before it, and
// before a hex digit a non-word rune; a trailing \b after ':' needs a word rune
// after it, and after a word character a non-word rune. The alternatives are
// therefore grouped by their first character (at any position only one group
// can match) and each carries its own trailing context, in Python's order.
// Alternative 9, ":((:h{1,4}){1,7}|:)", is split into its two branches, in
// order. IGNORECASE matters for the "fe80" and "ffff" literals and the zone
// class, so every body is case-insensitive.
func ipv6Pattern() string {
	const (
		h  = `[0-9a-fA-F]`
		v4 = `(?:(?:25[0-5]|(?:2[0-4]|1{0,1}[0-9]){0,1}[0-9])\.){3}(?:25[0-5]|(?:2[0-4]|1{0,1}[0-9]){0,1}[0-9])`
	)
	hexStart := []ipv6Alt{
		{`(?:` + h + `{1,4}:){7}` + h + `{1,4}`, true},
		{`(?:` + h + `{1,4}:){1,7}:`, false},
		{`(?:` + h + `{1,4}:){1,6}:` + h + `{1,4}`, true},
		{`(?:` + h + `{1,4}:){1,5}(?::` + h + `{1,4}){1,2}`, true},
		{`(?:` + h + `{1,4}:){1,4}(?::` + h + `{1,4}){1,3}`, true},
		{`(?:` + h + `{1,4}:){1,3}(?::` + h + `{1,4}){1,4}`, true},
		{`(?:` + h + `{1,4}:){1,2}(?::` + h + `{1,4}){1,5}`, true},
		{h + `{1,4}:(?:(?::` + h + `{1,4}){1,6})`, true},
		{`fe80:(?::` + h + `{0,4}){0,4}%[0-9a-zA-Z]{1,}`, true},
		{`(?:` + h + `{1,4}:){1,4}:` + v4, true},
	}
	colonStart := []ipv6Alt{
		{`:(?::` + h + `{1,4}){1,7}`, true},
		{`::`, false},
		{`::(?:ffff(?::0{1,4}){0,1}:){0,1}` + v4, true},
	}
	return `(?:` + nonWordRE + ipv6Group(hexStart) + `|` + wordRE + ipv6Group(colonStart) + `)`
}

func ipv6Group(alts []ipv6Alt) string {
	parts := make([]string, len(alts))
	for i, a := range alts {
		after := wordRE
		if a.endWord {
			after = nonWordRE
		}
		parts[i] = `(?i:` + a.body + `)` + after
	}
	return `(?:` + strings.Join(parts, `|`) + `)`
}

func findIPs(w string, out []Finding) []Finding {
	if strings.IndexByte(w, '.') >= 0 {
		out = scanPattern(w, ipv4RE, EntityIP, ipScore(ipv4ScoreI1), out)
	}
	if strings.IndexByte(w, ':') < 0 {
		return out
	}
	out = scanPattern(w, ipv6RE, EntityIP, ipScore(ipv6ScoreI2), out)
	text := w[1 : len(w)-1]
	for i := 0; ; {
		j := strings.Index(text[i:], "::")
		if j < 0 {
			break
		}
		start := i + j
		if ipValid("::") {
			out = append(out, Finding{Entity: EntityIP, Start: start, End: start + 2, Score: ipv6ScoreI3})
		}
		i = start + 2
	}
	return out
}

func ipScore(score float64) func(string) float64 {
	return func(match string) float64 {
		if !ipValid(match) {
			return 0
		}
		return score
	}
}

// ipValid stands in for ipaddress.ip_address not raising ValueError.
func ipValid(s string) bool {
	_, err := netip.ParseAddr(s)
	return err == nil
}
