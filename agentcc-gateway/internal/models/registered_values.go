package models

import (
	"bytes"
	"encoding/json"
	"strings"
)

// ContainsRegisteredValue reports whether body holds a credential registered
// with AddConfigSecrets, either as supplied or as encoding/json writes it
// inside a string. Both spellings are the ones worked out at registration. A
// handler that relays an upstream's error body as it came uses it to answer
// with a fixed error instead when the body quotes one.
func ContainsRegisteredValue(body []byte) bool {
	if len(body) == 0 {
		return false
	}
	for _, secret := range registeredSecrets() {
		if secret.quotedIn(body) {
			return true
		}
	}
	return false
}

// quotedIn reports whether body holds the secret as supplied or, when that
// spelling differs, as encoding/json writes it inside a string.
func (s namedSecret) quotedIn(body []byte) bool {
	return bytes.Contains(body, []byte(s.raw)) || (s.escaped != "" && bytes.Contains(body, []byte(s.escaped)))
}

// ContainsSecret reports whether body holds a credential registered with
// AddConfigSecrets, or one of the provider credentials recorded for this
// request with AddLogSecrets, such as an org's own provider key. Each is
// matched as supplied or as encoding/json writes it inside a string, and only
// when it is at least minSecretLen bytes long once trimmed. A handler that
// relays an upstream's error body as it came answers with a fixed error
// instead when the body quotes one.
func (rc *RequestContext) ContainsSecret(body []byte) bool {
	if len(body) == 0 {
		return false
	}
	if ContainsRegisteredValue(body) {
		return true
	}
	for _, secret := range rc.secretsForLog() {
		if secret = strings.TrimSpace(secret); len(secret) < minSecretLen {
			continue
		}
		if containsSpelling(body, secret) {
			return true
		}
	}
	return false
}

// containsSpelling reports whether body holds value as supplied or as
// encoding/json writes it inside a string.
func containsSpelling(body []byte, value string) bool {
	if bytes.Contains(body, []byte(value)) {
		return true
	}
	escaped := jsonEscapedSpelling(value)
	return escaped != "" && bytes.Contains(body, []byte(escaped))
}

// jsonEscapedSpelling is value as encoding/json writes it inside a string, or
// "" when that spelling is value itself.
func jsonEscapedSpelling(value string) string {
	encoded, err := json.Marshal(value)
	if err != nil || len(encoded) < 2 {
		return ""
	}
	if escaped := string(encoded[1 : len(encoded)-1]); escaped != value {
		return escaped
	}
	return ""
}
