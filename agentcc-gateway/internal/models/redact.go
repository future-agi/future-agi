package models

import (
	"encoding/json"
	"net/url"
	"regexp"
	"slices"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
)

// redacted replaces a credential wherever one is found.
const redacted = "REDACTED"

// minSecretLen is the shortest value RedactSecrets removes verbatim. Anything
// shorter would match ordinary words in the message.
const minSecretLen = 8

// tokenStart is what may come right before a key or a bearer scheme: the start
// of the text, a character no token contains, or a JSON escape (a backslash
// and a letter, or a backslash, u and four hex digits), whose last character
// would otherwise read as part of the token. It is captured, and written
// back, because RE2 has no lookbehind.
const tokenStart = `(^|[^A-Za-z0-9_]|\\(?:[bfnrt]|u[0-9A-Fa-f]{4}))`

// keyShapes matches the provider credential formats most often quoted back in
// an upstream's error text: sk- keys (OpenAI, Anthropic, DeepSeek and others),
// Google, Groq, xAI, Perplexity, Hugging Face, Replicate and NVIDIA keys, and
// AWS access key IDs. Each has a fixed prefix and a long tail, so model names
// and ordinary words are left alone.
var keyShapes = regexp.MustCompile(tokenStart + `(?:` +
	`sk-[A-Za-z0-9_\-]{20,}` +
	`|AIza[0-9A-Za-z_\-]{30,}` +
	`|gsk_[A-Za-z0-9]{20,}` +
	`|xai-[A-Za-z0-9]{20,}` +
	`|pplx-[A-Za-z0-9]{20,}` +
	`|hf_[A-Za-z0-9]{20,}` +
	`|r8_[A-Za-z0-9]{20,}` +
	`|nvapi-[A-Za-z0-9_\-]{20,}` +
	`|(?:AKIA|ASIA)[0-9A-Z]{16}` +
	`)`)

// bearerToken matches an Authorization value quoted back in a message. The
// token class is RFC 6750's b64token (letters, digits and - . _ ~ + /), so
// base64url tokens, JWTs and Google OAuth access tokens are matched whole
// wherever their underscores fall.
var bearerToken = regexp.MustCompile(`(?i)` + tokenStart + `(bearer\s+)[A-Za-z0-9._~+/\-]{16,}=*`)

// namedSecret matches a registered value byte for byte, either as supplied or
// as encoding/json writes it inside a string. Add another spelling only when
// an upstream error demonstrates it; preserve the diagnostic outside matches.
//
// The card and its comments cite no provider error showing plus-for-space
// without percent escapes, base64, HTML entities, %uXXXX escapes, case folding,
// mixed JSON- and percent-escaped slashes, or JSON Unicode escapes for plus,
// equals, or apostrophe. None of these forms warrants an additional spelling.
type namedSecret struct {
	raw     string
	escaped string // "" when the JSON-escaped form is the value itself
}

// newNamedSecret prepares an already trimmed secret for removeNamed.
func newNamedSecret(secret string) namedSecret {
	named := namedSecret{raw: secret}
	if escaped, err := json.Marshal(secret); err == nil {
		if e := string(escaped[1 : len(escaped)-1]); e != secret {
			named.escaped = e
		}
	}
	return named
}

// configSecrets are the credentials in the gateway's own provider config, kept
// trimmed, deduplicated and longest first, each with its JSON-escaped form
// worked out once at registration. RedactSecrets removes them from every
// message, whichever request, job or background task produced it.
var (
	configSecretsMu sync.Mutex
	configSecrets   atomic.Pointer[[]namedSecret]
)

