package models

import (
	"bytes"
	"encoding/json"
)

// ContainsRegisteredValue reports whether body holds a credential registered
// with AddConfigSecrets, either as supplied or as encoding/json writes it
// inside a string. A handler that relays an upstream's error body as it came
// uses it to answer with a fixed error instead when the body quotes one.
func ContainsRegisteredValue(body []byte) bool {
	if len(body) == 0 {
		return false
	}
	for _, secret := range registeredSecrets() {
		if bytes.Contains(body, []byte(secret.raw)) {
			return true
		}
		if escaped := jsonEscapedSpelling(secret.raw); escaped != "" && bytes.Contains(body, []byte(escaped)) {
			return true
		}
	}
	return false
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
