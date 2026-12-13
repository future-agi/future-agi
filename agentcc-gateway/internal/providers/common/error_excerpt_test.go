package common

import (
	"strings"
	"testing"
)

func TestErrorExcerptRedactsOrgSecretAcrossBoundary(t *testing.T) {
	orgSecret := "customorgkey9f8e7d6c5b4a3210"
	prefix := orgSecret[:12]
	body := []byte(strings.Repeat("x", DefaultErrorExcerptLength-len(prefix)-1) + " " + orgSecret + " trailing")

	got := ErrorExcerpt(body, DefaultErrorExcerptLength, orgSecret)

	if strings.Contains(got, prefix) || strings.Contains(got, orgSecret) {
		t.Fatalf("expected secret and its prefix to be removed before truncation, got %q", got)
	}
	if !strings.Contains(got, "REDACTED") {
		t.Fatalf("expected redacted marker in excerpt, got %q", got)
	}
	if !strings.HasSuffix(got, "...") {
		t.Fatalf("expected truncated excerpt to end with ellipsis, got %q", got)
	}
}

func TestErrorExcerptRedactsRecognizedKeyAcrossBoundaryWithoutExtraSecrets(t *testing.T) {
	shapedKey := "sk-proj-9f8e7d6c5b4a32109f8e7d6c"
	prefix := shapedKey[:12]
	body := []byte(strings.Repeat("a", DefaultErrorExcerptLength-len(prefix)-1) + " " + shapedKey + " end")

	got := ErrorExcerpt(body, DefaultErrorExcerptLength)

	if strings.Contains(got, prefix) || strings.Contains(got, shapedKey) {
		t.Fatalf("expected key-shaped value and its prefix to be removed before truncation, got %q", got)
	}
	if !strings.Contains(got, "REDACTED") {
		t.Fatalf("expected redacted marker in excerpt, got %q", got)
	}
}

func TestErrorExcerptRedactsMultipleSecretsAcrossBoundary(t *testing.T) {
	secretA := "customaccess9f8e7d6c5b4a"
	secretB := "customsecret1a2b3c4d5e6f7g8h"
	prefixB := secretB[:12]
	body := []byte("id=" + secretA + " " + strings.Repeat("z", DefaultErrorExcerptLength-len(prefixB)-len(secretA)-5) + " " + secretB + " tail")

	got := ErrorExcerpt(body, DefaultErrorExcerptLength, secretA, secretB)

	if strings.Contains(got, secretA[:8]) || strings.Contains(got, prefixB) {
		t.Fatalf("expected all secrets and prefixes to be removed before truncation, got %q", got)
	}
	if !strings.Contains(got, "REDACTED") {
		t.Fatalf("expected redacted marker in excerpt, got %q", got)
	}
}

func TestErrorExcerptPreservesPlainBodies(t *testing.T) {
	short := ErrorExcerpt([]byte("plain upstream error"), DefaultErrorExcerptLength)
	if short != "plain upstream error" {
		t.Fatalf("short body = %q, want %q", short, "plain upstream error")
	}

	longBody := strings.Repeat("p", DefaultErrorExcerptLength+40)
	long := ErrorExcerpt([]byte(longBody), DefaultErrorExcerptLength)
	want := strings.Repeat("p", DefaultErrorExcerptLength) + "..."
	if long != want {
		t.Fatalf("long body len = %d, want %d", len(long), len(want))
	}
}