// AddConfigSecrets registers credentials from the gateway's own config, such
// as a configured provider's API key, so that RedactSecrets removes them from
// everything it redacts. Values too short to match safely, and repeats, are
// skipped. Registration is process-wide and permanent; the gateway calls it
// at startup with every configured provider's credentials.
func AddConfigSecrets(secrets ...string) {
	configSecretsMu.Lock()
	defer configSecretsMu.Unlock()
	var list []namedSecret
	if current := configSecrets.Load(); current != nil {
		list = append(list, *current...)
	}
	for _, secret := range secrets {
		secret = strings.TrimSpace(secret)
		if len(secret) < minSecretLen || slices.ContainsFunc(list, func(s namedSecret) bool { return s.raw == secret }) {
			continue
		}
		list = append(list, newNamedSecret(secret))
	}
	sortLongestFirst(list)
	configSecrets.Store(&list)
}

// registeredSecrets is the registered config secrets, longest first. The
// slice is shared and must not be modified.
func registeredSecrets() []namedSecret {
	if current := configSecrets.Load(); current != nil {
		return *current
	}
	return nil
}

// namedSecrets is secrets plus the registered config secrets, each trimmed and
// long enough to match safely, longest first.
func namedSecrets(secrets []string) []namedSecret {
	configured := registeredSecrets()
	if len(secrets) == 0 {
		return configured
	}
	out := make([]namedSecret, 0, len(secrets)+len(configured))
	for _, secret := range secrets {
		if secret = strings.TrimSpace(secret); len(secret) >= minSecretLen {
			out = append(out, newNamedSecret(secret))
		}
	}
	out = append(out, configured...)
	sortLongestFirst(out)
	return out
}

// sortLongestFirst orders secrets so that of two where one contains the
// other, the longer is replaced first. The other way round, replacing the
// shorter would leave the rest of the longer one in the message.
func sortLongestFirst(secrets []namedSecret) {
	sort.SliceStable(secrets, func(i, j int) bool { return len(secrets[i].raw) > len(secrets[j].raw) })
}

// RedactSecrets is RedactCredentials for text the gateway records about a
// request: operator logs, spans, audit events and the request log. Some
// providers quote the caller's key in their error text outside any URL, so on
// top of RedactCredentials it removes each of secrets, and each credential
// registered with AddConfigSecrets, wherever it appears, verbatim or
// JSON-escaped, and any token shaped like a common provider key or a bearer
// token.
//
// The caller's response goes through RedactForCaller instead: the upstream's
// text is what that message is for.
func RedactSecrets(message string, secrets ...string) string {
	message = removeNamed(RedactCredentials(message), namedSecrets(secrets))
	message = bearerToken.ReplaceAllString(message, "${1}${2}"+redacted)
	return keyShapes.ReplaceAllString(message, "${1}"+redacted)
}

// RedactForCaller is RedactCredentials for text a response sends to the
// caller: an error body or a stream's error event. On top of the URL
// credentials it removes each credential registered with AddConfigSecrets,
// verbatim or JSON-escaped. Those belong to the gateway's operator, not to the
// caller, yet an upstream the gateway called with one can quote it back.
// Nothing else in the upstream's text is rewritten, key-shaped tokens included.
func RedactForCaller(message string) string {
	return removeNamed(RedactCredentials(message), registeredSecrets())
}

// textSpan is a half-open byte range [start, end) in a message.
type textSpan struct {
	start int
	end   int
}

// removeNamed replaces each of secrets in message, verbatim and as JSON
// escapes it. Matched spans are collected against the original message and
// merged before replacement so credentials that overlap at their edges are
// removed whole.
func removeNamed(message string, secrets []namedSecret) string {
	if message == "" || len(secrets) == 0 {
		return message
	}
	var spans []textSpan
	for _, secret := range secrets {
		spans = appendSecretSpans(spans, message, secret.raw)
		if secret.escaped != "" {
			spans = appendSecretSpans(spans, message, secret.escaped)
		}
	}
	if len(spans) == 0 {
		return message
	}
	return replaceMergedSpans(message, spans)
}

