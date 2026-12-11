package server

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	anthropictrans "github.com/futureagi/agentcc-gateway/internal/translation/anthropic"
	geminitrans "github.com/futureagi/agentcc-gateway/internal/translation/gemini"
)

const streamErrorCanary = "provider-body-canary-7f3a"

// midStreamErrorProvider sends one content chunk, then fails the stream with
// an upstream error whose message carries a provider response body.
type midStreamErrorProvider struct{}

func (midStreamErrorProvider) ID() string { return "mid-stream-error" }
func (midStreamErrorProvider) ChatCompletion(context.Context, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	return nil, nil
}
func (midStreamErrorProvider) StreamChatCompletion(context.Context, *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	chunks := make(chan models.StreamChunk)
	errs := make(chan error)
	go func() {
		content := "partial"
		chunks <- models.StreamChunk{
			ID:      "chunk-1",
			Model:   "test",
			Choices: []models.StreamChoice{{Delta: models.Delta{Role: "assistant", Content: &content}}},
		}
		errs <- models.ErrUpstreamProvider(500, `{"error":"`+streamErrorCanary+`"}`)
		close(chunks)
		close(errs)
	}()
	return chunks, errs
}
func (midStreamErrorProvider) ListModels(context.Context) ([]models.ModelObject, error) {
	return nil, nil
}
func (midStreamErrorProvider) Close() error { return nil }

func TestStreamErrorLogFieldsOmitTheErrorText(t *testing.T) {
	apiFields := streamErrorLogFields("req-1", models.ErrUpstreamProvider(500, streamErrorCanary))
	if strings.Contains(strings.Join(toStrings(apiFields), " "), streamErrorCanary) {
		t.Fatalf("API error text appeared in the log fields: %v", apiFields)
	}
	if !containsPair(apiFields, "code", "provider_500") || !containsPair(apiFields, "request_id", "req-1") {
		t.Fatalf("expected request_id and code fields, got %v", apiFields)
	}
	plainFields := streamErrorLogFields("req-2", errors.New(streamErrorCanary))
	if strings.Contains(strings.Join(toStrings(plainFields), " "), streamErrorCanary) {
		t.Fatalf("plain error text appeared in the log fields: %v", plainFields)
	}
	if !containsPair(plainFields, "error_type", "*errors.errorString") {
		t.Fatalf("expected the error type, got %v", plainFields)
	}
}

func TestAnthropicMidStreamErrorLogOmitsProviderBody(t *testing.T) {
	var logs bytes.Buffer
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, nil)))
	defer slog.SetDefault(previous)

	h := &Handlers{engine: pipeline.NewEngine()}
	rc := models.AcquireRequestContext()
	defer rc.Release()
	w := httptest.NewRecorder()
	h.handleAnthropicStreamViaCanonical(context.Background(), w, rc, midStreamErrorProvider{}, anthropictrans.New(), &models.ChatCompletionRequest{Model: "test"})

	if !strings.Contains(logs.String(), "provider stream error") {
		t.Fatalf("expected the stream error warning, got logs: %s", logs.String())
	}
	if strings.Contains(logs.String(), streamErrorCanary) {
		t.Fatal("provider response body appeared in the gateway log")
	}
	if !strings.Contains(logs.String(), "code=provider_500") {
		t.Fatalf("expected the error code in the warning, got logs: %s", logs.String())
	}
}

func TestGenAIMidStreamErrorLogOmitsProviderBody(t *testing.T) {
	var logs bytes.Buffer
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, nil)))
	defer slog.SetDefault(previous)

	h := &Handlers{engine: pipeline.NewEngine()}
	rc := models.AcquireRequestContext()
	defer rc.Release()
	w := httptest.NewRecorder()
	h.handleGenAIStreamViaCanonical(context.Background(), w, rc, midStreamErrorProvider{}, geminitrans.New(), &models.ChatCompletionRequest{Model: "test"})

	if !strings.Contains(logs.String(), "provider stream error") {
		t.Fatalf("expected the stream error warning, got logs: %s", logs.String())
	}
	if strings.Contains(logs.String(), streamErrorCanary) {
		t.Fatal("provider response body appeared in the gateway log")
	}
	if !strings.Contains(logs.String(), "code=provider_500") {
		t.Fatalf("expected the error code in the warning, got logs: %s", logs.String())
	}
}

func toStrings(fields []any) []string {
	out := make([]string, 0, len(fields))
	for _, f := range fields {
		out = append(out, fmt.Sprint(f))
	}
	return out
}

func containsPair(fields []any, key, want string) bool {
	for i := 0; i+1 < len(fields); i += 2 {
		if k, ok := fields[i].(string); ok && k == key && fmt.Sprint(fields[i+1]) == want {
			return true
		}
	}
	return false
}
