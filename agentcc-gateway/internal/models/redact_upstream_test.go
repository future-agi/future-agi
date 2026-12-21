package models

import (
	"context"
	"errors"
	"fmt"
	"net"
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

func collectErrorChainTexts(err error) []string {
	var texts []string
	var walk func(error)
	walk = func(e error) {
		if e == nil {
			return
		}
		texts = append(texts, e.Error())
		if multi, ok := e.(interface{ Unwrap() []error }); ok {
			for _, child := range multi.Unwrap() {
				walk(child)
			}
			return
		}
		walk(errors.Unwrap(e))
	}
	walk(err)
	return texts
}

// RedactURLError redacts credentials, parse error values and nested URLs in
// the unwrapped cause chain as well as the outer error text, while preserving
// errors.Is checks and hiding raw nested *url.Error values from errors.As.
func TestRedactURLErrorRedactsCauseText(t *testing.T) {
	outerPass := "outer-url-password-" + strings.Repeat("1", 12)
	causePass := "cause-url-password-" + strings.Repeat("2", 12)
	causeKey := "cause-url-query-key-" + strings.Repeat("3", 12)
	secrets := []string{outerPass, causePass, causeKey}

	assertNoSecrets := func(t *testing.T, err error) {
		t.Helper()
		texts := collectErrorChainTexts(err)
		if len(texts) < 2 {
			t.Fatalf("expected at least outer and cause error texts, got %d", len(texts))
		}
		for i, text := range texts {
			for _, secret := range secrets {
				if strings.Contains(text, secret) {
					t.Errorf("error chain level %d kept a credential: %q", i, strings.ReplaceAll(text, secret, "<secret>"))
				}
			}
		}
	}

	t.Run("URL credentials in direct cause", func(t *testing.T) {
		raw := &url.Error{
			Op:  "Post",
			URL: "https://user:" + outerPass + "@host.example.test/v1",
			Err: errors.New("proxyconnect tcp: http://proxyuser:" + causePass + "@proxy.example.test:8080/?api_key=" + causeKey),
		}
		err := RedactURLError(raw)
		assertNoSecrets(t, err)
		if got := errors.Unwrap(err).Error(); !strings.Contains(got, "proxy.example.test:8080") {
			t.Errorf("unwrapped cause lost proxy host: %q", got)
		}
	})

	t.Run("wrapped cause preserves errors.Is and redacts every unwrap level", func(t *testing.T) {
		inner := fmt.Errorf(
			"redirect to https://redir:%s@next.example.test/v2?token=%s: %w",
			causePass,
			causeKey,
			context.DeadlineExceeded,
		)
		raw := &url.Error{
			Op:  "Get",
			URL: "https://user:" + outerPass + "@host.example.test/v1",
			Err: inner,
		}
		err := RedactURLError(raw)
		assertNoSecrets(t, err)
		if got := errors.Unwrap(err).Error(); !strings.Contains(got, "next.example.test/v2") {
			t.Errorf("unwrapped cause lost redirect host and path: %q", got)
		}
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Error("errors.Is no longer finds context.DeadlineExceeded")
		}
		if errors.Is(err, context.Canceled) {
			t.Error("errors.Is matched unrelated context.Canceled")
		}
	})

	t.Run("nested url.Error cause redacts text and hides raw url.Error", func(t *testing.T) {
		nested := &url.Error{
			Op:  "Get",
			URL: "https://nested:" + causePass + "@nested.example.test/p?key=" + causeKey,
			Err: context.Canceled,
		}
		raw := &url.Error{
			Op:  "Post",
			URL: "https://user:" + outerPass + "@host.example.test/v1",
			Err: nested,
		}
		err := RedactURLError(raw)
		assertNoSecrets(t, err)
		if !errors.Is(err, context.Canceled) {
			t.Error("errors.Is no longer finds context.Canceled through nested url.Error")
		}
		var leaked *url.Error
		if errors.As(err, &leaked) {
			t.Error("errors.As exposed raw nested *url.Error")
		}
	})

	t.Run("parse error cause omits quoted port value", func(t *testing.T) {
		raw := &url.Error{
			Op:  "parse",
			URL: "http://user:" + causePass + "/rest@host.example.test/v1",
			Err: errors.New("invalid port \":" + causePass + "\" after host"),
		}
		err := RedactURLError(raw)
		assertNoSecrets(t, err)
		if got := errors.Unwrap(err).Error(); !strings.Contains(got, "invalid port (value not shown) after host") && !strings.Contains(got, `invalid port ":REDACTED" after host`) {
			t.Errorf("unwrapped parse cause = %q", strings.ReplaceAll(got, causePass, "<secret>"))
		}
	})

	t.Run("multi-unwrap cause redacts every joined child", func(t *testing.T) {
		joined := errors.Join(
			errors.New("dial https://u:"+causePass+"@a.example.test/?key="+causeKey),
			context.DeadlineExceeded,
		)
		raw := &url.Error{
			Op:  "Post",
			URL: "https://user:" + outerPass + "@host.example.test/v1",
			Err: joined,
		}
		err := RedactURLError(raw)
		assertNoSecrets(t, err)
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Error("errors.Is no longer finds joined context.DeadlineExceeded")
		}
	})
}

