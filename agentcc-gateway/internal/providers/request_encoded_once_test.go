package providers_test

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/azure"
	"github.com/futureagi/agentcc-gateway/internal/providers/bedrock"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
	"github.com/futureagi/agentcc-gateway/internal/testutil/allocated"
)

// A provider whose request type has its own MarshalJSON calls it directly.
// json.Marshal would check and copy the encoded request once more, which allocates two
// bytes for each byte. Each limit has room for the one byte that -race adds.
func TestLargeRequestIsEncodedOnceForItsProvider(t *testing.T) {
	const size = 1 << 20
	received := int64(0)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		received, _ = io.Copy(io.Discard, r.Body)
		w.WriteHeader(http.StatusBadRequest) // the answer does not matter
	}))
	defer upstream.Close()

	cfg := config.ProviderConfig{BaseURL: upstream.URL, APIKey: "k", AWSRegion: "us-east-1", AWSAccessKeyID: "a", AWSSecretAccessKey: "b"}
	made := func(p providers.Provider, err error) providers.Provider {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { p.Close() })
		return p
	}
	for _, c := range []struct {
		name, model string
		provider    providers.Provider
		most        float64 // bytes for each byte of the request
	}{
		{"openai", "gpt-4o", made(openai.New("openai", cfg)), 3.5},
		{"azure", "gpt-4o", made(azure.New("azure", cfg)), 3.5},
		{"bedrock", "anthropic.claude-sonnet-4-20250514-v1:0", made(bedrock.New("bedrock", cfg)), 6.7},
	} {
		req := &models.ChatCompletionRequest{Model: c.model, Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"` + strings.Repeat("a", size) + `"`)},
		}}
		for way, send := range map[string]func(){
			"normal": func() { c.provider.ChatCompletion(context.Background(), req) },
			"stream": func() {
				chunks, errs := c.provider.StreamChatCompletion(context.Background(), req)
				for range chunks {
				}
				<-errs
			},
		} {
			t.Run(c.name+" "+way, func(t *testing.T) {
				received = 0
				got := allocated.PerByte(size, send)
				if received < size {
					t.Fatalf("the provider got %d bytes, want the whole request", received)
				}
				if got > c.most {
					t.Errorf("%.2f bytes allocated for each byte of the request, want at most %.1f", got, c.most)
				}
			})
		}
	}
}
