package openai

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

type perplexityHost struct{ asked []string }

// RoundTrip answers as api.perplexity.ai does: 404 at an address it does not serve.
func (h *perplexityHost) RoundTrip(req *http.Request) (*http.Response, error) {
	h.asked = append(h.asked, req.URL.String())
	status, contentType, body := http.StatusNotFound, "text/plain", ""
	switch req.URL.Path {
	case "/chat/completions":
		status, contentType, body = http.StatusOK, "application/json", `{"id":"c1","object":"chat.completion","model":"sonar-pro","choices":[{"index":0,"finish_reason":"stop","message":{"role":"assistant","content":"Hi"}}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`
		if sent, _ := io.ReadAll(req.Body); strings.Contains(string(sent), `"stream":true`) {
			contentType, body = "text/event-stream", "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"model\":\"sonar-pro\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"Hi\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n"
		}
	case "/v1/responses":
		status, contentType, body = http.StatusOK, "application/json", `{"id":"r1","object":"response","status":"completed","output":[]}`
	}
	return &http.Response{StatusCode: status, Header: http.Header{"Content-Type": {contentType}}, Body: io.NopCloser(strings.NewReader(body)), Request: req}, nil
}

// Chat completions have no version segment on Perplexity's host and the Responses
// API has one, whatever prefix the provider is configured with: the preset of
// config.yaml has "/v1", the one of the dashboard "".
func TestPerplexityAddresses(t *testing.T) {
	none, v1 := "", "/v1"
	for _, tc := range []struct {
		name, base string
		prefix     *string
	}{
		{"no prefix set", "https://api.perplexity.ai", nil},
		{"the preset of config.yaml", "https://api.perplexity.ai/", &v1},
		{"the preset of the dashboard", "https://api.perplexity.ai", &none},
		{"a base_url with the version", "https://api.perplexity.ai/v1", &v1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p, err := New("perplexity", config.ProviderConfig{BaseURL: tc.base, APIFormat: "openai", APIKey: "pplx-fixture", APIPathPrefix: tc.prefix})
			if err != nil {
				t.Fatal(err)
			}
			defer p.Close()
			host := &perplexityHost{}
			p.httpClient.Transport = host
			req := &models.ChatCompletionRequest{Model: "sonar-pro", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"Hi"`)}}}
			if _, err := p.ChatCompletion(context.Background(), req); err != nil {
				t.Errorf("chat: %v", err)
			}
			chunks, errs := p.StreamChatCompletion(context.Background(), req)
			said := false
			for range chunks {
				said = true
			}
			if err := <-errs; err != nil || !said {
				t.Errorf("stream: answered %v, error %v", said, err)
			}
			if _, status, err := p.CreateResponse(context.Background(), []byte(`{"model":"openai/gpt-5.5","input":"Hi"}`)); err != nil || status != http.StatusOK {
				t.Errorf("responses: status %d, error %v", status, err)
			}
			want := "https://api.perplexity.ai/chat/completions https://api.perplexity.ai/chat/completions https://api.perplexity.ai/v1/responses"
			if got := strings.Join(host.asked, " "); got != want {
				t.Errorf("asked at %s", got)
			}
		})
	}
}

// Another host keeps the prefix it is configured with, also one that stands in
// front of Perplexity.
func TestPerplexityProxyKeepsItsPrefix(t *testing.T) {
	p, err := New("perplexity", config.ProviderConfig{Type: "perplexity", BaseURL: "https://proxy.example/perplexity", APIFormat: "openai", APIKey: "k"})
	if err != nil {
		t.Fatal(err)
	}
	defer p.Close()
	if got := p.endpoint("/v1/chat/completions"); got != "https://proxy.example/perplexity/v1/chat/completions" {
		t.Errorf("chat completions at %s", got)
	}
}
