package models

import "strings"

// RedactCutText redacts credentials in s, a text that may have been cut short
// before it reached the caller (a body read only up to a limit).
//
// A URL cut inside its userinfo or its query no longer shows the "@" or the
// parameter name that marks what follows as a credential, so RedactCredentials
// alone would leave the front of the credential in place. When cut is true
// and the text ends inside a URL, that is, after the last byte that ends a URL
// for certain (a space, a line break, a '"', '<' or '>', or a backslash that
// does not start a URL escape) there is a scheme separator, literal or
// JSON-escaped, the URL is replaced from its scheme start to the end of the
// text with REDACTED. Nothing of a URL that runs to the cut is known to be
// free of a credential, so all of it goes; every byte before it is kept.
func RedactCutText(s string, cut bool) string {
	out := RedactCredentials(s)
	if !cut {
		return out
	}
	from := lastHardURLEnd(out) + 1
	i, _ := schemeSeparator(out[from:])
	if i < 0 {
		// A scheme-relative URL (//TOKEN..., //user:pw...) cut before its
		// "@" goes the same way.
		if j := cutSchemeRelative(out, from); j >= 0 {
			return out[:j] + redacted
		}
		return out
	}
	start := from + i
	for start > from && isSchemeByte(out[start-1]) {
		start--
	}
	return out[:start] + redacted
}

// lastHardURLEnd returns the index of the last byte of s that ends any URL it
// is in, or -1. A ',', a '\” or a tab can sit inside a URL, so none of them
// counts; a backslash counts only when it does not start an escape a URL can
// be written with, and an escape the text was cut inside does not count.
func lastHardURLEnd(s string) int {
	last := -1
	for j := 0; j < len(s); {
		b := s[j]
		if b == '\\' {
			if _, n := urlEscape(s[j:]); n > 0 {
				j += n
				continue
			}
			if partialEscape(s[j:]) {
				break
			}
			last = j
			j++
			continue
		}
		if isURLTerminator(b) && !isSoftTerminator(b) {
			last = j
		}
		j++
	}
	return last
}

// partialEscape reports whether s, which starts with a backslash, is only the
// front of a JSON escape a URL can be written with: backslashes, then
// optionally a 'u' and fewer than four hex digits, and nothing more.
func partialEscape(s string) bool {
	p := 0
	for p < len(s) && s[p] == '\\' {
		p++
	}
	t := s[p:]
	if t == "" {
		return true
	}
	if t[0] != 'u' || len(t) > 4 {
		return false
	}
	for k := 1; k < len(t); k++ {
		c := t[k]
		if !(c >= '0' && c <= '9' || c >= 'a' && c <= 'f' || c >= 'A' && c <= 'F') {
			return false
		}
	}
	return true
}

// cutSchemeRelative returns the index of the first "//" at or after from
// that starts a scheme-relative URL (at from, or after a space, quote,
// bracket, "=" or ","), with bytes after it, or -1.
func cutSchemeRelative(s string, from int) int {
	for i := from; i < len(s); {
		k := strings.Index(s[i:], "//")
		if k < 0 {
			return -1
		}
		j := i + k
		if (j == from || strings.IndexByte(" \t\n\r\"'(<[{=,", s[j-1]) >= 0) && j+2 < len(s) {
			return j
		}
		i = j + 2
	}
	return -1
}
