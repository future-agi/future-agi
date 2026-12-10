package models

import (
	"encoding/json"
	"fmt"
	"net/url"
	"regexp"
	"slices"
	"sort"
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
// characters uses. The pattern is built on first use, since most messages hold
// no backslash and never need it.
type mixedSpellings struct {
	secret string
	once   sync.Once
	re     *regexp.Regexp
}

// pattern is the compiled pattern, or nil when none could be built.
func (m *mixedSpellings) pattern() *regexp.Regexp {
	m.once.Do(func() { m.re = spellingPattern(m.secret) })
	return m.re
}

func isASCIIAlnum(r rune) bool {
	return r >= '0' && r <= '9' || r >= 'a' && r <= 'z' || r >= 'A' && r <= 'Z'
}

// spellingPattern is an RE2 pattern that matches secret with each character in
// any of its spellings, or nil when the secret is not valid text. RE2 runs in
// time linear in the message, so mixing spellings adds no backtracking.
func spellingPattern(secret string) *regexp.Regexp {
	var b strings.Builder
	for _, r := range secret {
		if r == utf8.RuneError {
			return nil
		}
		b.WriteString(runePattern(r))
	}
	re, err := regexp.Compile(b.String())
	if err != nil {
		return nil
	}
	return re
}

// runePattern matches r as itself, as encoding/json writes it, as an escaped
// slash, or as a \uXXXX escape (a surrogate pair beyond the basic plane) whose
// hex digits are in either case.
func runePattern(r rune) string {
	plain := regexp.QuoteMeta(string(r))
	if isASCIIAlnum(r) {
		return plain
	}
	alts := []string{plain}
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
	alts = append(alts, escape.String())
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
			named.mixed = &mixedSpellings{secret: secret}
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

// removeNamed replaces each of secrets in message, verbatim and as JSON
// escapes it. Secrets must already be trimmed and ordered longest first.
func removeNamed(message string, secrets []namedSecret) string {
	for _, secret := range secrets {
		message = strings.ReplaceAll(message, secret.raw, redacted)
		if secret.escaped != "" {
			message = strings.ReplaceAll(message, secret.escaped, redacted)
		}
		for _, form := range secret.others {
			message = strings.ReplaceAll(message, form, redacted)
		}
		// Any spelling but the plain one starts with a backslash.
		if secret.mixed != nil && strings.Contains(message, `\`) {
			if re := secret.mixed.pattern(); re != nil {
				message = re.ReplaceAllLiteralString(message, redacted)
			}
		}
	}
	return message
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
// JSON \uXXXX escape, the form a JSON body gives such a byte. With arrow
// false the "->" is not a boundary, which reads a host that holds one whole.
func misreadBoundary(message string, i int, arrow bool) int {
	switch message[i] {
	case ' ', '\t', '\n', '\r', ':', '/', '@', '?', '#':
		return 1
	case '-':
		if arrow && i+1 < len(message) && message[i+1] == '>' {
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
	// A "-&gt;" is read as the "->" it stands for; escapedArrows marks where, so
	// the text written back keeps the spelling it had.
	var escapedArrows map[int]bool
	if strings.Contains(message, escapedArrow) {
		message, escapedArrows = readEscapedArrows(message)
	}
	maxLen := 0
	// arrowLens holds the lengths a word or a core must have to be a piece that
	// holds "->" (or ends in '-', which a core cut before a '>' leaves). Only a
	// word of such a length is looked up, so a long word is not hashed once per
	// segment of it.
	arrowLens := make(map[int]bool)
	for piece := range pieces {
		maxLen = max(maxLen, len(piece))
		if strings.Contains(piece, "->") || strings.HasSuffix(piece, "-") {
			arrowLens[len(piece)] = true
		}
	}
	var out strings.Builder
	out.Grow(len(message))
	// wordEnd is where the word that holds i ends with "->" not a boundary, and
	// coreEnd is that end less the misreadWrapping bytes at its tail. Both are
	// found once per word, not once per segment of it.
	wordEnd, coreEnd, lastArrow := 0, 0, -1
	for i := 0; i < len(message); {
		if n := misreadBoundary(message, i, true); n > 0 {
			if escapedArrows[i] {
				out.WriteString(escapedArrow)
			} else {
				out.WriteString(message[i : i+n])
			}
			i += n
			continue
		}
		if len(arrowLens) > 0 {
			if i >= wordEnd {
				wordEnd = i
				for wordEnd < len(message) && misreadBoundary(message, wordEnd, false) == 0 {
					wordEnd++
				}
				coreEnd = trimWrapping(message, i, wordEnd)
				// Found once per word, so a long word with no arrow left in
				// the rest of it is not scanned again at every segment.
				lastArrow = strings.LastIndex(message[i:wordEnd], "->")
				if lastArrow >= 0 {
					lastArrow += i
				}
			}
			// A host that holds "->" is one word; try that before splitting there.
			if lastArrow >= i {
				if text, ok := redactArrowWord(message, i, wordEnd, coreEnd, pieces, arrowLens); ok {
					out.WriteString(text)
					i = wordEnd
					continue
				}
				if prefix, text, end, ok := redactArrowInMarkup(message, i, wordEnd, pieces, arrowLens); ok {
					out.WriteString(removeMisreadAngleParts(prefix, pieces, maxLen))
					out.WriteString(text)
					i = end
					continue
				}
			}
		}
		j := i
		for j < len(message) && misreadBoundary(message, j, true) == 0 {
			j++
		}
		word := message[i:j]
		if text, ok := redactMisreadWord(word, pieces, maxLen); ok {
			out.WriteString(text)
		} else if strings.ContainsAny(word, "<>") {
			out.WriteString(removeMisreadAngleParts(word, pieces, maxLen))
		} else {
			out.WriteString(word)
		}
		i = j
	}
	return out.String()
}

// escapedArrow is the "->" of a SOCKS dial error as HTML writes it.
const escapedArrow = "-&gt;"

// readEscapedArrows is message with each escapedArrow written as "->", and the
// offsets in that text where one stood.
func readEscapedArrows(message string) (string, map[int]bool) {
	var b strings.Builder
	b.Grow(len(message))
	arrows := make(map[int]bool)
	for {
		i := strings.Index(message, escapedArrow)
		if i < 0 {
			b.WriteString(message)
			return b.String(), arrows
		}
		b.WriteString(message[:i])
		arrows[b.Len()] = true
		b.WriteString("->")
		message = message[i+len(escapedArrow):]
	}
}

// trimWrapping is end less the misreadWrapping bytes at the tail of
// message[from:end]. Callers find it once for a word, not once per segment.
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

// redactArrowWord is redactMisreadWord for message[i:end], whose core ends at
// coreEnd, when it holds "->". Both bounds are found by the caller, and a word
// or core is only looked up when its length is one a piece with an arrow has,
// so the cost of a call does not grow with the rest of a long word.
func redactArrowWord(message string, i, end, coreEnd int, pieces map[string]bool, arrowLens map[int]bool) (string, bool) {
	if arrowLens[end-i] && pieces[message[i:end]] {
		return redacted, true
	}
	start := i
	for start < coreEnd && strings.IndexByte(misreadWrapping, message[start]) >= 0 {
		start++
	}
	if coreEnd > start && arrowLens[coreEnd-start] && pieces[message[start:coreEnd]] {
		return message[i:start] + redacted + message[coreEnd:end], true
	}
	return "", false
}

// redactArrowInMarkup looks for a host that holds "->" and starts after a '<'
// or a '>' in the segment of the word message[i:wordEnd] that starts at i, as
// in "<b>pass->word</b>", and ends before the next one. It returns the text
// from i up to the host, what the host becomes, and where it ends.
func redactArrowInMarkup(message string, i, wordEnd int, pieces map[string]bool, arrowLens map[int]bool) (string, string, int, bool) {
	segEnd := i
	for segEnd < wordEnd && misreadBoundary(message, segEnd, true) == 0 {
		segEnd++
	}
	for c := i; c < segEnd; c++ {
		if !angleCut(message, c) {
			continue
		}
		start := c + 1
		for start < wordEnd && angleCut(message, start) {
			start++
		}
		end := start
		for end < wordEnd && !angleCut(message, end) {
			end++
		}
		if text, ok := redactArrowWord(message, start, end, trimWrapping(message, start, end), pieces, arrowLens); ok {
			return message[i:start], text, end, true
		}
		// No cut lies inside what was just read.
		c = max(c, end-1)
	}
	return "", "", 0, false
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