// When a *url.Error has ambiguous userinfo that url.Parse took for host or
// port, the unwrapped network error names that fragment outside any URL;
// RedactURLError removes it from every level of the cause chain while
// preserving net.Error timeout checks.
func TestRedactURLErrorRedactsMisreadUserinfoInCause(t *testing.T) {
	const (
		digits   = "739182645074"
		hostFrag = "ambigHostQ7m2x9k4"
		second   = "ambigSecondR8n3y1j5"
	)

	cases := []struct {
		name        string
		raw         *url.Error
		fragments   []string
		wantTimeout bool
	}{
		{
			name: "misread port in net.OpError",
			raw: &url.Error{
				Op:  "Post",
				URL: "http://agent:" + digits + "/" + second + "@helper.example.test/a2a",
				Err: &net.OpError{
					Op:  "dial",
					Net: "tcp",
					Err: &net.AddrError{Err: "invalid port", Addr: digits},
				},
			},
			fragments: []string{digits, second},
		},
		{
			name: "misread host in timeout net.DNSError",
			raw: &url.Error{
				Op:  "Post",
				URL: "http://" + hostFrag + "?" + second + "@helper.example.test/a2a",
				Err: &net.OpError{
					Op:  "dial",
					Net: "tcp",
					Err: &net.DNSError{Err: "no such host", Name: hostFrag, IsTimeout: true},
				},
			},
			fragments:   []string{hostFrag, second},
			wantTimeout: true,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			err := RedactURLError(tc.raw)
			texts := collectErrorChainTexts(err)
			if len(texts) < 3 {
				t.Fatalf("expected outer, OpError, and inner error texts, got %d", len(texts))
			}
			for i, text := range texts {
				for _, frag := range tc.fragments {
					if strings.Contains(text, frag) {
						t.Errorf("error chain level %d kept misread userinfo: %q", i, strings.ReplaceAll(text, frag, "<userinfo>"))
					}
				}
			}
			var opErr *net.OpError
			if errors.As(err, &opErr) {
				t.Error("errors.As exposed raw *net.OpError")
			}
			var netErr net.Error
			gotTimeout := errors.As(err, &netErr) && netErr.Timeout()
			if gotTimeout != tc.wantTimeout {
				t.Errorf("net.Error Timeout() = %v, want %v", gotTimeout, tc.wantTimeout)
			}
			if tc.wantTimeout {
				for _, frag := range tc.fragments {
					if strings.Contains(netErr.Error(), frag) {
						t.Errorf("net.Error text kept misread userinfo: %q", strings.ReplaceAll(netErr.Error(), frag, "<userinfo>"))
					}
				}
			}
		})
	}
}

func TestRedactURLErrorHandlesNilURLCause(t *testing.T) {
	const pass = "nil-cause-secret-password"
	raw := &url.Error{
		Op:  "Get",
		URL: "https://user:" + pass + "@host.example.test/x",
		Err: nil,
	}
	err := RedactURLError(raw)
	if err == nil {
		t.Fatal("RedactURLError returned nil for non-nil *url.Error")
	}
	if strings.Contains(err.Error(), pass) {
		t.Error("Error() kept the URL password")
	}
	if errors.Unwrap(err) != nil {
		t.Errorf("errors.Unwrap = %v, want nil", errors.Unwrap(err))
	}
}
