package openai

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestOpenAIProvider_Preserves400And429WithRetryAfter(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/v1/chat/completions":
			if r.Header.Get("Accept") == "text/event-stream" {
				// OpenRouter-style numeric error code on streaming 400
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusBadRequest)
				_, _ = w.Write([]byte(`{"error":{"message":"qa/not-a-real-model is not a valid model ID","code":400}}`))
				return
			}
			if r.Header.Get("Authorization") == "Bearer rate-limit-key" {
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("Retry-After", "3")
				w.WriteHeader(http.StatusTooManyRequests)
				_, _ = w.Write([]byte(`{"error":{"message":"Rate limit exceeded: free-models-per-min","code":429}}`))
				return
			}
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusBadRequest)
			_, _ = w.Write([]byte(`{"error":{"message":"qa/not-a-real-model is not a valid model ID","code":400}}`))
		case "/v1/images/generations":
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusBadRequest)
			_, _ = w.Write([]byte(`{"error":{"message":"Image size 256x256 is not supported for this model","code":400}}`))
		default:
			w.WriteHeader(http.StatusInternalServerError)
			_, _ = w.Write([]byte(`internal upstream boom`))
		}
	}))
	defer srv.Close()

	p, err := New("openrouter", config.ProviderConfig{BaseURL: srv.URL, APIKey: "k"})
	if err != nil {
		t.Fatalf("New: %v", err)
	}

	// Non-stream chat 400 with OpenRouter numeric code -> HTTP 400, NOT 502.
	_, err = p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model:    "qa/not-a-real-model",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
	})
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) {
		t.Fatalf("expected APIError, got %T: %v", err, err)
	}
	if apiErr.Status != http.StatusBadRequest {
		t.Fatalf("chat 400 status = %d, want 400", apiErr.Status)
	}
	if apiErr.UpstreamStatus != http.StatusBadRequest {
		t.Fatalf("UpstreamStatus = %d, want 400", apiErr.UpstreamStatus)
	}

	// Stream chat 400 -> HTTP 400, NOT 502.
	chunks, errs := p.StreamChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model:    "qa/not-a-real-model",
		Stream:   true,
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
	})
	for range chunks {
	}
	streamErr := <-errs
	if !errors.As(streamErr, &apiErr) || apiErr.Status != http.StatusBadRequest {
		t.Fatalf("stream 400 = %v, want HTTP 400", streamErr)
	}

	// Images 400 -> HTTP 400, NOT 502.
	_, imgErr := p.CreateImage(context.Background(), &models.ImageRequest{
		Model:  "google/gemini-nano-banana-3",
		Prompt: "dot",
		Size:   "256x256",
	})
	if !errors.As(imgErr, &apiErr) || apiErr.Status != http.StatusBadRequest {
		t.Fatalf("image 400 = %v, want HTTP 400", imgErr)
	}

	// Upstream 429 with Retry-After -> HTTP 429 preserving Retry-After.
	p429, err := New("openrouter-429", config.ProviderConfig{BaseURL: srv.URL, APIKey: "rate-limit-key"})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	_, err = p429.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model:    "liquid/lfm-3-1.7b:free",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
	})
	if !errors.As(err, &apiErr) {
		t.Fatalf("expected APIError, got %v", err)
	}
	if apiErr.Status != http.StatusTooManyRequests {
		t.Fatalf("429 status = %d, want 429", apiErr.Status)
	}
	if apiErr.RetryAfter != "3" {
		t.Fatalf("RetryAfter = %q, want 3", apiErr.RetryAfter)
	}

	// Upstream 500 still maps to 502.
	err500 := parseProviderErrorWithHeaders(http.StatusInternalServerError, nil, []byte("upstream broke"))
	if err500.Status != http.StatusBadGateway {
		t.Fatalf("500 status = %d, want 502", err500.Status)
	}
}

func TestOpenAIProvider_RetriesOnceOnPreResponseConnectionDrop(t *testing.T) {
	var attempts atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := attempts.Add(1)
		if n == 1 {
			// Simulate abrupt pre-response connection drop (same class as HTTP/2 GOAWAY/reset).
			if hj, ok := w.(http.Hijacker); ok {
				conn, _, err := hj.Hijack()
				if err == nil {
					_ = conn.Close()
					return
				}
			}
		}
		if r.Header.Get("Accept") == "text/event-stream" {
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte("data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"ok\"}}]}\n\ndata: [DONE]\n\n"))
			return
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"id":"c1","object":"chat.completion","model":"gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":"ok"}}]}`))
	}))
	defer srv.Close()

	p, err := New("openrouter", config.ProviderConfig{BaseURL: srv.URL, APIKey: "k"})
	if err != nil {
		t.Fatalf("New: %v", err)
	}

	resp, err := p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model:    "gpt-4o",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"ping"`)}},
	})
	if err != nil {
		t.Fatalf("expected automatic retry on pre-response drop, got err: %v", err)
	}
	if resp.ID != "c1" {
		t.Fatalf("resp.ID = %q, want c1", resp.ID)
	}
	if attempts.Load() != 2 {
		t.Fatalf("attempts = %d, want 2", attempts.Load())
	}

	// Verify streaming also retries once before first byte.
	attempts.Store(0)
	chunks, errs := p.StreamChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model:    "gpt-4o",
		Stream:   true,
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"ping"`)}},
	})
	var gotChunks int
	for range chunks {
		gotChunks++
	}
	if sErr := <-errs; sErr != nil {
		t.Fatalf("expected stream retry to succeed, got err: %v", sErr)
	}
	if gotChunks == 0 || attempts.Load() != 2 {
		t.Fatalf("stream gotChunks=%d attempts=%d, want >0 and 2", gotChunks, attempts.Load())
	}
}