// appendSecretSpans appends every span of needle in message, including
// self-overlapping occurrences. Overlapping or adjacent spans for needle are
// merged as they are found.
func appendSecretSpans(spans []textSpan, message, needle string) []textSpan {
	if needle == "" || len(needle) > len(message) {
		return spans
	}
	first := strings.Index(message, needle)
	if first < 0 {
		return spans
	}
	if first+len(needle) >= len(message) {
		return append(spans, textSpan{start: first, end: first + len(needle)})
	}
	secondOff := strings.Index(message[first+1:], needle)
	if secondOff < 0 {
		return append(spans, textSpan{start: first, end: first + len(needle)})
	}
	return appendRemainingSecretSpans(spans, message, needle, first, first+1+secondOff)
}

// appendRemainingSecretSpans appends the match of needle at first and every
// subsequent match from next onward in linear time using KMP so repeated
// characters in message and needle cannot degrade quadratically.
func appendRemainingSecretSpans(spans []textSpan, message, needle string, first, next int) []textSpan {
	spans = append(spans, textSpan{start: first, end: first + len(needle)})

	lps := make([]int, len(needle))
	for i, k := 1, 0; i < len(needle); i++ {
		for k > 0 && needle[i] != needle[k] {
			k = lps[k-1]
		}
		if needle[i] == needle[k] {
			k++
			lps[i] = k
		}
	}

	for i, k := next, 0; i < len(message); i++ {
		for k > 0 && message[i] != needle[k] {
			k = lps[k-1]
		}
		if message[i] == needle[k] {
			k++
			if k == len(needle) {
				start := i - len(needle) + 1
				end := i + 1
				if start <= spans[len(spans)-1].end {
					spans[len(spans)-1].end = end
				} else {
					spans = append(spans, textSpan{start: start, end: end})
				}
				k = lps[k-1]
			}
		}
	}
	return spans
}

// replaceMergedSpans sorts and merges overlapping or adjacent spans and
// replaces each merged span in message with redacted.
func replaceMergedSpans(message string, spans []textSpan) string {
	if len(spans) == 0 {
		return message
	}
	sort.Slice(spans, func(i, j int) bool {
		if spans[i].start != spans[j].start {
			return spans[i].start < spans[j].start
		}
		return spans[i].end < spans[j].end
	})

	var out strings.Builder
	out.Grow(len(message))
	cur := spans[0]
	pos := 0
	for _, s := range spans[1:] {
		if s.start <= cur.end {
			if s.end > cur.end {
				cur.end = s.end
			}
			continue
		}
		out.WriteString(message[pos:cur.start])
		out.WriteString(redacted)
		pos = cur.end
		cur = s
	}
	out.WriteString(message[pos:cur.start])
	out.WriteString(redacted)
	out.WriteString(message[cur.end:])
	return out.String()
}

// trailingPunctuation ends a sentence rather than a URL.
const trailingPunctuation = `.,;:)]}>"'`

// RedactCredentials removes credentials from any URL in a message.
//
// An error from an HTTP call is a *url.Error carrying the whole URL it tried,
// and that text reaches three places a credential must never reach: the error
// body the caller reads, the request log the dashboard shows, and the
// operator's own logs. A provider that puts its key in the query string, or a
// base_url written with a password in it, therefore publishes it on the first
// network failure.
//
// Only URLs are touched. Redacting anything that merely looks like a secret
// would hide the upstream's own error text, which is what the message is for.
// What the gateway records for itself goes through RedactSecrets instead.
func RedactCredentials(message string) string {
	if strings.Contains(message, "invalid ") {
		message = parseErrorValue.ReplaceAllString(message, "${1}${3}(value not shown)${2}")
	}
	if !strings.Contains(message, "://") {
		return message
	}

	var out strings.Builder
	var misread map[string]bool
	rest := message
	for {
		i := strings.Index(rest, "://")
		if i < 0 {
			out.WriteString(rest)
			return removeMisreadUserinfo(out.String(), misread)
		}
		// Walk back to the start of the scheme, and forward to the end of the URL.
		start := i
		for start > 0 && isSchemeByte(rest[start-1]) {
			start--
		}
		end := urlEnd(rest, start, i+len("://"))
		out.WriteString(rest[:start])
		text, pieces := redactURL(rest[start:end])
		out.WriteString(text)
		for _, piece := range pieces {
			if misread == nil {
				misread = make(map[string]bool)
			}
			misread[piece] = true
		}
		rest = rest[end:]
	}
}

