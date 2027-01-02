package openai

import (
	"context"
	"errors"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestNonChatPreSendErrorsMarkProviderRejected(t *testing.T) {
	p, err := New("managed-test", config.ProviderConfig{
		BaseURL: "https://example.invalid",
		APIKey:  "synthetic-key",
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	// Force http.NewRequestWithContext to fail strictly before any network
	// dispatch so managed credit holds void (0 spend).
	p.baseURL = "http://[::1]:badport\x7f"
	ctx := context.Background()

	assertPreSendRejected := func(name string, err error) {
		t.Helper()
		var apiErr *models.APIError
		if !errors.As(err, &apiErr) {
			t.Fatalf("%s: err = %v (%T), want *models.APIError", name, err, err)
		}
		if !apiErr.ProviderRejected {
			t.Errorf("%s: ProviderRejected = false, want true so pre-send failure voids managed credit hold", name)
		}
	}

	_, err = p.CreateEmbedding(ctx, &models.EmbeddingRequest{Model: "m", Input: []byte(`"hi"`)})
	assertPreSendRejected("CreateEmbedding", err)

	_, err = p.CreateImage(ctx, &models.ImageRequest{Model: "m", Prompt: "cat"})
	assertPreSendRejected("CreateImage", err)

	_, _, err = p.CreateSpeech(ctx, &models.SpeechRequest{Model: "m", Input: "hello", Voice: "alloy"})
	assertPreSendRejected("CreateSpeech", err)

	_, err = p.CreateTranscription(ctx, &models.TranscriptionRequest{Model: "m", FileName: "a.wav", FileData: []byte("raw")})
	assertPreSendRejected("CreateTranscription", err)

	_, err = p.CreateTranslation(ctx, &models.TranslationRequest{Model: "m", FileName: "a.wav", FileData: []byte("raw")})
	assertPreSendRejected("CreateTranslation", err)

	_, _, err = p.CreateResponse(ctx, []byte(`{"model":"m","input":"hi"}`))
	assertPreSendRejected("CreateResponse", err)

	_, _, err = p.StreamResponse(ctx, []byte(`{"model":"m","input":"hi","stream":true}`))
	assertPreSendRejected("StreamResponse", err)
}
