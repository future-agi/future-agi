package models

import (
	"encoding/json"
	"fmt"
	"math/bits"
	"net/url"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"unicode/utf16"
	"unicode/utf8"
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

// namedSecret matches a registered value byte for byte, as supplied, as
// encoding/json writes it inside a string, or in the other JSON escape forms
// a serializer may use: an escaped slash, and a \uXXXX escape for each
// character that is not a letter or a digit, in lower or upper case hex. A
// serializer may also spell each character its own way, so a mix of those
// spellings is matched too. Other encodings are not matched, so the diagnostic
// outside matches is kept.
type namedSecret struct {
	raw     string
	escaped string   // "" when the JSON-escaped form is the value itself
	others  []string // further JSON escape spellings, distinct from the above
	mixed   *mixedSpellings
}

// mixedSpellings matches a secret whatever mix of spellings each of its
// characters uses. The pattern is compiled lazily and cached by secret value so
// both configured and per-request secrets reuse it.
type mixedSpellings struct {
	secret    string
	prefilter string // longest ASCII alphanumeric run in secret, if any
	once      sync.Once
	re        *regexp.Regexp
}

const maxCachedSpellingPatterns = 512

var (
	spellingCacheMu sync.RWMutex
	spellingCache   = make(map[string]*regexp.Regexp)
)

// cachedSpellingPattern returns the compiled spellingPattern for secret,
// caching results up to maxCachedSpellingPatterns distinct secrets.
func cachedSpellingPattern(secret string) *regexp.Regexp {
	spellingCacheMu.RLock()
	re, ok := spellingCache[secret]
	spellingCacheMu.RUnlock()
	if ok {
		return re
	}
	re = spellingPattern(secret)
	spellingCacheMu.Lock()
	if existing, found := spellingCache[secret]; found {
		spellingCacheMu.Unlock()
		return existing
	}
	if len(spellingCache) >= maxCachedSpellingPatterns {
		clear(spellingCache)
	}
	spellingCache[secret] = re
	spellingCacheMu.Unlock()
	return re
}

// longestASCIIAlnumRun returns the longest contiguous run of ASCII letters and
// digits in s. Every byte in that run is never escaped by runePattern, so any
// match of spellingPattern(s) must contain it literally.
func longestASCIIAlnumRun(s string) string {
	bestStart, bestEnd := 0, 0
	for i := 0; i < len(s); {
		if !isASCIIAlnum(rune(s[i])) {
			i++
			continue
		}
		j := i + 1
		for j < len(s) && isASCIIAlnum(rune(s[j])) {
			j++
		}
		if j-i > bestEnd-bestStart {
			bestStart, bestEnd = i, j
		}
		i = j
	}
	return s[bestStart:bestEnd]
}

// pattern is the compiled pattern, or nil when none could be built.
func (m *mixedSpellings) pattern() *regexp.Regexp {
	m.once.Do(func() { m.re = cachedSpellingPattern(m.secret) })
	return m.re
}

func isASCIIAlnum(r rune) bool {
	return r >= '0' && r <= '9' || r >= 'a' && r <= 'z' || r >= 'A' && r <= 'Z'
}

// spellingPattern is an RE2 pattern that matches secret with each character in
// any of its spellings, or nil when the secret is not valid UTF-8. RE2 runs in
// time linear in the message, so mixing spellings adds no backtracking.
func spellingPattern(secret string) *regexp.Regexp {
	if !utf8.ValidString(secret) {
		return nil
	}
	var b strings.Builder
	for _, r := range secret {
		b.WriteString(runePattern(r))
	}
	re, err := regexp.Compile(b.String())
	if err != nil {
		return nil
	}
	return re
}

// runePattern matches r as encoding/json writes it, as an escaped slash, as a
// \uXXXX escape (a surrogate pair beyond the basic plane) whose hex digits are
// in either case, or as itself. The plain form is placed last so RE2
// leftmost-first alternation matches escaped sequences (such as `\\`) whole
// rather than leaving a trailing backslash behind.
func runePattern(r rune) string {
	plain := regexp.QuoteMeta(string(r))
	if isASCIIAlnum(r) {
		return plain
	}
	var alts []string
	if enc, err := json.Marshal(string(r)); err == nil {
		if e := string(enc[1 : len(enc)-1]); e != string(r) && !strings.HasPrefix(e, `\u`) {
			alts = append(alts, regexp.QuoteMeta(e))
		}
	}
	if r == '/' {
		alts = append(alts, regexp.QuoteMeta(`\/`))
	}
	var escape strings.Builder
	for _, unit := range utf16.Encode([]rune{r}) {
		escape.WriteString(regexp.QuoteMeta(`\u`))
		for _, c := range fmt.Sprintf("%04x", unit) {
			if c >= 'a' && c <= 'f' {
				escape.WriteString("[" + string(c) + strings.ToUpper(string(c)) + "]")
			} else {
				escape.WriteRune(c)
			}
		}
	}
	alts = append(alts, escape.String(), plain)
	return "(?:" + strings.Join(alts, "|") + ")"
}

// newNamedSecret prepares an already trimmed secret for removeNamed.
func newNamedSecret(secret string) namedSecret {
	named := namedSecret{raw: secret}
	if escaped, err := json.Marshal(secret); err == nil {
		if e := string(escaped[1 : len(escaped)-1]); e != secret {
			named.escaped = e
		}
	}
	seen := map[string]bool{named.raw: true, named.escaped: true}
	add := func(form string) {
		if !seen[form] {
			seen[form] = true
			named.others = append(named.others, form)
		}
	}
	if strings.Contains(secret, "/") {
		add(strings.ReplaceAll(secret, "/", `\/`))
		if named.escaped != "" {
			add(strings.ReplaceAll(named.escaped, "/", `\/`))
		}
	}
	add(unicodeEscaped(secret, "%04x"))
	add(unicodeEscaped(secret, "%04X"))
	for _, r := range secret {
		if !isASCIIAlnum(r) {
			named.mixed = &mixedSpellings{
				secret:    secret,
				prefilter: longestASCIIAlnumRun(secret),
			}
			break
		}
	}
	return named
}

// unicodeEscaped writes s with every character other than an ASCII letter or
// digit as a JSON \uXXXX escape, hex digits formatted with verb. Characters
// beyond the basic plane become a surrogate pair, as JSON writes them.
func unicodeEscaped(s, verb string) string {
	var b strings.Builder
	for _, r := range s {
		if r >= '0' && r <= '9' || r >= 'a' && r <= 'z' || r >= 'A' && r <= 'Z' {
			b.WriteRune(r)
			continue
		}
		for _, u := range utf16.Encode([]rune{r}) {
			b.WriteString(`\u`)
			b.WriteString(fmt.Sprintf(verb, u))
		}
	}
	return b.String()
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
// other, the longer is replaced first.
func sortLongestFirst(secrets []namedSecret) {
	sort.SliceStable(secrets, func(i, j int) bool { return len(secrets[i].raw) > len(secrets[j].raw) })
}

// RedactSecrets is RedactCredentials for text the gateway records about a
// request: operator logs, spans, audit events and the request log.
func RedactSecrets(message string, secrets ...string) string {
	message = removeNamed(RedactCredentials(message), namedSecrets(secrets))
	message = bearerToken.ReplaceAllString(message, "${1}${2}"+redacted)
	return keyShapes.ReplaceAllString(message, "${1}"+redacted)
}

// RedactForCaller is RedactCredentials for text a response sends to the
// caller: an error body or a stream's error event. Registered credentials
// and recognized key-shaped values in URL paths or free text are removed.
func RedactForCaller(message string) string {
	message = removeNamed(RedactCredentials(message), registeredSecrets())
	return keyShapes.ReplaceAllString(message, "${1}"+redacted)
}

// textSpan is a half-open byte range [start, end) in a message.
type textSpan struct {
	start int
	end   int
}

// RemoveNamedSecrets replaces each of secrets in message, in every spelling
// removeNamed reads, and nothing else: no registered config secret and no
// credential pattern. A provider adapter removes its own key this way, before
// the shared patterns can rewrite part of it and leave the rest, and leaves
// registered values for the server, which answers an upstream error that
// quotes one with its own fixed message.
func RemoveNamedSecrets(message string, secrets ...string) string {
	list := make([]namedSecret, 0, len(secrets))
	for _, secret := range secrets {
		if secret = strings.TrimSpace(secret); len(secret) >= minSecretLen {
			list = append(list, newNamedSecret(secret))
		}
	}
	if len(list) == 0 {
		return message
	}
	sortLongestFirst(list)
	return removeNamed(message, list)
}

// removeNamed replaces each of secrets in message, verbatim and as JSON
// escapes it. Matched spans are collected against the original message and
// merged before replacement so credentials that overlap at their edges are
// removed whole.
func removeNamed(message string, secrets []namedSecret) string {
	if message == "" || len(secrets) == 0 {
		return message
	}
	spans := collectSecretSpans(nil, message, secrets)
	if strings.Contains(message, "%") {
		spans = appendPercentEncodedSecretSpans(spans, message, secrets)
	}
	if len(spans) == 0 {
		return message
	}
	return replaceMergedSpans(message, spans)
}

// collectSecretSpans appends spans of every secret in text across its raw,
// JSON-escaped, alternate JSON, and mixed-spelling forms.
func collectSecretSpans(spans []textSpan, text string, secrets []namedSecret) []textSpan {
	for _, secret := range secrets {
		spans = appendSecretSpans(spans, text, secret.raw)
		if secret.escaped != "" {
			spans = appendSecretSpans(spans, text, secret.escaped)
		}
		for _, form := range secret.others {
			spans = appendSecretSpans(spans, text, form)
		}
		// Any spelling but the plain one starts with a backslash. Prefilter on
		// the longest literal ASCII alphanumeric run so secrets with no literal
		// prefix (such as PEM headers) skip RE2 when the run is absent.
		if secret.mixed != nil && strings.Contains(text, `\`) &&
			(secret.mixed.prefilter == "" || strings.Contains(text, secret.mixed.prefilter)) {
			if re := secret.mixed.pattern(); re != nil {
				for _, loc := range re.FindAllStringIndex(text, -1) {
					spans = append(spans, textSpan{start: loc[0], end: loc[1]})
				}
			}
		}
	}
	return spans
}

func isASCIIWhitespace(b byte) bool {
	return b == ' ' || b == '\t' || b == '\n' || b == '\r' || b == '\v' || b == '\f'
}

// appendPercentEncodedSecretSpans scans message in coarse ASCII whitespace-delimited
// runs so a partly percent-encoded registered value containing quotes, backticks,
// angle brackets, or backslashes is never split across span boundaries.
func appendPercentEncodedSecretSpans(spans []textSpan, message string, secrets []namedSecret) []textSpan {
	n := len(message)
	for i := 0; i < n; {
		for i < n && isASCIIWhitespace(message[i]) {
			i++
		}
		start := i
		hasPercent := false
		for i < n && !isASCIIWhitespace(message[i]) {
			if message[i] == '%' {
				hasPercent = true
			}
			i++
		}
		if !hasPercent {
			continue
		}
		decoded, origStarts, origEnds, changed := decodePercentSpan(message, start, i)
		if !changed {
			continue
		}
		for _, s := range collectSecretSpans(nil, decoded, secrets) {
			if s.start < s.end {
				spans = append(spans, textSpan{
					start: origStarts[s.start],
					end:   origEnds[s.end-1],
				})
			}
		}
	}
	return spans
}

// decodePercentSpan decodes valid %XX sequences in message[start:end] while
// leaving malformed percent sequences literal, returning the decoded text and
// per-byte source offsets in message.
func decodePercentSpan(message string, start, end int) (string, []int, []int, bool) {
	length := end - start
	out := make([]byte, 0, length)
	origStarts := make([]int, 0, length)
	origEnds := make([]int, 0, length)
	changed := false
	for i := start; i < end; {
		if message[i] == '%' && i+2 < end {
			hi := hexValue(message[i+1])
			lo := hexValue(message[i+2])
			if hi >= 0 && lo >= 0 {
				out = append(out, byte(hi<<4|lo))
				origStarts = append(origStarts, i)
				origEnds = append(origEnds, i+3)
				changed = true
				i += 3
				continue
			}
		}
		out = append(out, message[i])
		origStarts = append(origStarts, i)
		origEnds = append(origEnds, i+1)
		i++
	}
	return string(out), origStarts, origEnds, changed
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

// sensitiveQueryParams are query (and fragment) parameter names whose value
// is a credential.
var sensitiveQueryParams = map[string]bool{
	"key":                  true,
	"api_key":              true,
	"apikey":               true,
	"api-key":              true,
	"x-api-key":            true,
	"auth":                 true,
	"access_token":         true,
	"token":                true,
	"tok":                  true,
	"password":             true,
	"secret":               true,
	"sig":                  true,
	"signature":            true,
	"x-goog-api-key":       true,
	"subscription-key":     true,
	"client_secret":        true,
	"refresh_token":        true,
	"id_token":             true,
	"private_token":        true,
	"jwt":                  true,
	"x-amz-signature":      true,
	"x-amz-security-token": true,
	"x-goog-signature":     true,
}

// IsSensitiveQueryParam reports whether a URL query parameter with this
// (already unescaped) name carries a credential, by the same list
// RedactCredentials uses. The match is case-insensitive and on the whole name,
// so a short name such as "sig" does not also catch "design".
func IsSensitiveQueryParam(name string) bool {
	return sensitiveQueryParams[strings.ToLower(name)]
}

// trailingPunctuation ends a sentence rather than a URL.
const trailingPunctuation = `.,;:)]}>"'`

// maxLookahead bounds how far past a byte that may end a URL the walk looks
// for the URL going on, so redacting a caller's text stays linear.
const maxLookahead = 1024

// maxNestedURLDepth bounds how many URLs nested in query values are read, so
// a caller's text of URLs inside URLs stays linear to redact.
const maxNestedURLDepth = 3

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
//
// A URL may also be written JSON-escaped, as it is inside an upstream error
// body used as the message: "/" as \/ or \u002f and "&" as \u0026, or escaped
// twice (\\/, \\u0026) when that body was itself a JSON string. Such a URL is
// read through its escapes, redacted, and written back in the same escaped
// form, so every byte but the credential stays as it was.
func RedactCredentials(message string) string {
	if !strings.Contains(message, ":/") && !strings.Contains(message, `:\`) && !strings.Contains(message, "//") {
		return message
	}

	var out strings.Builder
	var secrets []string
	rest := message
	inOuterQuery := false
	for {
		i, sepLen := schemeSeparator(rest)
		if i < 0 {
			break
		}
		// Walk back to the start of the scheme, and forward to the end of the URL.
		start := i
		for start > 0 && isSchemeByte(rest[start-1]) {
			start--
		}
		if inOuterQuery && strings.ContainsAny(rest[:start], " \n\r") {
			inOuterQuery = false
		}
		end, escaped, inQuery := urlEnd(rest, i+sepLen)
		escaped = escaped || sepLen != len("://")
		if start > 0 && rest[start-1] == '"' {
			if e := quotedUserinfoEnd(rest, i+sepLen, end); e > end {
				end = e
				escaped = escaped || strings.Contains(rest[start:end], `\`)
				inQuery = false
			}
		}
		// A byte that ends a URL (< > " \) inside a query may come before
		// a sensitive pair the walk never reached: that pair's value and
		// the rest of the word go (fail closed).
		tailEnd, valueAt := -1, -1
		atQueryBoundary := (inQuery || inOuterQuery) && end < len(rest) && strings.IndexByte(`<>"\,'`+"\t", rest[end]) >= 0
		if atQueryBoundary {
			tailEnd, valueAt = sensitiveTail(rest, end)
		}
		// The text between URLs may hold a scheme-relative one: //user:pw@host.
		out.WriteString(redactSchemeRelative(rest[:start], 0, &secrets))
		if escaped {
			out.WriteString(redactEscapedURL(rest[start:end], inOuterQuery, &secrets))
		} else {
			out.WriteString(redactURLInner(rest[start:end], 0, inOuterQuery, &secrets))
		}
		if valueAt >= 0 {
			// A "//" before the sensitive name may start a scheme-relative
			// URL whose userinfo holds it (//svc:pre!password=post@host):
			// the name's value is then only part of the password. The
			// placeholder starts right after that "//", and the userinfo the
			// scheme-relative reader finds in the whole word is recorded,
			// so neither part of the password goes out (fail closed).
			cut := valueAt
			if d, n := lastSchemeRelativeStart(rest[end:valueAt]); d >= 0 {
				redactSchemeRelative(rest[end+d:tailEnd], 0, &secrets)
				cut = end + d + n
			}
			out.WriteString(redactSchemeRelative(rest[end:cut], 0, &secrets))
			out.WriteString(redacted)
			if cut < valueAt {
				secrets = append(secrets, rest[cut:tailEnd])
			}
			secrets = append(secrets, rest[valueAt:tailEnd])
			end = tailEnd
		}
		// When a URL ended inside a query at a non-whitespace terminator and
		// sensitiveTail stopped at a nested URL's "://", carry query context
		// across to that nested URL so outer "&key=..." pairs appended to its
		// authority or path are still redacted.
		inOuterQuery = atQueryBoundary
		rest = rest[end:]
	}
	out.WriteString(redactSchemeRelative(rest, 0, &secrets))
	if len(secrets) == 0 {
		return out.String()
	}
	return redactSecretEchoes(redactPortEcho(out.String(), secrets), secrets)
}

// urlEnd walks a URL from just after its "://" and returns where it ends, and
// whether it was read through a JSON escape.
//
// A ',', an apostrophe or a tab usually ends a URL, but each is also a byte a
// path, a query value or a userinfo can hold. The URL goes on past one when
// what follows is still the URL: a "?name=" or "#name=" after a path,
// another "&name=" pair after a query or fragment value (past pairs that are
// not "name=": "&flag", "&&", "&x[0]=1", "&x y=1"), or the "@" that ends a
// userinfo. A space ends a query only when no "&name=" follows in the next
// word, and a
// space, quote, backslash or line break ends a "user:password" authority
// only when its "@" does not follow in the same word. Each lookahead either
// fails and ends the URL or jumps past every byte it read, and none reads
// past the next "://", where the next URL's own walk starts, so redacting
// stays linear.
func urlEnd(s string, from int) (int, bool, bool) {
	end, escaped := from, false
	inAuthority, inQuery := true, false
	for end < len(s) {
		b, n := s[end], 1
		if b == '\\' {
			b, n = urlEscape(s[end:])
			if n == 0 {
				// A backslash that is no escape is a byte of a password when
				// the userinfo's "@" follows.
				if inAuthority {
					if next := userinfoContinues(s, from, end, true); next >= 0 {
						end = next
						continue
					}
				}
				break
			}
			escaped = true
		} else if isURLTerminator(b) {
			soft := isSoftTerminator(b)
			next := -1
			switch {
			case inAuthority:
				next = userinfoContinues(s, from, end, !soft)
			case inQuery:
				if soft || b == ' ' {
					next = queryContinues(s, end+1)
				}
			case soft:
				next = pathContinues(s, end+1)
			}
			if next < 0 {
				break
			}
			end = next
			continue
		}
		switch b {
		case '/', '@':
			inAuthority = false
		case '?', '#':
			inAuthority, inQuery = false, true
		}
		end += n
	}
	return end, escaped, inQuery
}

// sensitiveTail looks past a byte at s[at] that ended a URL inside its
// query, through the rest of the word (to a space or line break, or the next
// "://"), for a parameter name sensitiveQueryName reports, followed by "=".
// It returns the word's end and the index just after that "=", or -1 and -1.
// The word is read through JSON escapes, so an escaped "&", name byte or "="
// counts as the byte it stands for. The walk reads each byte once and stops
// at the next "://", where the next URL's own walk starts, so redacting stays
// linear.
func sensitiveTail(s string, at int) (int, int) {
	end := len(s)
	for j := at; j < len(s); j++ {
		if b := s[j]; b == ' ' || b == '\n' || b == '\r' || schemeSeparatorAt(s, j) {
			end = j
			break
		}
	}
	plain := make([]byte, 0, end-at)
	rawAt := make([]int, 0, end-at+1) // where each read byte starts in s
	for j := at; j < end; {
		b, n := s[j], 1
		if b == '\\' {
			if e, m := urlEscape(s[j:end]); m > 0 {
				b, n = e, m
			}
		}
		plain = append(plain, b)
		rawAt = append(rawAt, j)
		j += n
	}
	rawAt = append(rawAt, end)
	prevName := false
	for j := 0; j < len(plain); {
		if isQueryNameByte(plain[j]) && !prevName {
			k := j
			for k < len(plain) && isQueryNameByte(plain[k]) {
				k++
			}
			if k < len(plain) && plain[k] == '=' {
				name, err := url.QueryUnescape(string(plain[j:k]))
				if err != nil {
					name = string(plain[j:k])
				}
				if sensitiveQueryName(name) {
					return end, rawAt[k+1]
				}
			}
			j, prevName = k, true
			continue
		}
		prevName = isQueryNameByte(plain[j])
		j++
	}
	return -1, -1
}

// lastSchemeRelativeStart returns where the last "//" in s starts, written
// as is or JSON-escaped (\/\/), and its length, or -1 and 0.
func lastSchemeRelativeStart(s string) (int, int) {
	d, n := strings.LastIndex(s, "//"), 2
	if e := strings.LastIndex(s, `\/\/`); e >= 0 && e+4 > d+n {
		d, n = e, 4
	}
	if d < 0 {
		return -1, 0
	}
	return d, n
}

// isQueryNameByte reports a byte a query parameter name holds.
func isQueryNameByte(b byte) bool {
	return isAlnum(b) || strings.IndexByte("_.~%+-[]", b) >= 0
}

// isSoftTerminator reports a byte that usually ends a URL but can sit inside
// a path, a query value or a userinfo.
func isSoftTerminator(b byte) bool { return b == ',' || b == '\'' || b == '\t' }

// schemeSeparatorAt reports a "://" (its slashes literal or JSON-escaped)
// starting at s[i].
func schemeSeparatorAt(s string, i int) bool {
	if i >= len(s) || s[i] != ':' {
		return false
	}
	n := slashLen(s[i+1:])
	return n > 0 && slashLen(s[i+1+n:]) > 0
}

// lookaheadByte reads the byte at s[j], through a JSON escape. It returns
// the byte, its length, and false where the URL cannot go on: an escape
// that ends a URL, a byte that ends one (other than a soft one), or the next
// URL's "://".
func lookaheadByte(s string, j int) (byte, int, bool) {
	b, n := s[j], 1
	if b == '\\' {
		if b, n = urlEscape(s[j:]); n == 0 {
			return 0, 0, false
		}
	} else if isURLTerminator(b) && !isSoftTerminator(b) || schemeSeparatorAt(s, j) {
		return 0, 0, false
	}
	return b, n, true
}

// queryContinues looks past a byte that may end a query or a fragment for
// a later "&name=" or "#name=" in the same word, and returns the index of
// its "&" or "#" (literal or escaped), or -1 when the query ended there. A
// space on the way is a byte of the query when a "&name=" follows in the
// word after it ("&x y=1&key="); its index is returned, for the walk to look
// past it in turn.
func queryContinues(s string, from int) int {
	j := continuesAt(s, from, "&#")
	if j < 0 && j != -1 {
		// Stopped at a space: the query goes on past it only when a
		// "&name=" follows in the next word.
		space := -j - 2
		if continuesAt(s, space+1, "&#") >= 0 {
			return space
		}
		return -1
	}
	return j
}

// pathContinues looks past a soft terminator in a path for a later "?name="
// or "#name=" in the same word, and returns the index of its "?" or "#"
// (literal or escaped), or -1 when the URL ended at the terminator.
func pathContinues(s string, from int) int {
	if j := continuesAt(s, from, "?#"); j >= 0 {
		return j
	}
	return -1
}

// continuesAt returns the index of the first byte of marks, at or after
// from and in the same word, that a "name=" follows, or -1. When the word
// ends at a space at index i, it returns -i-2 instead.
func continuesAt(s string, from int, marks string) int {
	for j := from; j < len(s); {
		b, n, ok := lookaheadByte(s, j)
		if !ok {
			if s[j] == ' ' {
				return -j - 2
			}
			return -1
		}
		if strings.IndexByte(marks, b) >= 0 && startsQueryName(s[j+n:]) {
			return j
		}
		j += n
	}
	return -1
}

// startsQueryName reports whether s begins with a parameter name and "=".
func startsQueryName(s string) bool {
	for i := 0; i < len(s); i++ {
		b := s[i]
		if b == '=' {
			return i > 0
		}
		if !(b >= 'a' && b <= 'z' || b >= 'A' && b <= 'Z' || b >= '0' && b <= '9' || strings.IndexByte("_.~%+-[]", b) >= 0) {
			return false
		}
	}
	return false
}

// userinfoContinues looks past a byte at s[at] that may end an authority
// (begun at s[from]) for the "@" that ends a userinfo, and returns its
// index, or -1. Past a soft terminator the "@" may follow any bytes of the
// same word. Past a hard one (a space, a quote, a backslash, a line break)
// it is looked for only when the authority so far is "user:password" with a
// password that is not a port number, and no other such byte may come
// first.
func userinfoContinues(s string, from, at int, hard bool) int {
	if hard {
		user, password, ok := strings.Cut(s[from:at], ":")
		if !ok || user == "" || password == "" || isDigits(password) {
			return -1
		}
	}
	for j := at + 1; j < len(s) && j < at+1+maxLookahead; j++ {
		b := s[j]
		if b == '@' {
			return j
		}
		if b == '/' || b == '?' || b == '#' || b == '\\' || schemeSeparatorAt(s, j) ||
			isURLTerminator(b) && (hard || !isSoftTerminator(b)) {
			return -1
		}
	}
	return -1
}

// isDigits reports a non-empty string of ASCII digits.
func isDigits(s string) bool {
	for i := 0; i < len(s); i++ {
		if s[i] < '0' || s[i] > '9' {
			return false
		}
	}
	return s != ""
}

// quotedUserinfoEnd handles a URL opened by a '"' whose userinfo holds a byte
// that ends a URL elsewhere (a space, a quote or a backslash, which Go's %q
// writes as \" and \\): the text of the error Go returns for a base_url whose
// password was not escaped. sep is the index just after "://", end where the
// URL walk stopped. When the quoted text up to its closing quote is a
// userinfo, an "@" and a host with no such byte, it returns the closing
// quote's index; otherwise -1.
func quotedUserinfoEnd(s string, sep, end int) int {
	closing := -1
	for j := sep; j < len(s) && j < sep+maxLookahead; j++ {
		if s[j] == '\n' || s[j] == '\r' {
			return -1
		}
		if s[j] == '\\' {
			j++
			continue
		}
		if s[j] == '"' {
			closing = j
			break
		}
	}
	if closing <= end {
		return -1
	}
	u := s[sep:closing]
	a := strings.IndexByte(u, '@')
	if a < 0 {
		return -1
	}
	h := len(u)
	if k := strings.IndexAny(u[a:], "/?#"); k >= 0 {
		h = a + k
	}
	at := strings.LastIndexByte(u[:h], '@')
	userinfo, after := u[:at], u[at+1:]
	if sep+at < end || at == 0 || strings.Contains(userinfo, "://") {
		return -1
	}
	for i := 0; i < len(after); i++ {
		if isURLTerminator(after[i]) && after[i] != ',' && after[i] != '\'' {
			return -1
		}
	}
	if user, password, ok := strings.Cut(userinfo, ":"); ok {
		if user == "" || strings.ContainsAny(user, " \t\"\\/?#") || password == "" || password[0] == ' ' {
			return -1
		}
	} else if strings.Contains(userinfo, " ") {
		// Without a user:password shape, words before an "@" are prose.
		return -1
	}
	return closing
}

// schemeSeparator finds the first "://" in s, also written with JSON-escaped
// slashes (":\/\/", ":\u002f\u002f", ":\\/\\/"). It returns the index of the
// ":" and the separator's length, or -1.
func schemeSeparator(s string) (int, int) {
	from := 0
	for {
		j := strings.IndexByte(s[from:], ':')
		if j < 0 {
			return -1, 0
		}
		i := from + j
		n := 1
		ok := true
		for k := 0; k < 2; k++ {
			m := slashLen(s[i+n:])
			if m == 0 {
				ok = false
				break
			}
			n += m
		}
		if ok {
			return i, n
		}
		from = i + 1
	}
}

// slashLen is the length of a "/" at the start of s, literal or JSON-escaped
// once or twice, or 0.
func slashLen(s string) int {
	if strings.HasPrefix(s, "/") {
		return 1
	}
	if b, n := urlEscape(s); n > 0 && b == '/' {
		return n
	}
	return 0
}

// urlEscape reads the JSON escape at the start of s, written once or more
// (\/, \\\/, ...; \uXXXX, \\uXXXX, ...: a JSON string held in another JSON
// string escapes each backslash again), when it stands for a byte that can be
// part of a URL: "/" or a printable ASCII byte that does not end one. It
// returns the byte and the escape's length; any other escape (\", \n, ...)
// ends the URL, and the length is 0.
func urlEscape(s string) (byte, int) {
	p := 0
	for p < len(s) && s[p] == '\\' {
		p++
	}
	if p == 0 {
		return 0, 0
	}
	t := s[p:]
	if strings.HasPrefix(t, "/") {
		return '/', p + 1
	}
	if len(t) < 5 || t[0] != 'u' {
		return 0, 0
	}
	v, err := strconv.ParseUint(t[1:5], 16, 16)
	if err != nil || v <= ' ' || v >= 0x7f || isURLTerminator(byte(v)) {
		return 0, 0
	}
	return byte(v), p + 5
}

// redactEscapedURL redacts a URL written with JSON escapes. It reads the URL
// through its escapes and redacts it. The bytes before the first change and
// after the last are copied as written; between them each byte that was
// escaped is written back in the escape it was written with.
func redactEscapedURL(raw string, inOuterQuery bool, secrets *[]string) string {
	var plain strings.Builder
	rawAt := make([]int, 0, len(raw)+1) // where each decoded byte starts in raw
	escapes := map[byte]string{}
	for i := 0; i < len(raw); {
		rawAt = append(rawAt, i)
		if raw[i] == '\\' {
			if b, n := urlEscape(raw[i:]); n > 0 {
				escapes[b] = raw[i : i+n]
				plain.WriteByte(b)
				i += n
				continue
			}
		}
		plain.WriteByte(raw[i])
		i++
	}
	rawAt = append(rawAt, len(raw))
	decoded := plain.String()
	redactedURL := redactURLInner(decoded, 0, inOuterQuery, secrets)
	if redactedURL == decoded {
		return raw
	}
	pre := 0
	for pre < len(redactedURL) && pre < len(decoded) && redactedURL[pre] == decoded[pre] {
		pre++
	}
	suf := 0
	for suf < len(redactedURL)-pre && suf < len(decoded)-pre &&
		redactedURL[len(redactedURL)-1-suf] == decoded[len(decoded)-1-suf] {
		suf++
	}
	var out strings.Builder
	out.WriteString(raw[:rawAt[pre]])
	for i := pre; i < len(redactedURL)-suf; i++ {
		if esc, ok := escapes[redactedURL[i]]; ok {
			out.WriteString(esc)
		} else {
			out.WriteByte(redactedURL[i])
		}
	}
	out.WriteString(raw[rawAt[len(decoded)-suf]:])
	return out.String()
}

func isSchemeByte(b byte) bool {
	return b >= 'a' && b <= 'z' || b >= 'A' && b <= 'Z' || b >= '0' && b <= '9' || b == '+' || b == '-' || b == '.'
}

func isURLTerminator(b byte) bool {
	return b == ' ' || b == '\t' || b == '\n' || b == '\r' || b == '"' || b == '\'' || b == '<' || b == '>' || b == '\\' || b == ','
}

// brokenAuthority reports an authority net/url cannot have read as one: it
// holds a byte no authority holds, or a port that is not a number. Such an
// authority is the front of a userinfo whose password held a "/", "?" or "#".
func brokenAuthority(authority string) bool {
	if strings.HasPrefix(authority, "[") {
		return false
	}
	if strings.ContainsAny(authority, " \t\"\\") {
		return true
	}
	colon := strings.LastIndexByte(authority, ':')
	if colon < 0 || colon == len(authority)-1 {
		return false
	}
	for _, c := range authority[colon+1:] {
		if c < '0' || c > '9' {
			return true
		}
	}
	return false
}

// redactURL rewrites one URL with its credentials removed, adding each
// userinfo credential it removes to secrets.
//
// It works on the URL's text rather than on what net/url makes of it, so it
// fails closed: a URL net/url refuses (a bad %-escape in the userinfo or the
// host, a port that is not a number, a password holding a "/") is the text of
// the error Go returns for a misconfigured base_url, and it still loses its
// userinfo and its sensitive query values. Every byte that is not a
// credential stays as written.
func redactURL(raw string, depth int, secrets *[]string) string {
	return redactURLInner(raw, depth, false, secrets)
}

func redactURLInner(raw string, depth int, inOuterQuery bool, secrets *[]string) string {
	// Find the boundary first, then slice once. Growing a string a byte at a
	// time is quadratic, and the input is a caller's: a model name of
	// "https://host/" followed by a hundred thousand brackets reaches here
	// through an unknown-model error.
	end := len(raw)
	for end > 0 && strings.IndexByte(trailingPunctuation, raw[end-1]) >= 0 {
		end--
	}
	raw, trailing := raw[:end], raw[end:]

	sep := strings.Index(raw, "://")
	if sep < 0 {
		return raw + trailing
	}
	head, rest := raw[:sep+len("://")], raw[sep+len("://"):]

	// The authority runs to the first "/", "?" or "#", as net/url reads it;
	// the userinfo is everything before its last "@". When that authority
	// (or the host part after an "@" in the username) is broken or carries a
	// userinfo delimiter and an "@" follows, the "/", "?" or "#" was the
	// credential's: the userinfo runs to the last "@" before the host's end.
	authEnd := strings.IndexAny(rest, "/?#")
	if authEnd < 0 {
		authEnd = len(rest)
	}
	hostPart := rest[:authEnd]
	hasAt := false
	if at := strings.LastIndexByte(hostPart, '@'); at >= 0 {
		hostPart, hasAt = hostPart[at+1:], true
	}
	if brokenAuthority(hostPart) ||
		(!hasAt || (!strings.ContainsAny(hostPart, ".[]") && !strings.EqualFold(hostPart, "localhost"))) &&
			(hashOrQueryInUserinfo(rest, authEnd) || slashInUserinfo(rest, authEnd)) {
		if a := strings.IndexByte(rest[authEnd:], '@'); a > 0 && !strings.Contains(rest[:authEnd+a], "://") {
			a += authEnd
			authEnd = len(rest)
			if k := strings.IndexAny(rest[a:], "/?#"); k >= 0 {
				authEnd = a + k
			}
		}
	}
	authority, rest := rest[:authEnd], rest[authEnd:]
	var outerTail string
	if inOuterQuery {
		hostFrom := 0
		if at := strings.LastIndexByte(authority, '@'); at >= 0 {
			hostFrom = at + 1
		}
		if amp := strings.IndexByte(authority[hostFrom:], '&'); amp >= 0 {
			outerTail = authority[hostFrom+amp:] + rest
			authority, rest = authority[:hostFrom+amp], ""
		}
	}
	if !strings.Contains(authority, "@") {
		// A port that is not a number, with no "@" left: Go cut the URL at
		// a "#" in the password before quoting it, so the "port" is the
		// password's front.
		authority = redactBrokenPort(authority, secrets)
	}
	if at := strings.LastIndexByte(authority, '@'); at > 0 {
		userinfo, host := authority[:at], authority[at:]
		// If Go's url.Parse stopped before this '@' (e.g. a password holding
		// '/', '?' or '#'), url.Parse misread part of the userinfo as the
		// hostname or port, which can be echoed later in dial/TLS errors.
		if u, err := url.Parse(raw); err == nil {
			if h := u.Hostname(); h != "" && !strings.Contains(h, ":") && strings.Contains(userinfo, h) {
				*secrets = append(*secrets, h)
			}
			if p := u.Port(); p != "" && strings.Contains(userinfo, p) {
				*secrets = append(*secrets, p)
			}
		}
		if user, password, hasPassword := strings.Cut(userinfo, ":"); hasPassword {
			authority = user + ":" + redacted + host
			*secrets = append(*secrets, password)
		} else {
			// https://TOKEN@host/: a user with no password is how a key is
			// often passed, so the whole userinfo goes.
			authority = redacted + host
			*secrets = append(*secrets, userinfo)
		}
	}
	if outerTail != "" {
		fragment := ""
		if f := strings.IndexByte(outerTail, '#'); f >= 0 {
			outerTail, fragment = outerTail[:f], outerTail[f:]
		}
		outerParams := redactOuterQuery(outerTail[1:], depth, secrets)
		if len(fragment) > 1 {
			fragment = "#" + redactFragment(fragment[1:], depth, secrets)
		}
		return head + authority + "&" + outerParams + fragment + trailing
	}

	// The query runs from the first "?" to the fragment.
	path, query, fragment := rest, "", ""
	if f := strings.IndexByte(rest, '#'); f >= 0 {
		path, fragment = rest[:f], rest[f:]
	}
	q := strings.IndexByte(path, '?')
	if inOuterQuery {
		if amp := strings.IndexByte(path, '&'); amp >= 0 && (q < 0 || amp < q) {
			outerParams := redactOuterQuery(path[amp+1:], depth, secrets)
			path = path[:amp+1] + outerParams
			q = -1
		}
	}
	if q >= 0 {
		path, query = path[:q+1], path[q+1:]
	}
	if query != "" {
		if _, err := url.Parse(raw); err != nil {
			// net/url cannot read the URL, so there is no telling which of
			// its query's names holds a credential: the whole query goes.
			query = redacted
		} else if _, err := url.ParseQuery(query); err != nil {
			// ParseQuery drops a pair it cannot unescape, so a key with a bad
			// %-escape would never be seen and the raw query would go out as
			// written. There is no telling which part is the credential.
			query = redacted
		} else {
			query = redactQueryValues(query, depth, secrets)
		}
	}
	if len(fragment) > 1 {
		fragment = "#" + redactFragment(fragment[1:], depth, secrets)
	}

	return head + authority + path + query + fragment + trailing
}

// redactOuterQuery redacts "&"-separated query pairs that belong to an
// enclosing URL's query rather than the nested URL they are concatenated onto.
func redactOuterQuery(params string, depth int, secrets *[]string) string {
	if params == "" {
		return ""
	}
	if _, err := url.ParseQuery(params); err != nil {
		return redacted
	}
	return redactQueryValues(params, depth, secrets)
}

// redactFragment redacts a fragment written as parameters, as an OAuth
// implicit grant returns its token (#access_token=...), also behind a
// client-side route (#/callback?access_token=...). Pairs are replaced where
// they stand, and a fragment that is not parameters stays as written.
func redactFragment(fragment string, depth int, secrets *[]string) string {
	prefix, params := "", fragment
	if q := strings.IndexByte(fragment, '?'); q >= 0 && !strings.Contains(fragment[:q], "=") {
		prefix, params = fragment[:q+1], fragment[q+1:]
	}
	if !strings.Contains(params, "=") {
		return fragment
	}
	return prefix + redactQueryValues(params, depth, secrets)
}

// redactQueryValues replaces each sensitive parameter's value where it stands.
// Every other parameter keeps its order and its bytes: re-encoding the whole
// query would turn a "password=..." written inside another parameter's value
// into "password%3D...", which the key=value pattern privacy.RedactCredentials
// applies next no longer sees. A name that does not unescape is judged as
// written.
//
// A value that is itself a URL (a redirect target, written as is or
// %-encoded) is redacted as a URL of its own.
func redactQueryValues(rawQuery string, depth int, secrets *[]string) string {
	pairs := strings.Split(rawQuery, "&")
	for i, pair := range pairs {
		rawName, value, hasValue := strings.Cut(pair, "=")
		name, err := url.QueryUnescape(rawName)
		if err != nil {
			name = rawName
		}
		if !hasValue {
			if depth < maxNestedURLDepth {
				if v := redactNestedURL(rawName, depth+1, secrets); v != rawName {
					pairs[i] = v
					continue
				}
			} else if nestedTooDeep(rawName) {
				pairs[i] = redacted
				continue
			}
			if sensitiveQueryName(name) {
				pairs[i] = rawName + "=" + redacted
			}
			continue
		}
		if depth < maxNestedURLDepth {
			if v := redactNestedURL(rawName, depth+1, secrets); v != rawName {
				rawName = v
				pairs[i] = rawName + "=" + value
			}
		} else if nestedTooDeep(rawName) {
			rawName = redacted
			pairs[i] = rawName + "=" + value
		}
		if sensitiveQueryName(name) {
			if value != "" {
				*secrets = append(*secrets, value)
				if unescaped, uerr := url.QueryUnescape(value); uerr == nil && unescaped != "" && unescaped != value {
					*secrets = append(*secrets, unescaped)
				}
			}
			pairs[i] = rawName + "=" + redacted
			continue
		}
		if depth < maxNestedURLDepth {
			if v := redactNestedURL(value, depth+1, secrets); v != value {
				pairs[i] = rawName + "=" + v
			}
		} else if nestedTooDeep(value) {
			// Past the bound a nested URL is no longer read, so it cannot
			// go out as written either.
			pairs[i] = rawName + "=" + redacted
		}
	}
	return strings.Join(pairs, "&")
}

// redactNestedURL redacts a URL held in a query value. A %-encoded one is
// decoded, redacted and encoded back; when encoding it back would not give
// the value's own bytes for what is not a credential, the whole value goes.
// A value %-encoded more than once is decoded once more for each layer, up
// to maxNestedURLDepth, and a scheme-relative one (//user:pw@host) loses its
// userinfo as well.
func redactNestedURL(value string, depth int, secrets *[]string) string {
	if i := strings.Index(value, "://"); i >= 0 {
		start := i
		for start > 0 && isSchemeByte(value[start-1]) {
			start--
		}
		prefix := value[:start]
		if strings.Contains(prefix, "%") || strings.Contains(prefix, "//") {
			// An encoded URL may come before the literal one.
			prefix = redactNestedURL(prefix, depth, secrets)
		}
		return prefix + redactURL(value[start:], depth, secrets)
	}
	if strings.Contains(value, "//") {
		// The scheme-relative userinfo goes, and the rest of the value is
		// still read: a later %-encoded URL in it is decoded and redacted,
		// or the value goes whole, as for a value with no such userinfo.
		value = redactSchemeRelative(value, depth, secrets)
	}
	if !strings.Contains(value, "%") {
		return value
	}
	if depth > maxNestedURLDepth {
		// One more layer is not read; what it may hold goes.
		if nestedTooDeep(value) {
			return redacted
		}
		return value
	}
	decoded, err := url.QueryUnescape(value)
	if err != nil {
		// A layer that does not unescape cannot be read; when it holds an
		// encoded URL's bytes or a further layer, it goes (fail closed).
		if encodedURLMarks(value) {
			return redacted
		}
		return value
	}
	if decoded == value {
		return value
	}
	got := redactNestedURL(decoded, depth+1, secrets)
	if got == decoded {
		return value
	}
	if url.QueryEscape(decoded) == value {
		return url.QueryEscape(got)
	}
	return redacted
}

// encodedURLMarks reports a %-escape of ":", "/", "@" or "%" in value: the
// bytes an encoded URL, or a further encoding layer, is written with.
func encodedURLMarks(value string) bool {
	l := strings.ToLower(value)
	return strings.Contains(l, "%3a") || strings.Contains(l, "%2f") || strings.Contains(l, "%40") || strings.Contains(l, "%25")
}

// nestedTooDeep reports a query value past maxNestedURLDepth that may hold
// a URL the redactor no longer reads: it holds a "//" or an "@", or decoding
// it once gives one of those, a ":" or another %-escape layer. Such a value
// is replaced whole (fail closed); a plain value (a%20b) stays.
func nestedTooDeep(value string) bool {
	if strings.Contains(value, "//") || strings.Contains(value, "@") {
		return true
	}
	if !strings.Contains(value, "%") {
		return false
	}
	decoded, err := url.QueryUnescape(value)
	if err != nil {
		return true
	}
	return decoded != value && strings.ContainsAny(decoded, "/@:%")
}

// slashInUserinfo reports a "/" that ends the authority at authEnd but was
// the userinfo's: the authority's host is a single label with no "." (not
// "localhost"), and an "@" follows in the next path segment with a dotted
// host after it (https://TOKEN/x@host.example/, https://svc:12345/pw@host/).
// Go reads such a URL with the token as its host and echoes it in "lookup
// TOKEN".
func slashInUserinfo(rest string, authEnd int) bool {
	if authEnd >= len(rest) || rest[authEnd] != '/' {
		return false
	}
	host := rest[:authEnd]
	if a := strings.LastIndexByte(host, '@'); a >= 0 {
		host = host[a+1:]
	}
	numericPort := false
	if c := strings.LastIndexByte(host, ':'); c >= 0 && isDigits(host[c+1:]) {
		host, numericPort = host[:c], true
	}
	if host == "" || strings.ContainsAny(host, ".[]") || strings.EqualFold(host, "localhost") {
		return false
	}
	seg := rest[authEnd+1:]
	if e := strings.IndexAny(seg, "/?#"); e >= 0 {
		seg = seg[:e]
	}
	at := strings.LastIndexByte(seg, '@')
	if at < 0 {
		return false
	}
	after := seg[at+1:]
	// After "user:digits/" the host need not be dotted (user:1234/pw@host):
	// a path segment holding an "@" after a port is a password's rest.
	return strings.Contains(after, ".") || numericPort && at > 0 && after != ""
}

// redactSchemeRelative removes the userinfo from each scheme-relative URL
// in s (//user:pw@host, //TOKEN@host): a "//" at the start of s or after a
// space, quote, bracket, "=" or ",", whose authority holds an "@" with a host
// after it. Each userinfo it removes is added to secrets.
func redactSchemeRelative(s string, depth int, secrets *[]string) string {
	if !strings.Contains(s, "//") {
		return s
	}
	var out strings.Builder
	last := 0
	for i := 0; i < len(s); {
		k := strings.Index(s[i:], "//")
		if k < 0 {
			break
		}
		j := i + k
		i = j + 2
		if j > 0 && strings.IndexByte(" \t\n\r\"'(<[{=,", s[j-1]) < 0 {
			continue
		}
		e := j + 2
		for e < len(s) && !isURLTerminator(s[e]) && strings.IndexByte("/?#", s[e]) < 0 {
			e++
		}
		authority := s[j+2 : e]
		if at := strings.LastIndexByte(authority, '@'); at <= 0 || at == len(authority)-1 {
			// A "/", "#" or "?" before the "@" may be the userinfo's
			// (//TOKEN/x@host, //TOKEN#x@host): read it as redactURL reads a
			// URL with a scheme, through the same gates.
			// Only a token-shaped authority is read so: //cdn/react@18.2.0
			// and //registry:4873/lodash@4.17.21 are paths, not userinfo.
			// The candidate is read past the nesting bound, so its query
			// starts no nested walk.
			if h := schemeRelativeHostEnd(s, e); h > e && tokenShaped(authority) {
				cand := "s:" + s[j:h]
				if r := redactURL(cand, max(depth, maxNestedURLDepth), secrets); r != cand {
					out.WriteString(s[last:j])
					out.WriteString(strings.TrimPrefix(r, "s:"))
					last, i = h, h
				}
			}
			continue
		} else if hostPart := authority[at+1:]; brokenAuthority(hostPart) || (!strings.ContainsAny(hostPart, ".[]") && !strings.EqualFold(hostPart, "localhost")) {
			// An "@" inside the username or password before a "/", "?" or "#"
			// (//us@er:pw#tail@host) leaves a broken or dotless "host" after
			// it and the real "@host" after s[e].
			if h := schemeRelativeHostEnd(s, e); h > e {
				cand := "s:" + s[j:h]
				if r := redactURL(cand, max(depth, maxNestedURLDepth), secrets); r != cand {
					out.WriteString(s[last:j])
					out.WriteString(strings.TrimPrefix(r, "s:"))
					last, i = h, h
					continue
				}
			}
		}
		out.WriteString(s[last:j])
		out.WriteString(strings.TrimPrefix(redactURL("s:"+s[j:e], 0, secrets), "s:"))
		last, i = e, e
	}
	if last == 0 {
		return s
	}
	out.WriteString(s[last:])
	return out.String()
}

// tokenShaped reports an authority that reads as a credential rather than a
// host: "user:password" with a password that is not a port number, or one
// word of at least 8 bytes holding a digit.
func tokenShaped(authority string) bool {
	if user, password, ok := strings.Cut(authority, ":"); ok {
		return user != "" && password != "" && !isDigits(password)
	}
	return len(authority) >= 8 && strings.ContainsAny(authority, "0123456789")
}

// schemeRelativeHostEnd looks past the "/", "#" or "?" at s[e] that ended a
// scheme-relative authority for an "@" in the same word, and returns where
// the host after it ends, or -1. Both reads stop at maxLookahead bytes, so
// each "//" costs a bounded walk.
func schemeRelativeHostEnd(s string, e int) int {
	if e >= len(s) || strings.IndexByte("/?#", s[e]) < 0 {
		return -1
	}
	at := -1
	for k := e + 1; k < len(s) && k < e+1+maxLookahead; k++ {
		if isURLTerminator(s[k]) || schemeSeparatorAt(s, k) {
			break
		}
		if s[k] == '@' {
			at = k
			break
		}
	}
	if at < 0 {
		return -1
	}
	h := at + 1
	for h < len(s) && h < at+1+maxLookahead && !isURLTerminator(s[h]) && strings.IndexByte("/?#", s[h]) < 0 {
		h++
	}
	return h
}

// sensitiveQueryName reports a query or fragment parameter name whose value
// is a credential: one of sensitiveQueryParams, or a name with a word that
// names one (accessToken, api_token, clientSecret, X-Amz-Credential,
// session_id, key[]). Matching words rather than exact names fails closed on
// the names no list holds, while names like alt, page, sv, api-version,
// model, q, fields or max_tokens stay as written.
func sensitiveQueryName(name string) bool {
	if i := strings.IndexByte(name, '['); i > 0 {
		name = name[:i]
	}
	lower := strings.ToLower(name)
	if sensitiveQueryParams[lower] || lower == "code" {
		return true
	}
	found, last := false, ""
	word := 0
	for i := 0; i <= len(name); i++ {
		// A word ends at a byte that is not a letter or a digit, and before
		// an upper-case letter that follows a lower-case one (accessToken)
		// or that starts a capitalised word after an acronym (APIKey).
		boundary := i == len(name) || !isAlnum(name[i])
		if !boundary && i > word && isUpper(name[i]) &&
			(isLower(name[i-1]) || i+1 < len(name) && isLower(name[i+1]) && isUpper(name[i-1])) {
			boundary = true
		}
		if !boundary {
			continue
		}
		if i > word {
			last = strings.ToLower(name[word:i])
			found = found || sensitiveWord(last)
		}
		word = i
		if i < len(name) && !isAlnum(name[i]) {
			word = i + 1
		}
	}
	// A name that ends in a word describing the credential rather than
	// holding it (token_type, token_type_hint, key_count) is not one.
	return found && !describingWords[last]
}

// describingWords end a parameter name that is about a credential but does
// not hold one.
var describingWords = map[string]bool{
	"type": true, "types": true, "hint": true, "count": true, "len": true, "length": true,
	"format": true, "method": true, "methods": true, "url": true, "uri": true, "endpoint": true,
	"expires": true, "expiry": true, "exp": true, "ttl": true, "version": true, "name": true,
}

// sensitiveWords are the words of a parameter name that make its value a
// credential.
var sensitiveWords = map[string]bool{
	"key": true, "apikey": true, "token": true, "secret": true, "secrets": true,
	"sig": true, "sign": true, "signature": true, "hmac": true, "jwt": true, "bearer": true,
	"pass": true, "passwd": true, "password": true, "passphrase": true, "passcode": true, "pwd": true,
	"auth": true, "authorization": true, "authentication": true,
	"credential": true, "credentials": true, "cred": true, "creds": true,
	"session": true, "sessionid": true, "sid": true, "assertion": true,
}

// sensitiveSuffixes end a word written without separators that names a
// credential (accesstoken, clientsecret, userpassword, secretkey).
var sensitiveSuffixes = []string{"token", "secret", "password", "passwd", "signature", "credential", "credentials", "apikey", "accesskey", "secretkey", "privatekey"}

func sensitiveWord(w string) bool {
	if sensitiveWords[w] {
		return true
	}
	if strings.HasPrefix(w, "auth") && !strings.HasPrefix(w, "author") || strings.HasPrefix(w, "session") {
		return true
	}
	for _, suffix := range sensitiveSuffixes {
		if strings.HasSuffix(w, suffix) {
			return true
		}
	}
	return false
}

func isAlnum(b byte) bool { return isLower(b) || isUpper(b) || b >= '0' && b <= '9' }
func isLower(b byte) bool { return b >= 'a' && b <= 'z' }
func isUpper(b byte) bool { return b >= 'A' && b <= 'Z' }

// hashOrQueryInUserinfo reports a "#" or "?" that ends the authority at
// authEnd but was the userinfo's: an "@" follows it before any "/", with no
// query pair in between (https://TOKEN#x@host/, https://svc#pw@host/).
func hashOrQueryInUserinfo(rest string, authEnd int) bool {
	if authEnd >= len(rest) || (rest[authEnd] != '#' && rest[authEnd] != '?') {
		return false
	}
	tail := rest[authEnd+1:]
	at := strings.IndexByte(tail, '@')
	if at < 0 {
		return false
	}
	if slash := strings.IndexByte(tail, '/'); slash >= 0 && slash < at {
		if rest[authEnd] != '#' {
			return false
		}
		// A "#" followed by "/" then "@" is still a userinfo token
		// (https://TOKEN#x/y@host.invalid/) when the authority before "#" is a
		// dotless label (not localhost) and a dotted host follows "@".
		host := rest[:authEnd]
		if a := strings.LastIndexByte(host, '@'); a >= 0 {
			host = host[a+1:]
		}
		if c := strings.LastIndexByte(host, ':'); c >= 0 && isDigits(host[c+1:]) {
			host = host[:c]
		}
		if host == "" || strings.ContainsAny(host, ".[]") || strings.EqualFold(host, "localhost") {
			return false
		}
		segEnd := len(tail)
		if k := strings.IndexAny(tail[at:], "/?#"); k >= 0 {
			segEnd = at + k
		}
		lastAt := strings.LastIndexByte(tail[:segEnd], '@')
		return strings.Contains(tail[lastAt+1:segEnd], ".")
	}
	return rest[authEnd] == '#' || !strings.ContainsAny(tail[:at], "=&")
}

// redactBrokenPort replaces a port that is not a number in an authority with
// no userinfo, adding it to secrets so Go's "invalid port" echo of it goes
// too. An authority whose port is a number, or that has none, is returned as
// it is.
func redactBrokenPort(authority string, secrets *[]string) string {
	if strings.HasPrefix(authority, "[") {
		return authority
	}
	colon := strings.LastIndexByte(authority, ':')
	if colon < 0 || colon == len(authority)-1 {
		return authority
	}
	port := authority[colon+1:]
	for _, c := range port {
		if c < '0' || c > '9' {
			*secrets = append(*secrets, port)
			return authority[:colon+1] + redacted
		}
	}
	return authority
}

// minEchoLen is the shortest front of a removed credential that is also
// removed where the rest of the message repeats it (Go's "lookup TOKEN" for a
// token it took for a host).
const minEchoLen = 6

// maxEchoSecrets is how many distinct removed credentials are always looked
// for again; echoScanBudget is how many bytes the passes for more may read in
// all. Past both, the message cannot be read for every echo at linear cost,
// so it goes whole (fail closed).
const (
	maxEchoSecrets = 8
	echoScanBudget = 8 << 20
)

// redactSecretEchoes removes, anywhere in s, each credential the URLs in it
// lost, and the front of each up to a "#", "?" or "/" (the part Go keeps
// when it cuts a URL there), when that front is long enough not to be an
// ordinary word of the message.
//
// Every echo is found in s as it came, before any is replaced, and each run
// of overlapping echoes then becomes one marker. So the result does not
// depend on the order the credentials were found in: a shorter credential
// that is a piece of a longer one cannot break the longer one's echo, two
// echoes that overlap both go whole, and a marker never makes or completes
// a match of its own.
func redactSecretEchoes(s string, secrets []string) string {
	if len(s) > maxEchoText {
		return redacted
	}
	// Each distinct credential is a pass over s; a caller's text of many URLs
	// must stay linear to redact.
	// The first maxEchoSecrets are looked for as they come; past them a
	// repeated one is skipped and distinct ones are read while the budget
	// lasts.
	extra := max(0, echoScanBudget/(len(s)+1)-maxEchoSecrets)
	seen := make(map[string]bool, len(secrets))
	// pieces are what is looked for anywhere in s, each once.
	var pieces []string
	looked := map[string]bool{}
	lookFor := func(piece string) {
		if !looked[piece] {
			looked[piece] = true
			pieces = append(pieces, piece)
		}
	}
	// A credential read from text where an earlier one was already replaced
	// holds the marker in that one's place, and its echo holds the earlier
	// credential instead. Each part around the marker is looked for too, so
	// no part of that echo is kept: one long enough not to be an ordinary
	// word anywhere, a shorter one (or one that is a piece of the marker)
	// where it touches, on the marker's side, an echo found here. Past
	// maxMarkedParts distinct parts the message goes whole (fail closed).
	long := map[string]bool{}
	var short []markedPart
	for i, secret := range secrets {
		if i >= maxEchoSecrets {
			if seen[secret] {
				continue
			}
			if extra == 0 {
				return redacted
			}
			extra--
		}
		seen[secret] = true
		front := secret
		if i := strings.IndexAny(secret, "#?/"); i >= 0 {
			front = secret[:i]
		}
		for _, piece := range []string{secret, front} {
			if len(piece) < minEchoLen || strings.Contains(redacted, piece) {
				continue
			}
			lookFor(piece)
			if !strings.Contains(piece, redacted) {
				continue
			}
			parts := strings.Split(piece, redacted)
			for k, part := range parts {
				if part == "" || long[part] {
					continue
				}
				if len(part) >= minEchoLen && !strings.Contains(redacted, part) {
					if len(long)+len(short) == maxMarkedParts {
						return redacted
					}
					long[part] = true
					lookFor(part)
					continue
				}
				short = addMarkedPart(short, part, k < len(parts)-1, k > 0)
				if len(long)+len(short) > maxMarkedParts {
					return redacted
				}
			}
		}
	}
	// Where each echo starts and ends is kept only when a short part may
	// be marked beside one.
	m := echoMarks{anchors: len(short) > 0}
	for _, piece := range pieces {
		m.longest = max(m.longest, len(piece))
	}
	for _, piece := range pieces {
		m.mark(s, piece)
	}
	if m.cover == nil {
		return s
	}
	if !m.markTouching(s, short) {
		return redacted
	}
	// Each run of echoes that overlap or touch is one run of covered bytes
	// and becomes one marker, written in one sweep over s. Every run holds
	// an echo of at least minEchoLen bytes (a short part is marked only
	// beside one), so the message grows by at most a third.
	var out strings.Builder
	out.Grow(len(s) + len(s)/3 + len(redacted))
	kept := 0
	for i := m.cover.next(0, len(s), true); i < len(s); i = m.cover.next(i, len(s), true) {
		end := m.cover.next(i, len(s), false)
		out.WriteString(s[kept:i])
		out.WriteString(redacted)
		i, kept = end, end
	}
	out.WriteString(s[kept:])
	return out.String()
}

// maxMarkedParts is how many distinct parts of credentials that hold the
// marker are looked for: a long one is a pass over the message like a
// credential, a short one is read only beside an echo.
const maxMarkedParts = 2 * maxEchoSecrets

// maxEchoText is the longest text whose echoes are marked by position;
// past it the message goes whole (fail closed).
const maxEchoText = 1<<31 - 1

// echoMarks records the echoes found in a message, one bit per byte:
// starts says an echo starts at i, ends that one ends at j (0 <= j <=
// len(s)), and cover that byte i is inside one. All are made on the first
// echo found; starts and ends only when anchors is set.
type echoMarks struct {
	anchors             bool
	starts, ends, cover bitset
	// border is the table of one pass, made once for the longest piece.
	longest int
	border  []int32
}

func (m *echoMarks) add(from, to int) {
	if m.cover == nil {
		return
	}
	m.starts.set(from)
	m.ends.set(to)
	m.cover.setRange(from, to)
}

// bitset is a set of small non-negative numbers, one bit each.
type bitset []uint64

func newBitset(n int) bitset { return make(bitset, n/64+1) }

func (b bitset) has(i int) bool { return b[i>>6]&(1<<(uint(i)&63)) != 0 }

func (b bitset) set(i int) { b[i>>6] |= 1 << (uint(i) & 63) }

// setRange adds every number in [from, to), a word at a time.
func (b bitset) setRange(from, to int) {
	for from < to {
		w, lo := from>>6, uint(from)&63
		hi := min(uint(to-from)+lo, 64)
		b[w] |= (^uint64(0) >> (64 - (hi - lo))) << lo
		from += int(hi - lo)
	}
}

// next returns the first i in [from, limit) whose bit is want, or limit.
// Words that hold none are skipped whole.
func (b bitset) next(from, limit int, want bool) int {
	for i := from; i < limit; {
		w := b[i>>6]
		if !want {
			w = ^w
		}
		w >>= uint(i) & 63
		if w == 0 {
			i = (i | 63) + 1
			continue
		}
		return min(i+bits.TrailingZeros64(w), limit)
	}
	return limit
}

// markedPart is a part, too short to look for on its own, of a credential
// that holds the marker: before says the marker follows it, after that the
// marker comes before it.
type markedPart struct {
	text          string
	before, after bool
}

func addMarkedPart(parts []markedPart, text string, before, after bool) []markedPart {
	for i := range parts {
		if parts[i].text == text {
			parts[i].before = parts[i].before || before
			parts[i].after = parts[i].after || after
			return parts
		}
	}
	return append(parts, markedPart{text, before, after})
}

// mark records every place piece occurs in s, overlapping ones too. s is
// read once from the first match on (Knuth-Morris-Pratt, skipping to the
// next byte that can start the piece while nothing is matched), so a pass
// stays linear however the piece repeats.
func (m *echoMarks) mark(s, piece string) {
	at := strings.Index(s, piece)
	if at < 0 {
		return
	}
	if m.cover == nil {
		m.cover = newBitset(len(s))
		if m.anchors {
			m.starts, m.ends = newBitset(len(s)), newBitset(len(s)+1)
		}
	}
	// border[k] is the length of the longest proper prefix of piece[:k+1]
	// that is also its suffix.
	if m.border == nil {
		m.border = make([]int32, m.longest)
	}
	border := m.border[:len(piece)]
	border[0] = 0
	for k, b := 1, int32(0); k < len(piece); k++ {
		for b > 0 && piece[k] != piece[b] {
			b = border[b-1]
		}
		if piece[k] == piece[b] {
			b++
		}
		border[k] = b
	}
	// Matches come in order. Those that start one byte apart are kept as
	// one run [first, last] of starts and added when the run ends; covered
	// is where the last run added ended, so each byte is added to cover
	// once per pass.
	first, last, covered := -1, -1, 0
	flush := func() {
		if first < 0 {
			return
		}
		m.cover.setRange(max(first, covered), last+len(piece))
		covered = last + len(piece)
		if m.anchors {
			m.starts.setRange(first, last+1)
			m.ends.setRange(first+len(piece), last+len(piece)+1)
		}
	}
	n, size := 0, len(piece)
	for i := at; i < len(s); i++ {
		c := s[i]
		if n == 0 && c != piece[0] {
			k := strings.IndexByte(s[i+1:], piece[0])
			if k < 0 {
				break
			}
			i += k + 1
			c = s[i]
		}
		for n > 0 && c != piece[n] {
			n = int(border[n-1])
		}
		if c == piece[n] {
			n++
		}
		if n == size {
			start := i + 1 - size
			if start != last+1 || first < 0 {
				flush()
				first = start
			}
			last = start
			n = int(border[n-1])
		}
	}
	flush()
}

// markTouching marks each short part where it sits right before an echo
// (when the marker follows it in its credential) or right after one (when
// the marker comes before it). A part marked here is an echo too: its start
// and its end anchor further parts, so a credential recorded after chained
// rewrites, whose marker stands for another such credential, goes whole.
//
// The marks are the least set closed under that rule, found by reading each
// place an echo starts or ends once, for every part at once (a trie of the
// parts, read away from the anchor). A part that matches where an echo is
// already marked still makes its own end, or start, an anchor. So the marks
// do not depend on the order of the parts or of the echoes, and the cost is
// linear in s: at most len(s)+1 starts and ends, each read for at most the
// longest part's length, with no round over the message repeated. Past
// maxPartNodes trie nodes the message goes whole (false, fail closed).
func (m *echoMarks) markTouching(s string, parts []markedPart) bool {
	var c touching
	for _, p := range parts {
		c.maxPart = max(c.maxPart, len(p.text))
		if p.before && !c.before.add(p.text, true) {
			return false
		}
		if p.after && !c.after.add(p.text, false) {
			return false
		}
	}
	if c.before.next == nil && c.after.next == nil {
		return true
	}
	c.s, c.m = s, m
	c.readStarts, c.readEnds = newBitset(len(s)), newBitset(len(s)+1)
	// Every start and end found so far is read in order; one made while
	// reading is read before the sweep goes on, and none is read twice.
	full := func(w int) bool {
		return w < 0 || w >= len(m.cover) || m.starts[w]&m.ends[w]&m.cover[w] == ^uint64(0)
	}
	for w := 0; w<<6 <= len(s); w++ {
		// A part read from an anchor in word w marks only bytes, starts and
		// ends in words w-1 to w+1 (parts are shorter than a word); when
		// all of those are set already, reading adds nothing.
		if c.maxPart < 64 && full(w-1) && full(w) && full(w+1) {
			continue
		}
		for x := m.starts[w] | m.ends[w]; x != 0; x &= x - 1 {
			p := w<<6 + bits.TrailingZeros64(x)
			if p < len(s) && m.starts.has(p) {
				c.readStart(p)
			}
			if m.ends.has(p) {
				c.readEnd(p)
			}
			c.drain()
		}
	}
	return true
}

// touching is the state of markTouching: the parts, the starts and ends
// already read, and those made but not yet read.
type touching struct {
	s                    string
	m                    *echoMarks
	before, after        partTrie
	readStarts, readEnds bitset
	// pending holds the starts (2i) and ends (2j+1) made but not yet read,
	// only of the kinds there are parts to read for.
	pending anchorStack
	maxPart int
}

// add marks [from, to) for a part read from an anchor, and keeps its start
// and end to be read when they are new.
func (c *touching) add(from, to int) {
	if !c.m.starts.has(from) && c.before.next != nil {
		c.pending.push(uint32(from) << 1)
	}
	if !c.m.ends.has(to) && c.after.next != nil {
		c.pending.push(uint32(to)<<1 | 1)
	}
	c.m.add(from, to)
}

// readStart marks each part before the marker that ends where an echo
// starts at i.
func (c *touching) readStart(i int) {
	if c.readStarts.has(i) || c.before.next == nil {
		return
	}
	c.readStarts.set(i)
	for k, n := 1, 0; k <= i; k++ {
		if n = int(c.before.next[n][c.s[i-k]]); n == 0 {
			return
		}
		if c.before.end[n] {
			c.add(i-k, i)
		}
	}
}

// readEnd marks each part after the marker that starts where an echo ends
// at j.
func (c *touching) readEnd(j int) {
	if c.readEnds.has(j) || c.after.next == nil {
		return
	}
	c.readEnds.set(j)
	for k, n := j, 0; k < len(c.s); k++ {
		if n = int(c.after.next[n][c.s[k]]); n == 0 {
			return
		}
		if c.after.end[n] {
			c.add(j, k+1)
		}
	}
}

func (c *touching) drain() {
	for c.pending.n > 0 {
		x := c.pending.pop()
		if x&1 == 0 {
			c.readStart(int(x >> 1))
		} else {
			c.readEnd(int(x >> 1))
		}
	}
}

// anchorStack is a stack kept in blocks of a fixed size that are made once
// and kept, so it allocates no more than its deepest use rounded up to a
// block. A start or an end is pushed only when it is first made, so it never
// holds more than 2*len(s)+1 entries (4 bytes each).
type anchorStack struct {
	blocks [][]uint32
	n      int
}

const anchorBlock = 1 << 12

func (st *anchorStack) push(x uint32) {
	if st.n/anchorBlock == len(st.blocks) {
		st.blocks = append(st.blocks, make([]uint32, anchorBlock))
	}
	st.blocks[st.n/anchorBlock][st.n%anchorBlock] = x
	st.n++
}

func (st *anchorStack) pop() uint32 {
	st.n--
	return st.blocks[st.n/anchorBlock][st.n%anchorBlock]
}

// partTrie holds the short parts, each read from its anchor outward: a
// part before an echo is added last byte first. Node 0 is the root, and a
// child of 0 means none.
type partTrie struct {
	next [][256]uint8
	end  []bool
}

// maxPartNodes bounds the nodes of a partTrie, so node numbers fit a byte.
const maxPartNodes = 255

func (t *partTrie) add(part string, reversed bool) bool {
	if t.next == nil {
		t.next, t.end = make([][256]uint8, 1, 8), make([]bool, 1, 8)
	}
	n := 0
	for k := range len(part) {
		b := part[k]
		if reversed {
			b = part[len(part)-1-k]
		}
		if t.next[n][b] == 0 {
			if len(t.next) == maxPartNodes {
				return false
			}
			t.next = append(t.next, [256]uint8{})
			t.end = append(t.end, false)
			t.next[n][b] = uint8(len(t.next) - 1)
		}
		n = int(t.next[n][b])
	}
	t.end[n] = true
	return true
}

// redactPortEcho removes the part of a redacted password that Go's parse
// error repeats as the port it could not read: for a password holding a "/",
// net/url takes the userinfo for a host and reports invalid port ":<the
// password's front>". Only a port text found inside a password redacted
// from the same message is replaced.
func redactPortEcho(s string, secrets []string) string {
	const marker = `invalid port ":`
	var out strings.Builder
	rest := s
	for {
		i := strings.Index(rest, marker)
		if i < 0 {
			break
		}
		p := i + len(marker)
		q := -1
		for j := p; j < len(rest); j++ {
			if rest[j] == '\\' {
				j++
				continue
			}
			if rest[j] == '"' {
				q = j
				break
			}
		}
		if q < 0 {
			break
		}
		port := rest[p:q]
		out.WriteString(rest[:p])
		if port != "" && containsAny(secrets, port) {
			out.WriteString(redacted)
		} else {
			out.WriteString(port)
		}
		rest = rest[q:]
	}
	if out.Len() == 0 {
		return s
	}
	out.WriteString(rest)
	return out.String()
}

func containsAny(secrets []string, s string) bool {
	for _, secret := range secrets {
		if strings.Contains(secret, s) {
			return true
		}
	}
	return false
}

const misreadWrapping = `"'.,;()[]{}<>`

// misreadBoundary returns the length of the boundary that starts at
// message[i], or 0 when none does. A boundary ends a word that may be a host
// or a port in a message: one of the bytes no host url.Parse accepts, or a
// port, can hold, or a JSON \uXXXX escape, the form a JSON body gives such a
// byte. The "->" between "proxy:port" and "host:port" in a SOCKS dial error is
// not one, since a host can hold it; removeMisreadUserinfo splits a word there
// itself.
func misreadBoundary(message string, i int) int {
	switch message[i] {
	case ' ', '\t', '\n', '\r', ':', '/', '@', '?', '#':
		return 1
	case '\\':
		if i+5 < len(message) && message[i+1] == 'u' && isHex4(message[i+2:i+6]) {
			return 6
		}
		return 1
	}
	return 0
}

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
// on its own or inside misreadWrapping. A word runs to the next
// misreadBoundary. A "->" in a word splits it, as between "proxy:port" and
// "host:port" in a SOCKS dial error, but a host can hold "->" too: while one
// lies ahead, the rest of the word, then its core, then a host in markup after
// a '<' or a '>' (as in "<b>pass->word</b>") is tried before the split. A "->"
// whose '>' is spelled as an HTML entity or a JSON escape is read as "->", in
// the message and in each piece, and written back as it was spelled.
//
// Each byte of message is read a constant number of times by the forward
// passes: the spellings, the words and their arrows, the segments between
// arrows, the runs of misreadWrapping and the markup cuts, each read behind a
// cursor that only moves forward. Each word's backward walks read at most the
// word, each step a binary search over the pieces still matching. So the cost
// is O(n log P) for n message bytes and P pieces, with no term in words times
// pieces or segments times length. Preparing the pieces reads each a constant
// number of times and sorts those that can hold an arrow, each comparison
// reading at most the shorter of two, so O(m log P) for m bytes of pieces.
func removeMisreadUserinfo(message string, pieces map[string]bool) string {
	if len(pieces) == 0 {
		return message
	}
	message, spellings := readArrowSpellings(message)
	// Read pieces' arrow spellings even when the message has none, so plain
	// and spelled forms agree in both directions.
	var read map[string]bool
	for piece := range pieces {
		if _, sp := readArrowSpellings(piece); len(sp.at) > 0 {
			read = make(map[string]bool, len(pieces))
			for p := range pieces {
				text, _ := readArrowSpellings(p)
				read[text] = true
			}
			break
		}
	}
	if read != nil {
		pieces = read
	}
	r := &misreadRedactor{message: message, pieces: pieces, spellings: spellings}
	for piece := range pieces {
		r.maxLen = max(r.maxLen, len(piece))
		// Only such a piece can be the rest of a word from before a "->", or
		// the core of that rest, which ends in '-' when cut before the '>'.
		if strings.Contains(piece, "->") || strings.HasSuffix(piece, "-") {
			r.reversed = append(r.reversed, reversedBytes(piece))
		}
	}
	slices.Sort(r.reversed)
	r.out.Grow(len(message))
	for i := 0; i < len(message); {
		// No '>' read for another spelling is part of a boundary.
		if n := misreadBoundary(message, i); n > 0 {
			r.out.WriteString(message[i : i+n])
			i += n
			continue
		}
		end := i
		r.arrows = r.arrows[:0]
		for end < len(message) && misreadBoundary(message, end) == 0 {
			if message[end] == '-' && end+1 < len(message) && message[end+1] == '>' {
				r.arrows = append(r.arrows, int32(end))
			}
			end++
		}
		r.word(i, end)
		i = end
	}
	return r.out.String()
}

// misreadRedactor is what removeMisreadUserinfo keeps while it writes one
// message.
type misreadRedactor struct {
	message string
	pieces  map[string]bool
	maxLen  int
	out     strings.Builder

	// reversed is each piece that holds "->" or ends in '-', written
	// backwards, in sorted order.
	reversed []string

	// spellings is where the message had a '>' spelled another way, and
	// spelled is how many of those have been written or passed over.
	spellings arrowSpellings
	spelled   int

	// Kept from word to word: where each "->" of the word starts, and where a
	// piece in reversed starts when it runs to the end of the word (wordHits)
	// or to the end of its core (coreHits). Stored as int32 offsets to keep
	// per-word allocations compact.
	arrows, wordHits, coreHits []int32
}

// word writes message[from:to], a word whose arrows start at r.arrows, with
// the pieces in it replaced.
func (r *misreadRedactor) word(from, to int) {
	m, arrows := r.message, r.arrows
	if len(arrows) == 0 {
		r.segment(from, to)
		return
	}
	// With no piece that can hold an arrow, the word is only split at each.
	tryRest := len(r.reversed) > 0
	coreEnd := to
	var wordHits, coreHits []int32
	if tryRest {
		coreEnd = trimWrapping(m, from, to)
		r.wordHits = r.suffixHits(r.wordHits, from, to)
		wordHits, coreHits = r.wordHits, r.wordHits
		if coreEnd < to {
			r.coreHits = r.suffixHits(r.coreHits, from, coreEnd)
			coreHits = r.coreHits
		}
	}
	// p is how far the word is written, and arrows[a] is the first arrow at or
	// after p. cut is how far markup has been read for hosts, and lead is where
	// the last run of misreadWrapping read from p ended. None of them moves
	// back.
	p, a, cut, lead := from, 0, from, -1
	for p < to {
		if a < len(arrows) && int(arrows[a]) == p {
			r.writeSpelled(p, p+2)
			p += 2
			a++
			continue
		}
		if a == len(arrows) {
			r.segment(p, to)
			return
		}
		next := int(arrows[a])
		if tryRest {
			// The rest of the word is tried whole, then as its core: from past
			// the run of misreadWrapping at p, which ends before the '-' at
			// next, to coreEnd. A run already read is not read again.
			if _, ok := slices.BinarySearch(wordHits, int32(p)); ok {
				r.replace(p, p, to, to)
				return
			}
			if lead < p {
				lead = p
				for lead < to && strings.IndexByte(misreadWrapping, m[lead]) >= 0 {
					lead++
				}
			}
			if _, ok := slices.BinarySearch(coreHits, int32(lead)); ok {
				r.replace(p, lead, coreEnd, to)
				return
			}
			// Then a host in markup that holds the arrow at next: from after a
			// cut before next to the cut after it, or to the end of the word. A
			// host that ends before next is left to the segment, which tries
			// the whole segment first, so no part of a longer piece is shown.
			// The hosts read lie between cuts, and cut moves past each, so none
			// is read twice.
			c, hit := max(cut, p), false
			for c < next && !hit {
				if !angleCut(m, c) {
					c++
					continue
				}
				host := c + 1
				for host < to && angleCut(m, host) {
					host++
				}
				c = host
				for c < to && !angleCut(m, c) {
					c++
				}
				if c <= next {
					continue
				}
				if start, end, ok := r.matchPiece(host, c); ok {
					r.out.WriteString(removeMisreadAngleParts(m[p:host], r.pieces, r.maxLen))
					r.replace(host, start, end, c)
					hit = true
				}
			}
			cut = c
			if hit {
				p = c
				for a < len(arrows) && int(arrows[a]) < p {
					a++
				}
				continue
			}
			// Try the text up to and including the '-' before the arrow, so a
			// piece ending in '-' followed by '>' (plain or spelled) is
			// replaced consistently before continuing past the '>'.
			if start, end, ok := r.matchPiece(p, next+1); ok {
				r.replace(p, start, end, next+1)
				r.writeSpelled(next+1, next+2)
				p = next + 2
				a++
				continue
			}
		}
		r.segment(p, next)
		p = next
	}
}

// suffixHits is hits, emptied, then filled in ascending order with each s in
// [from, end) at which message[s:end] is a piece in r.reversed. It reads
// message backwards from end once, keeping the range of r.reversed that
// matches what it has read. The pieces in that range share the d bytes read
// so far, so they are in order of their byte at d, after the one piece of
// exactly d bytes, if there is one (pieces are distinct); when the first and
// last piece in the range share byte d, the step runs in constant time without
// binary searching. The walk stops when the range is empty or from is reached.
func (r *misreadRedactor) suffixHits(hits []int32, from, end int) []int32 {
	hits = hits[:0]
	lo, hi := 0, len(r.reversed)
	for s := end - 1; s >= from && lo < hi; s-- {
		d, c := end-1-s, r.message[s]
		if len(r.reversed[lo]) == d {
			lo++
			if lo == hi {
				break
			}
		}
		if firstByte := r.reversed[lo][d]; firstByte == r.reversed[hi-1][d] {
			if firstByte != c {
				break
			}
		} else {
			in := r.reversed[lo:hi]
			first := sort.Search(len(in), func(k int) bool { return in[k][d] >= c })
			last := sort.Search(len(in), func(k int) bool { return in[k][d] > c })
			lo, hi = lo+first, lo+last
		}
		if lo < hi && len(r.reversed[lo]) == d+1 {
			hits = append(hits, int32(s))
		}
	}
	slices.Reverse(hits)
	return hits
}

// matchPiece reports which part of message[from:to] is one of pieces: all of
// it, or else its core, what is left with the misreadWrapping bytes at both
// ends taken off. A part longer than every piece is not looked up.
func (r *misreadRedactor) matchPiece(from, to int) (int, int, bool) {
	m := r.message
	if from < to && to-from <= r.maxLen && r.pieces[m[from:to]] {
		return from, to, true
	}
	end := trimWrapping(m, from, to)
	start := from
	for start < end && strings.IndexByte(misreadWrapping, m[start]) >= 0 {
		start++
	}
	if start < end && end-start <= r.maxLen && r.pieces[m[start:end]] {
		return start, end, true
	}
	return 0, 0, false
}

// replace writes message[from:to] with message[start:end] written as
// redacted. What follows end can hold a '>' read for another spelling, the
// '>' after a piece that ends in '-', so it goes through writeSpelled; what
// comes before start is misreadWrapping after a boundary, an arrow or a cut,
// and cannot.
func (r *misreadRedactor) replace(from, start, end, to int) {
	r.out.WriteString(r.message[from:start])
	r.out.WriteString(redacted)
	r.writeSpelled(end, to)
}

// writeSpelled writes message[from:to] with each '>' that was read for
// another spelling written back as that spelling. Writes come in increasing
// order, so r.spelled only moves forward; it passes over the spellings in
// text that was replaced.
func (r *misreadRedactor) writeSpelled(from, to int) {
	at := r.spellings.at
	for r.spelled < len(at) && int(at[r.spelled]) < from {
		r.spelled++
	}
	for ; r.spelled < len(at) && int(at[r.spelled]) < to; r.spelled++ {
		k := int(at[r.spelled])
		r.out.WriteString(r.message[from:k])
		r.out.WriteString(r.spellings.table[r.spellings.index[r.spelled]])
		from = k + 1
	}
	r.out.WriteString(r.message[from:to])
}

// segment writes message[from:to], a part of a word with no "->" in it, as
// redacted when it is one of pieces, on its own or inside misreadWrapping,
// and otherwise with each part of it between '<' and '>' that is one
// replaced. Every '>' read for another spelling is the second byte of a
// "->", so none is in it.
func (r *misreadRedactor) segment(from, to int) {
	part := r.message[from:to]
	if text, ok := redactMisreadWord(part, r.pieces, r.maxLen); ok {
		r.out.WriteString(text)
	} else if strings.ContainsAny(part, "<>") {
		r.out.WriteString(removeMisreadAngleParts(part, r.pieces, r.maxLen))
	} else {
		r.out.WriteString(part)
	}
}

// arrowSpellings is where readArrowSpellings wrote a '>' for another spelling
// of it, and what that spelling was.
type arrowSpellings struct {
	at    []int32  // offsets of those '>' in the text returned, ascending
	index []uint8  // for each offset, where its spelling is in table
	table []string // each spelling seen, once; gtSpelling reads 80 at most
}

// readArrowSpellings is text with each '-' that is followed by a spelling of
// '>' written as "->", and where it wrote those. A SOCKS dial error's "->"
// can reach a message as "-&gt;", "-&#62;", "-&#x3e;" or with a JSON escape,
// and each is read as the arrow it stands for. Text with neither "-&" nor a
// '-' before a JSON escape in it is returned as it is.
func readArrowSpellings(text string) (string, arrowSpellings) {
	var spellings arrowSpellings
	if !strings.Contains(text, "-&") && !strings.Contains(text, `-\u`) {
		return text, spellings
	}
	var b strings.Builder
	var seen map[string]uint8
	done := 0 // text[:done] is in b
	for i := 0; i+1 < len(text); i++ {
		if text[i] != '-' {
			continue
		}
		n := gtSpelling(text[i+1:])
		if n == 0 {
			continue
		}
		if seen == nil {
			seen = make(map[string]uint8)
			b.Grow(len(text))
		}
		spelling := text[i+1 : i+1+n]
		k, ok := seen[spelling]
		if !ok {
			k = uint8(len(spellings.table))
			seen[spelling] = k
			spellings.table = append(spellings.table, spelling)
		}
		b.WriteString(text[done : i+1])
		spellings.at = append(spellings.at, int32(b.Len()))
		spellings.index = append(spellings.index, k)
		b.WriteByte('>')
		done = i + 1 + n
		i = done - 1
	}
	if done == 0 {
		return text, spellings
	}
	b.WriteString(text[done:])
	return b.String(), spellings
}

// jsonGT is the JSON escape of '>', a backslash and then "u003e", as
// encoding/json writes it.
const jsonGT = `\` + "u003e"

// gtSpelling is the length of the spelling of '>', other than '>' itself,
// that s starts with, or 0 when it starts with none. The spellings are the
// entity "&gt" in any letter case, and the numeric entities "&#62" and
// "&#x3e" with at most eight digits, leading zeros included, each with or
// without a closing ';'; and jsonGT, its last digit in either case. That
// makes 80 spellings in all.
func gtSpelling(s string) int {
	if n := len(jsonGT); len(s) >= n && s[:n-1] == jsonGT[:n-1] && (s[n-1] == 'e' || s[n-1] == 'E') {
		return n
	}
	if len(s) < 3 || s[0] != '&' {
		return 0
	}
	n := 0
	switch {
	case (s[1] == 'g' || s[1] == 'G') && (s[2] == 't' || s[2] == 'T'):
		n = len("&gt")
	case s[1] == '#' && (s[2] == 'x' || s[2] == 'X'):
		n = gtDigits(s, len("&#x"), 16)
	case s[1] == '#':
		n = gtDigits(s, len("&#"), 10)
	}
	if n > 0 && n < len(s) && s[n] == ';' {
		n++
	}
	return n
}

// gtDigits is where the digits that start at s[from] end, read in base, when
// there are one to eight of them and their value is that of '>', and 0
// otherwise. The whole run is read, up to a ninth digit, so "&#621" is not
// taken for "&#62" and a run longer than eight is refused.
func gtDigits(s string, from, base int) int {
	end, value := from, 0
	for end < len(s) && end-from <= 8 {
		d := hexValue(s[end])
		if d < 0 || d >= base {
			break
		}
		value = value*base + d
		end++
	}
	if end == from || end-from > 8 || value != '>' {
		return 0
	}
	return end
}

// hexValue is the value of c as a hexadecimal digit, or -1 when it is none.
func hexValue(c byte) int {
	switch {
	case c >= '0' && c <= '9':
		return int(c - '0')
	case c >= 'a' && c <= 'f':
		return int(c-'a') + 10
	case c >= 'A' && c <= 'F':
		return int(c-'A') + 10
	}
	return -1
}

// reversedBytes is s written backwards, byte by byte.
func reversedBytes(s string) string {
	b := make([]byte, len(s))
	for i := range len(s) {
		b[len(b)-1-i] = s[i]
	}
	return string(b)
}

// trimWrapping is end less the misreadWrapping bytes at the tail of
// message[from:end].
func trimWrapping(message string, from, end int) int {
	for end > from && strings.IndexByte(misreadWrapping, message[end-1]) >= 0 {
		end--
	}
	return end
}

// angleCut reports whether message[i] is a '<' or a '>' that splits markup
// from a host. The '>' of a "->" does not.
func angleCut(message string, i int) bool {
	return message[i] == '<' || message[i] == '>' && (i == 0 || message[i-1] != '-')
}

// redactMisreadWord replaces word when it is one of pieces, on its own or
// inside misreadWrapping, and reports whether it did. No piece is longer than
// maxLen, so a longer word or core is not looked up.
func redactMisreadWord(word string, pieces map[string]bool, maxLen int) (string, bool) {
	if len(word) <= maxLen && pieces[word] {
		return redacted, true
	}
	lead := len(word) - len(strings.TrimLeft(word, misreadWrapping))
	core := strings.TrimRight(word[lead:], misreadWrapping)
	if core != "" && len(core) <= maxLen && pieces[core] {
		return word[:lead] + redacted + word[lead+len(core):], true
	}
	return word, false
}

// removeMisreadAngleParts replaces each part of word between '<' and '>' that
// is one of pieces. A host can hold '<' or '>', so a whole word is tried first;
// this covers a misread host that touches markup, as in "<b>host</b>".
func removeMisreadAngleParts(word string, pieces map[string]bool, maxLen int) string {
	var out strings.Builder
	start := 0
	for i := 0; i <= len(word); i++ {
		if i < len(word) && word[i] != '<' && word[i] != '>' {
			continue
		}
		part, _ := redactMisreadWord(word[start:i], pieces, maxLen)
		out.WriteString(part)
		if i < len(word) {
			out.WriteByte(word[i])
		}
		start = i + 1
	}
	return out.String()
}