// misreadUserinfo is what url.Parse took for the host and the port of a URL
// whose userinfo may run on past where it ended it. Both can be pieces of
// that userinfo, and a failed request names them outside the URL: a lookup
// names the host, a refused connection the port, and a port out of range is
// quoted as it was written. An IPv6 literal cannot come from a userinfo and
// is left alone.
func misreadUserinfo(u *url.URL) []string {
	var pieces []string
	if host := u.Hostname(); host != "" && !strings.Contains(host, ":") {
		pieces = append(pieces, host)
	}
	if port := u.Port(); port != "" {
		pieces = append(pieces, port)
		// A refused connection names the port as a number.
		if trimmed := strings.TrimLeft(port, "0"); trimmed != port {
			if trimmed == "" {
				trimmed = "0"
			}
			pieces = append(pieces, trimmed)
		}
	}
	return pieces
}

// misreadWrapping is what may stand around a host or a port in a message
// without being part of it, such as quotes or a sentence's full stop.
const misreadWrapping = `"'.,;()[]{}<>`

// misreadBoundary returns the length of the boundary that starts at
// message[i], or 0 when none does. A boundary ends a host or a port in a
// message: one of the bytes no host url.Parse accepts, or a port, can hold;
// the "->" between "proxy:port" and "host:port" in a SOCKS dial error; or a
// JSON \uXXXX escape, the form a JSON body gives such a byte.
func misreadBoundary(message string, i int) int {
	switch message[i] {
	case ' ', '\t', '\n', '\r', ':', '/', '@', '?', '#':
		return 1
	case '-':
		if i+1 < len(message) && message[i+1] == '>' {
			return 2
		}
	case '\\':
		if i+5 < len(message) && message[i+1] == 'u' && isHex4(message[i+2:i+6]) {
			return 6
		}
		return 1
	}
	return 0
}

// isHex4 reports whether s is four hexadecimal digits.
func isHex4(s string) bool {
	for i := 0; i < len(s); i++ {
		c := s[i]
		if !(c >= '0' && c <= '9' || c >= 'a' && c <= 'f' || c >= 'A' && c <= 'F') {
			return false
		}
	}
	return len(s) == 4
}

// removeMisreadUserinfo replaces each word of message that is one of pieces,
// on its own or inside misreadWrapping. It reads message once, so its cost
// stays linear however many pieces there are.
func removeMisreadUserinfo(message string, pieces map[string]bool) string {
	if len(pieces) == 0 {
		return message
	}
	var out strings.Builder
	out.Grow(len(message))
	for i := 0; i < len(message); {
		if n := misreadBoundary(message, i); n > 0 {
			out.WriteString(message[i : i+n])
			i += n
			continue
		}
		j := i
		for j < len(message) && misreadBoundary(message, j) == 0 {
			j++
		}
		word := message[i:j]
		switch {
		case pieces[word]:
			out.WriteString(redacted)
		default:
			lead := len(word) - len(strings.TrimLeft(word, misreadWrapping))
			core := strings.TrimRight(word[lead:], misreadWrapping)
			if core != "" && pieces[core] {
				out.WriteString(word[:lead])
				out.WriteString(redacted)
				out.WriteString(word[lead+len(core):])
			} else if strings.ContainsAny(word, "<>") {
				out.WriteString(removeMisreadAngleParts(word, pieces))
			} else {
				out.WriteString(word)
			}
		}
		i = j
	}
	return out.String()
}

