package models

import (
	"encoding/json"
	"slices"
	"strings"
	"testing"
)

// An error's metadata reaches the client as JSON, and a provider's text in it
// (its message, type and code, or its error detail relayed whole) can quote a
// value registered with AddConfigSecrets. Every string the client would read
// in it, however deep, loses that value, as it loses URL credentials, and
// keeps the rest of its text.

// metadataRegisteredValue is registered by the test in this file only, and
// forgotten again when it ends.
const metadataRegisteredValue = "metadataregistered7a6b5c4d3e2f"

// registerForTest registers value with AddConfigSecrets for the rest of the
// test, and removes it, and nothing else, from the registered values when the
// test ends, so that no other test sees it.
func registerForTest(t *testing.T, value string) {
	t.Helper()
	AddConfigSecrets(value)
	t.Cleanup(func() {
		configSecretsMu.Lock()
		defer configSecretsMu.Unlock()
		list := slices.DeleteFunc(slices.Clone(registeredSecrets()), func(s namedSecret) bool { return s.raw == value })
		configSecrets.Store(&list)
	})
}

// Metadata holding a registered value in a nested map, a slice of maps, a
// map[string]string, a []string, a []byte and a plain string: the JSON a
// client reads holds the value nowhere, and the text around it is kept.
func TestRedactErrorMetadataOmitsRegisteredValue(t *testing.T) {
	registerForTest(t, metadataRegisteredValue)
	quoted := "upstream detail for " + metadataRegisteredValue
	for _, tc := range []struct {
		name     string
		metadata any
	}{
		{"nested map", map[string]any{"provider": "fixture", "detail": map[string]any{"provider_message": quoted}}},
		{"slice of maps", map[string]any{"errors": []any{map[string]any{"reason": quoted}}}},
		{"map of strings", map[string]any{"labels": map[string]string{"note": quoted}}},
		{"slice of strings", map[string]any{"notes": []string{quoted}}},
		{"byte slice", map[string]any{"blob": []byte(quoted)}},
		{"plain string", quoted},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := RedactErrorMetadata(tc.metadata)
			encoded, err := json.Marshal(got)
			if err != nil {
				t.Fatalf("encoding the redacted metadata: %v", err)
			}
			var text strings.Builder
			text.Write(encoded)
			if b, ok := lookupBytes(got); ok {
				text.Write(b)
			}
			if strings.Contains(text.String(), metadataRegisteredValue) {
				t.Errorf("the metadata holds the registered value: %s", text.String())
			}
			if !strings.Contains(text.String(), "upstream detail for ") {
				t.Errorf("the metadata lost the text around the value: %s", text.String())
			}
		})
	}
}

// lookupBytes is the byte slice under "blob" in metadata, which JSON writes as
// base64, so that its text can be read as a client that decodes it reads it.
func lookupBytes(metadata any) ([]byte, bool) {
	m, ok := metadata.(map[string]any)
	if !ok {
		return nil, false
	}
	b, ok := m["blob"].([]byte)
	return b, ok
}
