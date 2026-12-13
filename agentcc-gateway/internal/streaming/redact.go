package streaming

import (
	"bytes"
	"encoding/json"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// RedactEvent returns ev with every URL credential removed from it, by the
// one URL rule set models.RedactCredentials applies to every error body.
//
// A native stream relays the upstream's own error event as it was sent, and
// that event's message can echo back the URL the upstream was called with,
// key and all. Only the credential changes: each JSON string in the event is
// redacted as the text it decodes to and written back in place, so the
// framing, the event name and every other byte (field order, spacing, the
// error's type and code) stay as the upstream sent them. An event with no
// credential in it comes back unchanged, Raw included.
func RedactEvent(ev Event) Event {
	if raw := redactRaw(ev.Raw, true, nil, false); raw != nil {
		ev.Raw = raw
	}
	return ev
}

// RedactErrorEvent returns ev, an upstream's error event or error body that the
// server relays to the caller, with its credentials removed while keeping the
// framing and JSON shape valid. In each piece of text, in this order:
//
//  1. secrets, the request's own provider credential(s), are removed exactly,
//     as supplied and as JSON escapes them, so a key of a shape the patterns
//     do not know is removed too;
//  2. every value registered with models.AddConfigSecrets is removed exactly,
//     whether or not secrets is empty;
//  3. URL credentials and the shared credential patterns (bearer tokens,
//     sk-/AIza/AKIA keys, key=value pairs) are removed.
func RedactErrorEvent(ev Event, secrets ...string) Event {
	if raw := redactRaw(ev.Raw, false, secrets, true); raw != nil {
		ev.Raw = raw
	}
	return ev
}

// RedactProviderErrorEvent is RedactErrorEvent for a provider adapter: secrets,
// the adapter's own key(s), are removed exactly, then URL credentials and the
// shared credential patterns, and a value registered with
// models.AddConfigSecrets is left in place. The server checks an error body it
// relays as it came for such a value and answers with its own fixed message
// when it finds one (see models.ContainsRegisteredValue), so the adapter must
// not remove it first.
func RedactProviderErrorEvent(ev Event, secrets ...string) Event {
	if raw := redactRaw(ev.Raw, false, secrets, false); raw != nil {
		ev.Raw = raw
	}
	return ev
}

// redactRaw is raw with its credentials removed, or nil when it has none.
// secrets, and registered (whether the values registered with
// models.AddConfigSecrets are removed), are only used when urlOnly is false.
func redactRaw(raw []byte, urlOnly bool, secrets []string, registered bool) []byte {
	var out []byte
	changed := false
	text := 0 // start of the text not yet copied to out
	for i := 0; i < len(raw); {
		if raw[i] != '"' {
			i++
			continue
		}
		end := stringEnd(raw, i)
		if end < 0 {
			// An unterminated quote: the rest of the line is text.
			i++
			continue
		}
		literal := raw[i:end]
		if redacted, ok := redactLiteral(literal, urlOnly, secrets, registered); ok {
			out, changed = appendText(out, raw[text:i], changed, urlOnly, secrets, registered)
			out = append(out, redacted...)
			changed = true
		} else {
			out, changed = appendText(out, raw[text:end], changed, urlOnly, secrets, registered)
		}
		text = end
		i = end
	}
	out, changed = appendText(out, raw[text:], changed, urlOnly, secrets, registered)
	if !changed {
		return nil
	}
	return out
}

// appendText appends text outside any complete JSON string, a data line that
// is not JSON for one, or a body cut off inside a string, with its
// credentials removed. The text goes to models.RedactCredentials (or
// redactErrorText for error events) whatever it holds: a URL there may be
// written with JSON-escaped slashes (https:\/\/, https:\u002f\u002f) as well
// as a literal "://", and RedactCredentials reads both, returning text with no
// URL in it at once.
func appendText(out, text []byte, changed, urlOnly bool, secrets []string, registered bool) ([]byte, bool) {
	if len(text) == 0 {
		return out, changed
	}
	var redacted string
	if urlOnly {
		redacted = models.RedactCredentials(string(text))
	} else {
		redacted = redactErrorText(string(text), secrets, registered)
	}
	return append(out, redacted...), changed || redacted != string(text)
}

// stringEnd is the index just past the JSON string literal that starts at
// raw[start], or -1 when the line ends before it does.
func stringEnd(raw []byte, start int) int {
	for i := start + 1; i < len(raw); i++ {
		switch raw[i] {
		case '\\':
			i++
		case '"':
			return i + 1
		case '\n', '\r':
			return -1
		}
	}
	return -1
}

// redactLiteral is the JSON string literal with its credentials removed, and
// whether it changed. A literal is decoded first, so a URL written with
// escapes ("https:\/\/...", "\u0026key=...") is seen as the client will
// read it.
func redactLiteral(literal []byte, urlOnly bool, secrets []string, registered bool) ([]byte, bool) {
	if urlOnly && !bytes.ContainsAny(literal, `:\`) {
		return nil, false
	}
	var s string
	if err := json.Unmarshal(literal, &s); err != nil {
		var redacted string
		if urlOnly {
			redacted = models.RedactCredentials(string(literal))
		} else {
			redacted = redactErrorText(string(literal), secrets, registered)
		}
		return []byte(redacted), redacted != string(literal)
	}
	var redacted string
	if urlOnly {
		redacted = models.RedactCredentials(s)
	} else {
		redacted = redactErrorText(s, secrets, registered)
	}
	if redacted == s {
		return nil, false
	}
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(redacted); err != nil {
		return nil, false
	}
	return bytes.TrimSuffix(buf.Bytes(), []byte("\n")), true
}

// redactErrorText applies the shared credential redactor to provider error
// text while preserving trailing sentence punctuation (such as ": permission
// denied") that models.RedactCredentials kept after an already-REDACTED URL
// query credential. secrets, the request's or the provider's own key(s), are
// removed exactly first, then, when registered is set, every value registered
// with models.AddConfigSecrets, also exactly, whether or not secrets is
// empty; both before any pattern can rewrite part of one and leave the rest.
func redactErrorText(s string, secrets []string, registered bool) string {
	if len(secrets) > 0 {
		s = models.RemoveNamedSecrets(s, secrets...)
	}
	if registered {
		s = models.RemoveRegisteredValues(s)
	}
	redacted := models.RedactCredentials(s)
	if !strings.Contains(redacted, "REDACTED") {
		return privacy.RedactCredentials(s, common.ProviderRedacted)
	}
	for _, p := range privacy.CredentialPatterns() {
		marker := common.ProviderRedacted(p.Name)
		if p.Keep == "" {
			redacted = p.Re.ReplaceAllString(redacted, marker)
			continue
		}
		redacted = p.Re.ReplaceAllStringFunc(redacted, func(match string) string {
			prefix := p.Re.ReplaceAllString(match, p.Keep)
			if strings.HasPrefix(match, prefix) {
				val := match[len(prefix):]
				if strings.HasPrefix(val, marker) && strings.TrimLeft(val[len(marker):], ".:]>") == "" {
					return match
				}
			}
			return prefix + marker
		})
	}
	return redacted
}