// removeMisreadAngleParts replaces each part of word between '<' and '>' that
// is one of pieces. A host can hold '<' or '>', so a whole word is tried first;
// this covers a misread host that touches markup, as in "<b>host</b>".
func removeMisreadAngleParts(word string, pieces map[string]bool) string {
	var out strings.Builder
	start := 0
	for i := 0; i <= len(word); i++ {
		if i < len(word) && word[i] != '<' && word[i] != '>' {
			continue
		}
		if part := word[start:i]; pieces[part] {
			out.WriteString(redacted)
		} else {
			out.WriteString(part)
		}
		if i < len(word) {
			out.WriteByte(word[i])
		}
		start = i + 1
	}
	return out.String()
}

// parseErrorValue is what a URL parse error quotes apart from the URL: the
// text after a ':' taken for a port, or an invalid escape. Either can be a
// piece of a password, so neither is shown.
var parseErrorValue = regexp.MustCompile(`(invalid port )\\?".*?\\?"( after host)|(invalid URL escape )\\?"(?:\\.|[^"\\]){0,8}?\\?"`)

// urlEnd is where the URL that starts at start in s, with its authority from
// from, ends. A URL ends at the first terminator, unless an '@' follows before
// its boundary: a password written without percent-encoding can hold a space
// or a terminator, and then the userinfo runs on to an '@' further along. The
// URL then runs to the last such '@' and on to the terminator after it. Taking
// too much hides more of the message; taking too little prints a password.
func urlEnd(s string, start, from int) int {
	end := from
	for end < len(s) && !isURLTerminator(s[end]) {
		end++
	}
	if end == len(s) {
		return end
	}
	if at := strings.LastIndexByte(s[end:urlBoundary(s, start, end)], '@'); at >= 0 {
		end += at
		for end < len(s) && !isURLTerminator(s[end]) {
			end++
		}
	}
	return end
}

// urlBoundary is as far as the userinfo of the URL that starts at start in s,
// cut at end, may run: the closing quote of a URL in double quotes, and
// otherwise the end of the line or the start of the next URL.
func urlBoundary(s string, start, end int) int {
	if escapes := openingQuoteEscapes(s, start); escapes >= 0 {
		if closing := closingQuote(s, end, escapes); closing >= 0 {
			return closing
		}
	}
	for i := end; i < len(s); i++ {
		if s[i] == '\n' || s[i] == '\r' {
			return i
		}
		if strings.HasPrefix(s[i:], "://") {
			for i > end && isSchemeByte(s[i-1]) {
				i--
			}
			return i
		}
	}
	return len(s)
}

// openingQuoteEscapes is how many backslashes escape the double quote right
// before start: 0 for a plain quote, 1 for a quote inside a JSON string. It is
// -1 when no double quote opens the URL, or one escaped any other way does.
func openingQuoteEscapes(s string, start int) int {
	if start == 0 || s[start-1] != '"' {
		return -1
	}
	if n := backslashesBefore(s, start-1); n <= 1 {
		return n
	}
	return -1
}

// closingQuote is where the first double quote from i on that closes a quote
// opened with escapes backslashes begins, its backslashes included, or -1 when
// the line ends first.
func closingQuote(s string, i, escapes int) int {
	for ; i < len(s); i++ {
		switch s[i] {
		case '\n', '\r':
			return -1
		case '"':
			n := backslashesBefore(s, i)
			if (escapes == 0 && n%2 == 0) || (escapes == 1 && n%4 == 1) {
				return i - n
			}
		}
	}
	return -1
}

// backslashesBefore is the number of backslashes right before s[i].
func backslashesBefore(s string, i int) int {
	n := 0
	for i-n > 0 && s[i-n-1] == '\\' {
		n++
	}
	return n
}

func isSchemeByte(b byte) bool {
	return b >= 'a' && b <= 'z' || b >= 'A' && b <= 'Z' || b >= '0' && b <= '9' || b == '+' || b == '-' || b == '.'
}

