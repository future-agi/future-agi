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

func TestProviderErrorExcerptsRedactOrgKeysAcrossBoundary(t *testing.T) {
	orgKey := "customorgkey9f8e7d6c5b4a3210"
	keyPrefix := orgKey[:12]
	shapedKey := "sk-proj-9f8e7d6c5b4a32109f8e7d6c"
	shapedPrefix := shapedKey[:12]

	cases := []struct {
		name string
		call func(t *testing.T, baseURL string) error
	}{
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
