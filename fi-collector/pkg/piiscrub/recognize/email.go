package recognize

import (
	"regexp"
	"strings"

	"github.com/future-agi/future-agi/fi-collector/pkg/piiscrub/recognize/suffixlist"
)

// EmailRecognizer, pattern "Email (Medium)", score 0.5, validated by
// tldextract (a valid match scores 1.0, an invalid one is dropped):
//
//	\b((([!#$%&'*+\-/=?^_`{|}~\w])|([!#$%&'*+\-/=?^_`{|}~\w][!#$%&'*+\-/=?^_`{|}~\.\w]{0,}[!#$%&'*+\-/=?^_`{|}~\w]))[@]\w+([-.]\w+)*\.\w+([-.]\w+)*)\b
//
// Rewrite for Go:
//   - The local part "one class char | class char, run, class char" becomes
//     "class char, then optionally (lazily, so the single-char alternative is
//     still tried first) run and class char".
//   - The leading \b depends on the first character: a word character needs a
//     non-word rune before it, a symbol needs a word rune before it. The two
//     cases are separate alternatives, each consuming its context rune.
//   - The match always ends with a word character, so the trailing \b is one
//     consumed non-word rune.
//   - \x60 is the backtick.
var emailRE = regexp.MustCompile(emailPattern())

func emailPattern() string {
	const (
		symbols     = `!#$%&'*+\-/=?^\x60{|}~`
		classSyms   = `!#$%&'*+\-/=?^_\x60{|}~`
		middleExtra = `.`
	)
	edge := "[" + classSyms + wordClass + "]"
	middle := "[" + classSyms + middleExtra + wordClass + "]"
	return `(?:` + nonWordRE + wordRE + `|` + wordRE + `[` + symbols + `])` +
		`(?:` + middle + `*` + edge + `)??` +
		`@` + wordRE + `+(?:[-.]` + wordRE + `+)*\.` + wordRE + `+(?:[-.]` + wordRE + `+)*` +
		nonWordRE
}

func findEmails(w string, out []Finding) []Finding {
	if strings.IndexByte(w, '@') < 0 {
		return out
	}
	return scanPattern(w, emailRE, EntityEmail, func(match string) float64 {
		if emailHasDomain(match) {
			return 1
		}
		return 0
	}, out)
}

// emailHasDomain is tldextract.extract(match).fqdn != "" with the default
// extractor (ICANN suffixes only, private suffixes ignored).
//
// tldextract treats the whole match as a URL: the host is what follows the
// last "@" of the part before the first "/", "?" or "#". The fqdn is non-empty
// when a non-empty domain label immediately precedes a listed ICANN suffix.
func emailHasDomain(match string) bool {
	labels := strings.Split(fullStops.Replace(lenientNetloc(match)), ".")
	i := suffixlist.SuffixStart(labels)
	return i > 0 && i < len(labels) && labels[i-1] != ""
}

// fullStops maps the ideographic and fullwidth full stops tldextract accepts
// as label separators to ".".
var fullStops = strings.NewReplacer("。", ".", "．", ".", "｡", ".")

// lenientNetloc is tldextract's lenient_netloc: the host part of a URL-like
// string.
func lenientNetloc(url string) string {
	authority := schemelessURL(url)
	for _, sep := range []byte{'/', '?', '#'} {
		if i := strings.IndexByte(authority, sep); i >= 0 {
			authority = authority[:i]
		}
	}
	host := authority
	if i := strings.LastIndexByte(host, '@'); i >= 0 {
		host = host[i+1:]
	}
	if strings.HasPrefix(host, "[") {
		if i := strings.IndexByte(host, ']'); i >= 0 {
			return host[:i+1]
		}
	}
	if i := strings.IndexByte(host, ':'); i >= 0 {
		host = host[:i]
	}
	host = strings.TrimSpace(host)
	return strings.TrimRight(host, ".。．｡")
}

// schemelessURL is tldextract's _schemeless_url.
func schemelessURL(url string) string {
	i := strings.Index(url, "//")
	if i == 0 {
		return url[2:]
	}
	if i < 2 || url[i-1] != ':' || !isSchemeOnly(url[:i-1]) {
		return url
	}
	return url[i+2:]
}

// isSchemeOnly reports whether s holds only urllib's scheme characters.
func isSchemeOnly(s string) bool {
	for i := 0; i < len(s); i++ {
		c := s[i]
		ok := 'a' <= c && c <= 'z' || 'A' <= c && c <= 'Z' || '0' <= c && c <= '9' || c == '+' || c == '-' || c == '.'
		if !ok {
			return false
		}
	}
	return true
}
