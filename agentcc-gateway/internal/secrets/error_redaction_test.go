package secrets

import (
	"io"
	"net/http"
	"strings"
	"testing"
)

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(req *http.Request) (*http.Response, error) {
	return f(req)
}

func errorBodyClient(status int, body string) *http.Client {
	return &http.Client{
		Transport: roundTripFunc(func(_ *http.Request) (*http.Response, error) {
			return &http.Response{
				StatusCode: status,
				Body:       io.NopCloser(strings.NewReader(body)),
				Header:     make(http.Header),
			}, nil
		}),
	}
}

func TestSecretManagerErrorBodiesAreRedacted(t *testing.T) {
	const marker = "sk-test-secret-0123456789abcdef"
	const body = `{"error":"denied for ` + marker + `"}`

	cases := []struct {
		name string
		call func() error
	}{
		{
			name: "aws",
			call: func() error {
				b := &AWSBackend{
					region:          "us-east-1",
					accessKeyID:     "AKIAIOSFODNN7EXAMPLE",
					secretAccessKey: "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
					client:          errorBodyClient(http.StatusForbidden, body),
				}
				_, err := b.Resolve("aws-sm://my-secret")
				return err
			},
		},
		{
			name: "azure",
			call: func() error {
				b := &AzureBackend{
					defaultVaultURL: "https://example.vault.azure.net",
					token:           "tok",
					client:          errorBodyClient(http.StatusForbidden, body),
				}
				_, err := b.Resolve("azure-kv://my-secret")
				return err
			},
		},
		{
			name: "gcp",
			call: func() error {
				b := &GCPBackend{
					project: "proj-1",
					token:   "tok",
					client:  errorBodyClient(http.StatusForbidden, body),
				}
				_, err := b.Resolve("gcp-sm://my-secret")
				return err
			},
		},
		{
			name: "vault",
			call: func() error {
				b := &VaultBackend{
					address: "https://vault.example.invalid",
					token:   "tok",
					client:  errorBodyClient(http.StatusForbidden, body),
				}
				_, err := b.Resolve("vault://secret/data/app")
				return err
			},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			err := tc.call()
			if err == nil {
				t.Fatal("expected error, got nil")
			}
			msg := err.Error()
			if strings.Contains(msg, marker) {
				t.Fatalf("error leaked credential: %s", msg)
			}
			if !strings.Contains(msg, "REDACTED") {
				t.Fatalf("expected REDACTED in error: %s", msg)
			}
		})
	}
}
