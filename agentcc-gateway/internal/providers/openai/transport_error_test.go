package openai

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/url"
	"strings"
	"syscall"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

type failingRoundTripper struct {
	err error
}

func (f failingRoundTripper) RoundTrip(req *http.Request) (*http.Response, error) {
	return nil, &url.Error{
		Op:  req.Method,
		URL: req.URL.String(),
		Err: f.err,
	}
}

func TestTransportErrorOmitsConfiguredURL(t *testing.T) {
	const rawURL = "https://acct:token-value@upstream.example.test/v1/path-key-segment?api_key=query-secret"
	p, err := New("openai-test", config.ProviderConfig{
		APIKey:  "sk-test",
		BaseURL: rawURL,
	})
	if err != nil {
		t.Fatalf("New failed: %v", err)
	}
	p.httpClient = &http.Client{
		Transport: failingRoundTripper{err: syscall.ECONNREFUSED},
	}

	_, err = p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model:    "gpt-4o-mini",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
	})
	if err == nil {
		t.Fatal("expected error, got nil")
	}
	msg := err.Error()
	for _, forbidden := range []string{"upstream.example.test", "token-value", "path-key-segment", "query-secret", "https://"} {
		if strings.Contains(msg, forbidden) {
			t.Fatalf("error message included URL component %q: %s", forbidden, msg)
		}
	}
	if !strings.Contains(msg, "connection refused") {
		t.Fatalf("expected classified cause in error message, got: %s", msg)
	}

	readErr := common.ReadError(
		&url.Error{Op: "Get", URL: rawURL, Err: io.ErrUnexpectedEOF},
		http.StatusBadGateway,
		"reading provider response",
	)
	for _, forbidden := range []string{"upstream.example.test", "token-value", "path-key-segment", "query-secret", "https://"} {
		if strings.Contains(readErr.Error(), forbidden) {
			t.Fatalf("ReadError included URL component %q: %s", forbidden, readErr.Error())
		}
	}
	if !strings.Contains(readErr.Error(), "upstream connection closed") {
		t.Fatalf("expected classified cause in ReadError, got: %s", readErr.Error())
	}
}