func isURLTerminator(b byte) bool {
	// Commas and apostrophes can occur inside URL components. Leave surrounding
	// punctuation to redactURL, which separates it only at the end of the token.
	return b == ' ' || b == '\t' || b == '\n' || b == '\r' || b == '"' || b == '<' || b == '>' || b == '\\'
}

// redactURL rewrites one URL with its credentials removed. When url.Parse took
// a piece of the userinfo for the host or the port, it also returns those
// pieces, for RedactCredentials to remove from the rest of the message.
func redactURL(raw string) (string, []string) {
	// Find the boundary first, then slice once. Growing a string a byte at a
	// time is quadratic, and the input is a caller's: a model name of
	// "https://host/" followed by a hundred thousand brackets reaches here
	// through an unknown-model error.
	end := len(raw)
	for end > 0 && strings.IndexByte(trailingPunctuation, raw[end-1]) >= 0 {
		end--
	}
	raw, trailing := raw[:end], raw[end:]

	// A URL that does not parse goes to redactUnparseable whole: there a '#'
	// can sit inside a password, with the rest of the userinfo after it. So
	// does one with an '@' after where url.Parse ends the userinfo.
	withFragment := raw
	raw, fragment, _ := strings.Cut(raw, "#")
	u, err := url.Parse(raw)
	if err != nil {
		return redactUnparseable(withFragment) + trailing, nil
	}
	if userinfoMayRunOn(raw, fragment) {
		return redactUnparseable(withFragment) + trailing, misreadUserinfo(u)
	}

	if u.User != nil {
		u.User = url.User(redacted)
	}

	if u.RawQuery != "" {
		q := u.Query()
		for _, values := range q {
			for i := range values {
				values[i] = redacted
			}
		}
		u.RawQuery = q.Encode()
	}

	return u.String() + trailing, nil
}

// userinfoMayRunOn reports whether an '@' comes after the first '/', '?' or
// '#' past the scheme of raw, its fragment being fragment. url.Parse ends the
// userinfo at the first of those, but a password written without
// percent-encoding can hold any of them, so the userinfo may run on to that
// '@'.
func userinfoMayRunOn(raw, fragment string) bool {
	if strings.Contains(fragment, "@") {
		return true
	}
	i := strings.Index(raw, "://")
	if i < 0 {
		return false
	}
	rest := raw[i+len("://"):]
	if j := strings.IndexAny(rest, "/?"); j >= 0 {
		return strings.Contains(rest[j:], "@")
	}
	return false
}

// redactUnparseable removes what a URL that does not parse may hold. There is
// no telling which part of the userinfo or the query is the credential, so
// both go whole. A password written without percent-encoding can hold '/',
// '?' or '#', so the userinfo runs to the last '@' in the URL, not to the
// first of those. With no '@', what did not parse as a host can be the start
// of a userinfo cut short, so the whole authority goes. The fragment goes too.
func redactUnparseable(raw string) string {
	if i := strings.Index(raw, "://"); i >= 0 {
		authority := raw[i+len("://"):]
		if at := strings.LastIndexByte(authority, '@'); at >= 0 {
			// A '?' or '#' before that '@' may start a query or fragment with
			// the '@' inside one of its values; what follows the '@' can then
			// be more of it, credentials included, so nothing after the scheme
			// is kept.
			if q := strings.IndexAny(authority, "?#"); q >= 0 && q < at {
				return raw[:i+len("://")] + redacted
			}
			raw = raw[:i+len("://")] + redacted + authority[at:]
		} else if end := strings.IndexAny(authority, "/?#"); end != 0 && authority != "" {
			if end < 0 {
				end = len(authority)
			}
			raw = raw[:i+len("://")] + redacted + authority[end:]
		}
	}
	raw, _, _ = strings.Cut(raw, "#")
	if i := strings.IndexByte(raw, '?'); i >= 0 {
		return raw[:i+1] + redacted
	}
	return raw
}
