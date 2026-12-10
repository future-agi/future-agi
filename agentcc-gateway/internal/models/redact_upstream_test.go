package models

import (
	"context"
	"errors"
	"fmt"
	"net/url"
	"strings"
	"testing"
)

// A registered credential that crosses the point where an error body is cut
// is removed whole; no leading part of it is kept.
func TestReadForCallerOmitsCredentialAcrossTheCut(t *testing.T) {
	secret := "upstream-body-credential-" + strings.Repeat("3", 24)
	AddConfigSecrets(secret)
	const keep = 4096

	for _, offset := range []int{keep - 8, keep - len(secret)/2, keep - 1} {
		t.Run(fmt.Sprint(offset), func(t *testing.T) {
			body := strings.Repeat("a", offset) + secret + " trailing text"
			got := ReadForCaller(strings.NewReader(body), keep)
			if len(got) > keep {
				t.Errorf("kept %d bytes, want at most %d", len(got), keep)
			}
			for n := 8; n <= len(secret); n++ {
				if strings.Contains(got, secret[:n]) {
					t.Fatalf("the first %d characters of the credential were kept", n)
				}
			}
			if !strings.HasPrefix(got, strings.Repeat("a", 64)) {
				t.Error("the start of the body was lost")
			}
		})
	}
}

// When redacting a long URL earlier in the body shortens the text, a
// credential cut off where the read stopped still leaves no leading part of
// it in what is kept.
func TestReadForCallerOmitsCredentialAtTheEndOfTheRead(t *testing.T) {
	secret := "upstream-read-end-credential-" + strings.Repeat("8", 24)
	AddConfigSecrets(secret)
	const keep = 4096
	window := keep + readMargin()

	prefix := "provider error for https://h/?q=" + strings.Repeat("v", 4500) + " then "
	// The first 12 characters of the credential are the last ones read.
	filler := strings.Repeat("a", window-12-len(prefix))
	got := ReadForCaller(strings.NewReader(prefix+filler+secret+" trailing text"), keep)
	if len(got) > keep {
		t.Errorf("kept %d bytes, want at most %d", len(got), keep)
	}
	if strings.Contains(got, secret[:8]) {
		t.Error("the start of the credential was kept")
	}
}

// A short body comes back whole, with only the credential removed.
func TestReadForCallerKeepsAShortBody(t *testing.T) {
	secret := "upstream-short-body-credential-" + strings.Repeat("4", 16)
	AddConfigSecrets(secret)
	got := ReadForCaller(strings.NewReader("rejected "+secret+" for this tool"), 4096)
	if got != "rejected REDACTED for this tool" {
		t.Errorf("ReadForCaller = %q", strings.ReplaceAll(got, secret, "<secret>"))
	}
}

func TestReadForCallerPreservesDiagnosticEncoding(t *testing.T) {
	const value = `sample&scope/field`
	const encoded = "sample\\u0026scope/field"
	AddConfigSecrets(value)

	const prefix = `{"path":"parts\/v1%2FInfo","message":"rejected `
	const suffix = `","hint":"check &amp; retry"}`
	body := prefix + value + " or " + encoded + suffix
	want := prefix + redacted + " or " + redacted + suffix
	if got := ReadForCaller(strings.NewReader(body), len(body)); got != want {
		t.Error("expected both registered spellings to be replaced and diagnostic fields to be preserved byte for byte")
	}
}

// A failed request's error keeps its cause for errors.Is, while its text and
// what it unwraps to leave out the credentials in the request URL.
func TestRedactURLErrorOmitsURLCredentials(t *testing.T) {
	password := "request-url-password-" + strings.Repeat("5", 12)
	queryKey := "request-url-query-key-" + strings.Repeat("6", 12)
	raw := &url.Error{Op: "Post", URL: "http://user:" + password + "@host.example.test/x?key=" + queryKey, Err: context.DeadlineExceeded}

	err := RedactURLError(raw)
	for name, text := range map[string]string{"Error()": err.Error(), "unwrapped": errors.Unwrap(err).Error()} {
		if strings.Contains(text, password) || strings.Contains(text, queryKey) {
			t.Errorf("%s kept a URL credential", name)
		}
	}
	if !strings.Contains(err.Error(), "host.example.test/x") {
		t.Errorf("the error lost the URL's host and path: %q", err.Error())
	}
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Error("errors.Is no longer finds the deadline")
	}
	if RedactURLError(nil) != nil {
		t.Error("a nil error did not stay nil")
	}
}
