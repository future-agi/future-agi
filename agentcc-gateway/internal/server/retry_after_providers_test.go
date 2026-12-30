package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/bedrock"
	"github.com/futureagi/agentcc-gateway/internal/providers/cohere"
)

// Every client is told how long a provider that is busy says to wait.
func TestRetryAfterOfBedrockAndCohere(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Retry-After", "7")
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusTooManyRequests)
		_, _ = io.WriteString(w, `{"message":"slow down"}`)
	}))
	defer upstream.Close()
	aws, err := bedrock.New("aws", config.ProviderConfig{BaseURL: upstream.URL, AWSRegion: "us-east-1", AWSAccessKeyID: "test-id", AWSSecretAccessKey: "test-secret"})
	if err != nil {
		t.Fatal(err)
	}
	co, err := cohere.New("cohere", config.ProviderConfig{BaseURL: upstream.URL, APIKey: "test-key"})
	if err != nil {
		t.Fatal(err)
	}
	for model, p := range map[string]providers.Provider{"anthropic.claude-haiku-4-5-20251001-v1:0": aws, "openai.gpt-oss-120b-1:0": aws, "command-a-03-2025": co} {
		srv, _ := newCachedResponsesBridgeServer(t)
		srv.registry.RegisterProvider(p.ID(), p, []string{model})
		for _, stream := range []string{"false", "true"} {
			action := map[string]string{"false": ":generateContent", "true": ":streamGenerateContent?alt=sse"}[stream]
			for path, body := range map[string]string{
				"/v1/chat/completions":             `{"model":"` + model + `","stream":` + stream + `,"messages":[{"role":"user","content":"hi"}]}`,
				"/v1/messages":                     `{"model":"` + model + `","stream":` + stream + `,"max_tokens":9,"messages":[{"role":"user","content":"hi"}]}`,
				"/v1/responses":                    `{"model":"` + model + `","stream":` + stream + `,"input":"hi"}`,
				"/v1beta/models/" + model + action: `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`,
			} {
				w := askBridge(srv, path, body)
				if w.Code != http.StatusTooManyRequests || w.Header().Get("Retry-After") != "7" {
					t.Errorf("%s, %s, stream %s: status %d, Retry-After %q", model, path, stream, w.Code, w.Header().Get("Retry-After"))
				}
			}
		}
	}
}
