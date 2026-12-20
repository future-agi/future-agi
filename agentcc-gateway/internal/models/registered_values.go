package models

import (
	"bytes"
	"strconv"
	"strings"
	"unicode/utf16"
	"unicode/utf8"
)

// ContainsRegisteredValue reports whether body holds a credential registered
// with AddConfigSecrets, either as supplied or JSON-escaped (including escaped
// "/" and \u-escaped non-ASCII spellings). A handler that relays an upstream's
// error body as it came uses it to answer with a fixed error instead when the
// body quotes one.
func ContainsRegisteredValue(body []byte) bool {
	if len(body) == 0 {
		return false
	}
	secrets := registeredSecrets()
	if len(secrets) == 0 {
		return false
	}
	for _, secret := range secrets {
		if secret.quotedInRawOrEscaped(body) {
			return true
		}
	}
	if bytes.IndexByte(body, '\\') >= 0 {
		decoded := unescapeJSONStringBytes(body)
		for _, secret := range secrets {
			if bytes.Contains(decoded, []byte(secret.raw)) {
				return true
			}
		}
	}
	if bytes.IndexByte(body, '%') >= 0 && containsSecretInPercentSpans(body, secrets) {
		return true
	}
	return false
}

// containsSecretInPercentSpans scans body in coarse ASCII whitespace-delimited
// runs, decoding valid %XX escapes without splitting on quotes, backticks,
// angle brackets, or backslashes, and checks whether any secret is quoted in
// the decoded run.
func containsSecretInPercentSpans(body []byte, secrets []namedSecret) bool {
	n := len(body)
	for i := 0; i < n; {
		for i < n && isASCIIWhitespace(body[i]) {
			i++
		}
		start := i
		hasPercent := false
		for i < n && !isASCIIWhitespace(body[i]) {
			if body[i] == '%' {
				hasPercent = true
			}
			i++
		}
		if !hasPercent {
			continue
		}
		decoded, changed := decodePercentSpanBytes(body[start:i])
		if !changed {
			continue
		}
		for _, secret := range secrets {
			if secret.quotedIn(decoded) {
				return true
			}
		}
	}
	return false
}

func decodePercentSpanBytes(span []byte) ([]byte, bool) {
	out := make([]byte, 0, len(span))
	changed := false
	for i := 0; i < len(span); {
		if span[i] == '%' && i+2 < len(span) {
			hi := hexValue(span[i+1])
			lo := hexValue(span[i+2])
			if hi >= 0 && lo >= 0 {
				out = append(out, byte(hi<<4|lo))
				changed = true
				i += 3
				continue
			}
		}
		out = append(out, span[i])
		i++
	}
	return out, changed
}

// quotedInRawOrEscaped reports whether body holds the secret as supplied or,
// when that spelling differs, as encoding/json writes it inside a string.
func (s namedSecret) quotedInRawOrEscaped(body []byte) bool {
	return bytes.Contains(body, []byte(s.raw)) || (s.escaped != "" && bytes.Contains(body, []byte(s.escaped)))
}

// quotedIn reports whether body holds the secret in raw, encoding/json-escaped,
// or general JSON-escaped form (including "\/" and "\uXXXX" spellings).
func (s namedSecret) quotedIn(body []byte) bool {
	if s.quotedInRawOrEscaped(body) {
		return true
	}
	if bytes.IndexByte(body, '\\') < 0 {
		return false
	}
	return bytes.Contains(unescapeJSONStringBytes(body), []byte(s.raw))
}

// unescapeJSONStringBytes decodes JSON string escape sequences (\/, \uXXXX
// including UTF-16 surrogate pairs, and standard single-character escapes) in
// body while preserving all other bytes verbatim.
func unescapeJSONStringBytes(body []byte) []byte {
	out := make([]byte, 0, len(body))
	for i := 0; i < len(body); i++ {
		if body[i] != '\\' || i+1 >= len(body) {
			out = append(out, body[i])
			continue
		}
		switch body[i+1] {
		case '/', '"', '\\':
			out = append(out, body[i+1])
			i++
		case 'b':
			out = append(out, '\b')
			i++
		case 'f':
			out = append(out, '\f')
			i++
		case 'n':
			out = append(out, '\n')
			i++
		case 'r':
			out = append(out, '\r')
			i++
		case 't':
			out = append(out, '\t')
			i++
		case 'u':
			if i+6 <= len(body) {
				if v, err := strconv.ParseUint(string(body[i+2:i+6]), 16, 16); err == nil {
					r := rune(v)
					if utf16.IsSurrogate(r) && i+12 <= len(body) && body[i+6] == '\\' && body[i+7] == 'u' {
						if v2, err2 := strconv.ParseUint(string(body[i+8:i+12]), 16, 16); err2 == nil {
							r = utf16.DecodeRune(r, rune(v2))
							var buf [utf8.UTFMax]byte
							n := utf8.EncodeRune(buf[:], r)
							out = append(out, buf[:n]...)
							i += 11
							continue
						}
					}
					var buf [utf8.UTFMax]byte
					n := utf8.EncodeRune(buf[:], r)
					out = append(out, buf[:n]...)
					i += 5
					continue
				}
			}
			out = append(out, body[i])
		default:
			out = append(out, body[i])
		}
	}
	return out
}

// ContainsSecret reports whether body holds a credential registered with
// AddConfigSecrets, or one of the provider credentials recorded for this
// request with AddLogSecrets, such as an org's own provider key. Each is
// matched as supplied or JSON-escaped (including escaped "/" and \u-escaped
// non-ASCII spellings), and only when it is at least minSecretLen bytes long
// once trimmed. A handler that relays an upstream's error body as it came
// answers with a fixed error instead when the body quotes one.
func (rc *RequestContext) ContainsSecret(body []byte) bool {
	if len(body) == 0 {
		return false
	}
	if ContainsRegisteredValue(body) {
		return true
	}
	secrets := rc.secretsForLog()
	if len(secrets) == 0 {
		return false
	}
	var decoded []byte
	var named []namedSecret
	hasBackslash := bytes.IndexByte(body, '\\') >= 0
	hasPercent := bytes.IndexByte(body, '%') >= 0
	for _, secret := range secrets {
		if secret = strings.TrimSpace(secret); len(secret) < minSecretLen {
			continue
		}
		ns := newNamedSecret(secret)
		if ns.quotedInRawOrEscaped(body) {
			return true
		}
		if hasBackslash {
			if decoded == nil {
				decoded = unescapeJSONStringBytes(body)
			}
			if bytes.Contains(decoded, []byte(ns.raw)) {
				return true
			}
		}
		if hasPercent {
			named = append(named, ns)
		}
	}
	if len(named) > 0 && containsSecretInPercentSpans(body, named) {
		return true
	}
	return false
}

// ContainsSecretValue reports whether body holds secret (once trimmed, if at
// least minSecretLen bytes) in raw, encoding/json-escaped, general
// JSON-escaped (including "\/" and "\uXXXX"), or partly percent-encoded form.
func ContainsSecretValue(body []byte, secret string) bool {
	if len(body) == 0 {
		return false
	}
	secret = strings.TrimSpace(secret)
	if len(secret) < minSecretLen {
		return false
	}
	ns := newNamedSecret(secret)
	if ns.quotedIn(body) {
		return true
	}
	return bytes.IndexByte(body, '%') >= 0 && containsSecretInPercentSpans(body, []namedSecret{ns})
}
