package twelvelabs

import (
	"context"
	"encoding/json"
	"errors"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

var errConnectionRefused = errors.New("connection refused by the outbound check")

// countingServer is a local server that counts the requests that reach it.
func countingServer(t *testing.T) (*httptest.Server, *atomic.Int32) {
	t.Helper()
	var hits atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		w.WriteHeader(http.StatusOK)
	}))
	t.Cleanup(srv.Close)
	return srv, &hits
}

func videoRequest(t *testing.T) *models.ChatCompletionRequest {
	t.Helper()
	return &models.ChatCompletionRequest{
		Model: "pegasus1.5",
		Messages: []models.Message{userMessage(t, []map[string]any{
			{"type": "text", "text": "Describe."},
			{"type": "video_url", "video_url": map[string]string{"url": "https://e.com/v.mp4"}},
		})},
	}
}

func textEmbeddingRequest() *models.EmbeddingRequest {
	return &models.EmbeddingRequest{
		Model: "marengo3.0",
		Input: json.RawMessage(`"a person riding a bicycle"`),
	}
}

// outboundCalls runs every call that reaches TwelveLabs and returns the error
// each one ended with.
func outboundCalls(t *testing.T, p *Provider) map[string]error {
	t.Helper()
	results := map[string]error{}
	_, results["analyze"] = p.ChatCompletion(context.Background(), videoRequest(t))

	chunks, errs := p.StreamChatCompletion(context.Background(), videoRequest(t))
	for range chunks {
	}
	results["analyze stream"] = <-errs

	_, results["embed"] = p.CreateEmbedding(context.Background(), textEmbeddingRequest())
	return results
}

// The gateway checks an outbound connection in the dialer it configures for a
// provider (an organization's own base_url is dialled through it). TwelveLabs
// must connect through that dialer, so a refused connection never reaches the
// server it was refused for.
func TestOutboundCallsUseTheConfiguredDialer(t *testing.T) {
	srv, hits := countingServer(t)
	var dials atomic.Int32
	p, err := New("tl-dialer", config.ProviderConfig{
		BaseURL: srv.URL,
		APIKey:  "test-key",
		DialContext: func(context.Context, string, string) (net.Conn, error) {
			dials.Add(1)
			return nil, errConnectionRefused
		},
	})
	if err != nil {
		t.Fatalf("New() error: %v", err)
	}

	for call, callErr := range outboundCalls(t, p) {
		if callErr == nil {
			t.Errorf("%s succeeded although the dialer refused the connection", call)
		}
	}
	if got := dials.Load(); got < 3 {
		t.Errorf("the configured dialer was called %d time(s), want one per call (3)", got)
	}
	if got := hits.Load(); got != 0 {
		t.Errorf("the server received %d request(s) on a connection the dialer refused", got)
	}
}

// The proxy configured for a provider is part of the same outbound check.
func TestOutboundCallsUseTheConfiguredProxy(t *testing.T) {
	srv, hits := countingServer(t)
	var lookups atomic.Int32
	p, err := New("tl-proxy", config.ProviderConfig{
		BaseURL: srv.URL,
		APIKey:  "test-key",
		Proxy: func(*http.Request) (*url.URL, error) {
			lookups.Add(1)
			return nil, errConnectionRefused
		},
	})
	if err != nil {
		t.Fatalf("New() error: %v", err)
	}

	for call, callErr := range outboundCalls(t, p) {
		if callErr == nil {
			t.Errorf("%s succeeded although the proxy refused the request", call)
		}
	}
	if got := lookups.Load(); got < 3 {
		t.Errorf("the configured proxy was consulted %d time(s), want one per call (3)", got)
	}
	if got := hits.Load(); got != 0 {
		t.Errorf("the server received %d request(s) the proxy refused", got)
	}
}

func TestClientTimeoutReportsTheClientTimeout(t *testing.T) {
	p, err := New("tl", config.ProviderConfig{APIKey: "k"})
	if err != nil {
		t.Fatalf("New() error: %v", err)
	}
	if got := p.ClientTimeout(); got != p.httpClient.Timeout || got == 0 {
		t.Errorf("ClientTimeout() = %v, want the client's non-zero timeout %v", got, p.httpClient.Timeout)
	}
}
