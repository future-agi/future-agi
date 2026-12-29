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

// A secret keeps its value as supplied, and its JSON-escaped spelling as
// encoding/json works it out, which is empty when it is the value itself.
func TestNamedSecretEscapedSpelling(t *testing.T) {
	for value, want := range map[string]string{
		"plain-value-without-escapes": "",
		"value&with-ampersand":        `value\` + "u0026with-ampersand",
		`value"with\quotes`:           `value\"with\\quotes`,
	} {
		if got := newNamedSecret(value); got.raw != value || got.escaped != want {
			t.Errorf("newNamedSecret(%q) = %q %q, want %q %q", value, got.raw, got.escaped, value, want)
		}
	}
}

// A provider credential recorded for a request with AddLogSecrets, and never
// registered, counts for that request only: as supplied or JSON-escaped, and
// not when the body quotes only part of it, nothing of it, or is empty. A
// credential registered with AddConfigSecrets counts for every request. A
// recorded value shorter than minSecretLen once trimmed never counts, however
// long it is with its surrounding spaces.
func TestRequestContextContainsSecret(t *testing.T) {
	registered := "contains-secret-registered&fixture-" + strings.Repeat("3", 16)
	AddConfigSecrets(registered)
	orgKey := "contains-secret-org-key&fixture-" + strings.Repeat("4", 16)
	// encoding/json writes '&' as a backslash, then u0026.
	escaped := strings.ReplaceAll(orgKey, "&", `\`+"u0026")
	// Eleven bytes as recorded, seven once trimmed.
	const padded = "  abc1234  "

	rc := AcquireRequestContext()
	defer rc.Release()
	rc.AddLogSecrets(orgKey, padded)
	other := AcquireRequestContext()
	defer other.Release()

	for _, tc := range []struct {
		name string
		rc   *RequestContext
		body []byte
		want bool
	}{
		{"org key as supplied", rc, []byte(`{"error":{"message":"key ` + orgKey + ` was refused"}}`), true},
		{"org key JSON-escaped", rc, []byte(`{"error":{"message":"key ` + escaped + ` was refused"}}`), true},
		{"part of the org key", rc, []byte(`{"error":{"message":"key ` + orgKey[:len(orgKey)-1] + `"}}`), false},
		{"none of it", rc, []byte(`{"error":{"message":"key was refused"}}`), false},
		{"empty", rc, nil, false},
		{"registered value", rc, []byte(`{"error":{"message":"key ` + registered + ` was refused"}}`), true},
		{"org key on another request", other, []byte(`{"error":{"message":"key ` + orgKey + ` was refused"}}`), false},
		{"registered value on another request", other, []byte(`{"error":{"message":"key ` + registered + ` was refused"}}`), true},
		{"value short once trimmed", rc, []byte(`{"error":{"message":"key abc1234 was refused"}}`), false},
		{"value short once trimmed, with its spaces", rc, []byte(`{"error":{"message":"key ` + padded + ` was refused"}}`), false},
	} {
		if got := tc.rc.ContainsSecret(tc.body); got != tc.want {
			t.Errorf("%s: ContainsSecret = %v, want %v", tc.name, got, tc.want)
		}
	}
}


func TestContainsSecretMatchesEscapedSlashAndUnicodeEscapes(t *testing.T) {
	slashSecret := "secret/with/slash-token-998877"
	nonASCIISecret := "secret-café-token-998877"
	AddConfigSecrets(slashSecret)

	rc := AcquireRequestContext()
	defer rc.Release()
	rc.AddLogSecrets(nonASCIISecret)

	bodyEscapedSlash := []byte(`{"error":{"message":"rejected secret\/with\/slash-token-998877"}}`)
	if !ContainsRegisteredValue(bodyEscapedSlash) {
		t.Fatal("expected ContainsRegisteredValue to match JSON-escaped '/' spelling")
	}
	if !rc.ContainsSecret(bodyEscapedSlash) {
		t.Fatal("expected ContainsSecret to match JSON-escaped '/' spelling")
	}

	bodyUnicodeLower := []byte(`{"error":{"message":"rejected secret-caf\u00e9-token-998877"}}`)
	if !rc.ContainsSecret(bodyUnicodeLower) {
		t.Fatal("expected ContainsSecret to match lowercase \\uXXXX non-ASCII spelling")
	}

	bodyUnicodeUpper := []byte(`{"error":{"message":"rejected secret-caf\u00E9-token-998877"}}`)
	if !rc.ContainsSecret(bodyUnicodeUpper) {
		t.Fatal("expected ContainsSecret to match uppercase \\uXXXX non-ASCII spelling")
	}
}
