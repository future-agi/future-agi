package providers

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/azure"
	"github.com/futureagi/agentcc-gateway/internal/providers/bedrock"
	"github.com/futureagi/agentcc-gateway/internal/providers/cohere"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
	"github.com/futureagi/agentcc-gateway/internal/providers/deepgram"
	"github.com/futureagi/agentcc-gateway/internal/providers/gemini"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
)

func boundaryErrorBody(secret string) []byte {
	prefixLen := 12
	return []byte(strings.Repeat("x", common.DefaultErrorExcerptLength-prefixLen-1) + " " + secret + " tail")
}

func newBoundaryErrorServer(t *testing.T, body []byte) *httptest.Server {
	t.Helper()
	return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/plain")
		w.WriteHeader(http.StatusBadGateway)
		_, _ = w.Write(body)
	}))
}

func sampleChatRequest(model string) *models.ChatCompletionRequest {
	return &models.ChatCompletionRequest{
		Model: model,
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"hello"`)},
		},
	}
}

// providerErrorCase calls one adapter, configured with a given key, against
// an upstream at baseURL.
type providerErrorCase struct {
	name string
	call func(t *testing.T, baseURL string) error
}

// providerErrorCases is one case per adapter, each configured with orgKey as
// its own key (bedrock: as the AWS secret access key).
func providerErrorCases(orgKey string) []providerErrorCase {
	return []providerErrorCase{
		{
			name: "anthropic",
			call: func(t *testing.T, baseURL string) error {
				p, err := anthropic.New("anthropic-org", config.ProviderConfig{
					APIKey:  orgKey,
					BaseURL: baseURL,
				})
				if err != nil {
					t.Fatalf("anthropic.New: %v", err)
				}
				_, err = p.ChatCompletion(context.Background(), sampleChatRequest("claude-3-5-sonnet-20241022"))
				return err
			},
		},
		{
			name: "azure",
			call: func(t *testing.T, baseURL string) error {
				p, err := azure.New("azure-org", config.ProviderConfig{
					APIKey:  orgKey,
					BaseURL: baseURL,
				})
				if err != nil {
					t.Fatalf("azure.New: %v", err)
				}
				_, err = p.ChatCompletion(context.Background(), sampleChatRequest("gpt-4o"))
				return err
			},
		},
		{
			name: "bedrock",
			call: func(t *testing.T, baseURL string) error {
				p, err := bedrock.New("bedrock-org", config.ProviderConfig{
					AWSAccessKeyID:     "CUSTOMAWSACCESS12345",
					AWSSecretAccessKey: orgKey,
					AWSRegion:          "us-east-1",
					BaseURL:            baseURL,
				})
				if err != nil {
					t.Fatalf("bedrock.New: %v", err)
				}
				_, err = p.ChatCompletion(context.Background(), sampleChatRequest("anthropic.claude-3-5-sonnet-20241022-v2:0"))
				return err
			},
		},
		{
			name: "cohere",
			call: func(t *testing.T, baseURL string) error {
				p, err := cohere.New("cohere-org", config.ProviderConfig{
					APIKey:  orgKey,
					BaseURL: baseURL,
				})
				if err != nil {
					t.Fatalf("cohere.New: %v", err)
				}
				_, err = p.ChatCompletion(context.Background(), sampleChatRequest("command-r-plus"))
				return err
			},
		},
		{
			name: "deepgram",
			call: func(t *testing.T, baseURL string) error {
				p, err := deepgram.New("deepgram-org", config.ProviderConfig{
					APIKey:  orgKey,
					BaseURL: baseURL,
				})
				if err != nil {
					t.Fatalf("deepgram.New: %v", err)
				}
				_, err = p.CreateTranscription(context.Background(), &models.TranscriptionRequest{
					Model:    "nova-2",
					FileData: []byte("fake-audio"),
					FileName: "clip.wav",
				})
				return err
			},
		},
		{
			name: "gemini",
			call: func(t *testing.T, baseURL string) error {
				p, err := gemini.New("gemini-org", config.ProviderConfig{
					APIKey:  orgKey,
					BaseURL: baseURL,
				})
				if err != nil {
					t.Fatalf("gemini.New: %v", err)
				}
				_, err = p.ChatCompletion(context.Background(), sampleChatRequest("gemini-2.0-flash"))
				return err
			},
		},
		{
			name: "openai",
			call: func(t *testing.T, baseURL string) error {
				p, err := openai.New("openai-org", config.ProviderConfig{
					APIKey:  orgKey,
					BaseURL: baseURL,
				})
				if err != nil {
					t.Fatalf("openai.New: %v", err)
				}
				_, err = p.ChatCompletion(context.Background(), sampleChatRequest("gpt-4o"))
				return err
			},
		},
	}
}

func TestProviderErrorExcerptsRedactOrgKeysAcrossBoundary(t *testing.T) {
	orgKey := "customorgkey9f8e7d6c5b4a3210"
	keyPrefix := orgKey[:12]
	shapedKey := "sk-proj-9f8e7d6c5b4a32109f8e7d6c"
	shapedPrefix := shapedKey[:12]

	cases := providerErrorCases(orgKey)

	for _, tc := range cases {
		t.Run(tc.name+"/unshaped-org-key", func(t *testing.T) {
			srv := newBoundaryErrorServer(t, boundaryErrorBody(orgKey))
			defer srv.Close()

			err := tc.call(t, srv.URL)
			if err == nil {
				t.Fatal("expected error from upstream 502")
			}
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) {
				t.Fatalf("expected *models.APIError, got %T: %v", err, err)
			}
			if strings.Contains(apiErr.Message, keyPrefix) || strings.Contains(apiErr.Message, orgKey) {
				t.Fatalf("provider %s left org key prefix in error message: %q", tc.name, apiErr.Message)
			}
			if !strings.Contains(apiErr.Message, "REDACTED") && !strings.Contains(apiErr.Message, "details are not shown") {
				t.Fatalf("provider %s missing redacted/withheld marker in error message: %q", tc.name, apiErr.Message)
			}
		})

		t.Run(tc.name+"/shaped-key", func(t *testing.T) {
			srv := newBoundaryErrorServer(t, boundaryErrorBody(shapedKey))
			defer srv.Close()

			err := tc.call(t, srv.URL)
			if err == nil {
				t.Fatal("expected error from upstream 502")
			}
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) {
				t.Fatalf("expected *models.APIError, got %T: %v", err, err)
			}
			if strings.Contains(apiErr.Message, shapedPrefix) || strings.Contains(apiErr.Message, shapedKey) {
				t.Fatalf("provider %s left shaped key prefix in error message: %q", tc.name, apiErr.Message)
			}
			if !strings.Contains(apiErr.Message, "REDACTED") {
				t.Fatalf("provider %s missing redacted marker in error message: %q", tc.name, apiErr.Message)
			}
		})
	}
}

// jsonErrorBody is an error body in the shape the named adapter's JSON branch
// parses, with secret quoted back in the message the way an upstream echoes a
// bad key. The message is "Invalid key <secret>": no "key:" or "key=", no
// bearer scheme and no URL, so no credential pattern matches it and only the
// exact removal of the provider's own key can take the secret out.
func jsonErrorBody(provider, secret string) []byte {
	message := "Invalid key " + secret
	switch provider {
	case "gemini":
		return []byte(`{"error":{"code":401,"message":"` + message + `","status":"UNAUTHENTICATED"}}`)
	case "bedrock":
		return []byte(`{"message":"` + message + `","type":"UnrecognizedClientException"}`)
	case "cohere":
		return []byte(`{"message":"` + message + `"}`)
	case "deepgram":
		return []byte(`{"err_code":"INVALID_AUTH","err_msg":"` + message + `","request_id":"req-1"}`)
	default: // anthropic, azure, openai
		return []byte(`{"error":{"message":"` + message + `","type":"invalid_request_error"}}`)
	}
}

func newJSONErrorServer(t *testing.T, status int, body []byte) *httptest.Server {
	t.Helper()
	return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(status)
		_, _ = w.Write(body)
	}))
}

// assertJSONErrorRedacted checks that err came from the adapter's JSON error
// branch, not the raw-body fallback, and that none of its text keeps any of
// secrets, whole or by its first 12 characters.
func assertJSONErrorRedacted(t *testing.T, provider string, err error, secrets ...string) {
	t.Helper()
	if err == nil {
		t.Fatalf("provider %s: expected an error from the upstream refusal", provider)
	}
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) {
		t.Fatalf("provider %s: expected *models.APIError, got %T: %v", provider, err, err)
	}
	// Every raw-body fallback reads "... error (HTTP <status>): <excerpt>";
	// the JSON branch keeps only the parsed message.
	if strings.Contains(apiErr.Message, "(HTTP ") {
		t.Fatalf("provider %s: error came from the raw-body fallback, not the JSON branch: %q", provider, apiErr.Message)
	}
	if !strings.Contains(apiErr.Message, "Invalid key") || !strings.Contains(apiErr.Message, "REDACTED") {
		t.Fatalf("provider %s: expected the parsed message with the key redacted, got %q", provider, apiErr.Message)
	}
	fields := map[string]string{
		"Error()": err.Error(),
		"Message": apiErr.Message,
		"Type":    apiErr.Type,
		"Code":    apiErr.Code,
	}
	if apiErr.Param != nil {
		fields["Param"] = *apiErr.Param
	}
	for _, secret := range secrets {
		prefix := secret[:12]
		for field, text := range fields {
			if strings.Contains(text, secret) || strings.Contains(text, prefix) {
				t.Fatalf("provider %s left key prefix %q in %s: %q", provider, prefix, field, text)
			}
		}
	}
}

func TestProviderJSONErrorMessagesRedactOrgKey(t *testing.T) {
	orgKey := "customorgkey9f8e7d6c5b4a3210"

	// The key must have no shape the credential patterns know, or the
	// pattern pass would hide a missing exact-key removal.
	if got := privacy.RedactCredentials("Invalid key "+orgKey, common.ProviderRedacted); !strings.Contains(got, orgKey) {
		t.Fatalf("test key matches a credential pattern: %q", got)
	}
	if got := models.RedactSecrets("Invalid key " + orgKey); !strings.Contains(got, orgKey) {
		t.Fatalf("test key is removed without being named: %q", got)
	}

	for _, tc := range providerErrorCases(orgKey) {
		t.Run(tc.name+"/json-message", func(t *testing.T) {
			srv := newJSONErrorServer(t, http.StatusUnauthorized, jsonErrorBody(tc.name, orgKey))
			defer srv.Close()

			assertJSONErrorRedacted(t, tc.name, tc.call(t, srv.URL), orgKey)
		})
	}
}

// TestProviderErrorRemovesKeyBeforeCredentialPatterns uses a key with a byte
// the bearer pattern does not take ("!"), echoed after "Bearer ". Were the
// patterns run first, the bearer pattern would replace the key up to the "!"
// and the exact removal would then no longer find it, leaving its tail. The
// key is removed exactly first, so no part of it is left, in the raw-body
// fallback and in the JSON branch alike.
func TestProviderErrorRemovesKeyBeforeCredentialPatterns(t *testing.T) {
	orgKey := "customorgkey9f8e!7d6c5b4a3210tailpart"
	tail := orgKey[strings.Index(orgKey, "!")+1:]

	// The bearer pattern must stop at the "!", or this key would not tell the
	// two orders apart.
	if got := privacy.RedactCredentials("Bearer "+orgKey, common.ProviderRedacted); !strings.Contains(got, tail) {
		t.Fatalf("bearer pattern takes the whole test key: %q", got)
	}

	for _, tc := range providerErrorCases(orgKey) {
		t.Run(tc.name+"/plain-text", func(t *testing.T) {
			srv := newBoundaryErrorServer(t, []byte("upstream rejected Bearer "+orgKey+" for this request"))
			defer srv.Close()

			err := tc.call(t, srv.URL)
			if err == nil {
				t.Fatal("expected error from upstream 502")
			}
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) {
				t.Fatalf("expected *models.APIError, got %T: %v", err, err)
			}
			for field, text := range map[string]string{"Message": apiErr.Message, "Error()": err.Error()} {
				if strings.Contains(text, tail) {
					t.Fatalf("provider %s left the key's tail in %s: %q", tc.name, field, text)
				}
			}
		})

		t.Run(tc.name+"/json-message", func(t *testing.T) {
			srv := newJSONErrorServer(t, http.StatusUnauthorized, jsonErrorBody(tc.name, "Bearer "+orgKey))
			defer srv.Close()

			assertJSONErrorRedacted(t, tc.name, tc.call(t, srv.URL), tail)
		})
	}
}

// TestOpenAIJSONErrorRedactsSentCredential covers a request that sent a
// credential other than the configured key (one bound to the invocation):
// the key actually sent is removed from the error as well as the configured
// one.
func TestOpenAIJSONErrorRedactsSentCredential(t *testing.T) {
	orgKey := "customorgkey9f8e7d6c5b4a3210"
	sentKey := "customsentkey1a2b3c4d5e6f7890"

	sentAuth := make(chan string, 1)
	body := []byte(`{"error":{"message":"Invalid key ` + sentKey + ` (configured ` + orgKey + `)","type":"invalid_request_error"}}`)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		select {
		case sentAuth <- r.Header.Get("Authorization"):
		default:
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusUnauthorized)
		_, _ = w.Write(body)
	}))
	defer srv.Close()

	p, err := openai.New("openai-org", config.ProviderConfig{
		APIKey:  orgKey,
		BaseURL: srv.URL,
	})
	if err != nil {
		t.Fatalf("openai.New: %v", err)
	}
	ctx := models.WithInclusiveCredential(context.Background(), "openai-org", sentKey)
	_, err = p.ChatCompletion(ctx, sampleChatRequest("gpt-4o"))

	select {
	case auth := <-sentAuth:
		if auth != "Bearer "+sentKey {
			t.Fatal("request did not send the credential bound to the invocation")
		}
	default:
		t.Fatal("upstream was not called")
	}
	assertJSONErrorRedacted(t, "openai", err, sentKey, orgKey)
}
