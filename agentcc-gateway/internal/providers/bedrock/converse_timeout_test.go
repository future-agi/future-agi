package bedrock

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

type timeoutReadCloser struct{}

func (timeoutReadCloser) Read([]byte) (int, error) { return 0, os.ErrDeadlineExceeded }
func (timeoutReadCloser) Close() error             { return nil }

func newConverseTestProvider(t *testing.T, baseURL string, timeout time.Duration, rt http.RoundTripper) *Provider {
	t.Helper()
	p, err := New("bedrock-converse-timeout", config.ProviderConfig{
		BaseURL:            baseURL,
		AWSRegion:          "us-east-1",
		AWSAccessKeyID:     "test-access-key",
		AWSSecretAccessKey: "test-secret-key",
		Timeout:            timeout,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	if rt != nil {
		p.httpClient = &http.Client{Transport: rt, Timeout: timeout}
	}
	return p
}

func converseTestReq() *models.ChatCompletionRequest {
	return &models.ChatCompletionRequest{
		Model: "amazon.nova-pro-v1:0",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"hello"`)},
		},
	}
}

func TestConverseClientTimeoutReturns504AndCancelIsNot504(t *testing.T) {
	slow := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		select {
		case <-time.After(2 * time.Second):
		case <-r.Context().Done():
		}
	}))
	defer slow.Close()

	t.Run("non-stream http.Client.Timeout returns 504", func(t *testing.T) {
		p := newConverseTestProvider(t, slow.URL, 40*time.Millisecond, nil)
		_, err := p.chatCompletionConverse(context.Background(), converseTestReq())
		var apiErr *models.APIError
		if !errors.As(err, &apiErr) || apiErr.Status != http.StatusGatewayTimeout {
			t.Fatalf("err = %v, want HTTP 504 APIError", err)
		}
	})

	t.Run("non-stream context.Canceled does not return 504", func(t *testing.T) {
		p := newConverseTestProvider(t, slow.URL, 5*time.Second, nil)
		ctx, cancel := context.WithCancel(context.Background())
		cancel()
		_, err := p.chatCompletionConverse(ctx, converseTestReq())
		var apiErr *models.APIError
		if !errors.As(err, &apiErr) || apiErr.Status == http.StatusGatewayTimeout {
			t.Fatalf("err = %v, want non-504 APIError on context.Canceled", err)
		}
	})

	t.Run("stream http.Client.Timeout on connect returns 504", func(t *testing.T) {
		p := newConverseTestProvider(t, slow.URL, 40*time.Millisecond, nil)
		_, errs := p.streamChatCompletionConverse(context.Background(), converseTestReq())
		err := <-errs
		var apiErr *models.APIError
		if !errors.As(err, &apiErr) || apiErr.Status != http.StatusGatewayTimeout {
			t.Fatalf("err = %v, want HTTP 504 APIError", err)
		}
	})

	t.Run("stream context.Canceled on connect does not return 504", func(t *testing.T) {
		p := newConverseTestProvider(t, slow.URL, 5*time.Second, nil)
		ctx, cancel := context.WithCancel(context.Background())
		cancel()
		_, errs := p.streamChatCompletionConverse(ctx, converseTestReq())
		if err := <-errs; err != nil {
			var apiErr *models.APIError
			if errors.As(err, &apiErr) && apiErr.Status == http.StatusGatewayTimeout {
				t.Fatalf("err = %v, want non-504 on context.Canceled", err)
			}
		}
	})

	t.Run("stream read timeout returns 504 via common.ReadError", func(t *testing.T) {
		rt := roundTripFunc(func(*http.Request) (*http.Response, error) {
			return &http.Response{
				StatusCode: http.StatusOK,
				Header:     make(http.Header),
				Body:       io.NopCloser(timeoutReadCloser{}),
			}, nil
		})
		p := newConverseTestProvider(t, "http://example.invalid", 5*time.Second, rt)
		_, errs := p.streamChatCompletionConverse(context.Background(), converseTestReq())
		err := <-errs
		var apiErr *models.APIError
		if !errors.As(err, &apiErr) || apiErr.Status != http.StatusGatewayTimeout {
			t.Fatalf("err = %v, want HTTP 504 APIError on stream read timeout", err)
		}
	})
}
