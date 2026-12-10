package models

import (
	"strings"
	"testing"
)

// A body holds a registered credential when it quotes it as supplied or as
// encoding/json writes it inside a string, and not when it quotes only part
// of it, nothing of it, or is empty.
func TestContainsRegisteredValue(t *testing.T) {
	value := "registered-value-probe&fixture-" + strings.Repeat("2", 16)
	AddConfigSecrets(value)
	// encoding/json writes '&' as a backslash, then u0026.
	escaped := strings.ReplaceAll(value, "&", `\`+"u0026")

	for _, tc := range []struct {
		name string
		body []byte
		want bool
	}{
		{"as supplied", []byte(`{"error":{"message":"key ` + value + ` was refused"}}`), true},
		{"JSON-escaped", []byte(`{"error":{"message":"key ` + escaped + ` was refused"}}`), true},
		{"part of it", []byte(`{"error":{"message":"key ` + value[:len(value)-1] + `"}}`), false},
		{"none of it", []byte(`{"error":{"message":"key was refused"}}`), false},
		{"empty", nil, false},
	} {
		if got := ContainsRegisteredValue(tc.body); got != tc.want {
			t.Errorf("%s: ContainsRegisteredValue = %v, want %v", tc.name, got, tc.want)
		}
	}
}

// The JSON-escaped spelling is worked out by encoding/json, and is empty when
// it is the value itself.
func TestJSONEscapedSpelling(t *testing.T) {
	for value, want := range map[string]string{
		"plain-value-without-escapes": "",
		"value&with-ampersand":        `value\` + "u0026with-ampersand",
		`value"with\quotes`:           `value\"with\\quotes`,
	} {
		if got := jsonEscapedSpelling(value); got != want {
			t.Errorf("jsonEscapedSpelling(%q) = %q, want %q", value, got, want)
		}
	}
}
