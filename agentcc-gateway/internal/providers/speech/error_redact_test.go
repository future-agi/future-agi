package speech

import (
	"context"
	"net/url"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestSpeechProviderErrorsNeverLeakAPIKey(t *testing.T) {
	const ownKey = "speech-own-credential-918273645"
	p, err := New("deepgram", config.ProviderConfig{
		BaseURL:   "https://deepgram.example/",
		APIKey:    ownKey,
		APIFormat: "deepgram",
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}

	if _, err := p.Open("/v1/unknown", url.Values{}, nil); err == nil || strings.Contains(err.Error(), ownKey) {
		t.Errorf("Open unknown endpoint error leaked key or was nil: %v", err)
	}
	if _, err := p.ChatCompletion(context.Background(), nil); err == nil || strings.Contains(err.Error(), ownKey) {
		t.Errorf("ChatCompletion error leaked key or was nil: %v", err)
	}
	_, errCh := p.StreamChatCompletion(context.Background(), nil)
	if err := <-errCh; err == nil || strings.Contains(err.Error(), ownKey) {
		t.Errorf("StreamChatCompletion error leaked key or was nil: %v", err)
	}
}
