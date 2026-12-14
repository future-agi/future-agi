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
		for _, form := range secret.others {
			spans = appendSecretSpans(spans, message, form)
		}
		// Any spelling but the plain one starts with a backslash.
		if secret.mixed != nil && strings.Contains(message, `\`) {
			if re := secret.mixed.pattern(); re != nil {
				for _, loc := range re.FindAllStringIndex(message, -1) {
					spans = append(spans, textSpan{start: loc[0], end: loc[1]})
				}
			}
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
	if len(spellings.at) > 0 {
		// Each piece is read the same way, so one spelled as the message was
		// still matches it, and two spellings of one piece become one.
		read := make(map[string]bool, len(pieces))
		for piece := range pieces {
			text, _ := readArrowSpellings(piece)
			read[text] = true
		}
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
				r.arrows = append(r.arrows, end)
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
	// or to the end of its core (coreHits).
	arrows, wordHits, coreHits []int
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
	var wordHits, coreHits []int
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
		if a < len(arrows) && arrows[a] == p {
			r.writeSpelled(p, p+2)
			p += 2
			a++
			continue
		}
		if a == len(arrows) {
			r.segment(p, to)
			return
		}
		next := arrows[a]
		if tryRest {
			// The rest of the word is tried whole, then as its core: from past
			// the run of misreadWrapping at p, which ends before the '-' at
			// next, to coreEnd. A run already read is not read again.
			if _, ok := slices.BinarySearch(wordHits, p); ok {
				r.replace(p, p, to, to)
				return
			}
			if lead < p {
				lead = p
				for lead < to && strings.IndexByte(misreadWrapping, m[lead]) >= 0 {
					lead++
				}
			}
			if _, ok := slices.BinarySearch(coreHits, lead); ok {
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
				for a < len(arrows) && arrows[a] < p {
					a++
				}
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
// exactly d bytes, if there is one (pieces are distinct); each step narrows
// the range with a binary search on that byte. The walk stops when the range
// is empty or from is reached.
func (r *misreadRedactor) suffixHits(hits []int, from, end int) []int {
	hits = hits[:0]
	lo, hi := 0, len(r.reversed)
	for s := end - 1; s >= from && lo < hi; s-- {
		d, c, in := end-1-s, r.message[s], r.reversed[lo:hi]
		first := sort.Search(len(in), func(k int) bool { return len(in[k]) > d && in[k][d] >= c })
		last := sort.Search(len(in), func(k int) bool { return len(in[k]) > d && in[k][d] > c })
		lo, hi = lo+first, lo+last
		if lo < hi && len(r.reversed[lo]) == d+1 {
			hits = append(hits, s)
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
	for r.spelled < len(at) && at[r.spelled] < from {
		r.spelled++
	}
	for ; r.spelled < len(at) && at[r.spelled] < to; r.spelled++ {
		k := at[r.spelled]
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
	at    []int    // offsets of those '>' in the text returned, ascending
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
		spellings.at = append(spellings.at, b.Len())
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
