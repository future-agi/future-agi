package openai

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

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
	var dropNext atomic.Bool
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		attempts.Add(1)
		if dropNext.Swap(false) {
			// Simulate an idle keep-alive connection closed by the upstream before
			// sending a response.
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

	req := &models.ChatCompletionRequest{
		Model:    "gpt-4o",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"ping"`)}},
	}

	// Warm up a pooled keep-alive connection so the next call reuses it.
	if _, err := p.ChatCompletion(context.Background(), req); err != nil {
		t.Fatalf("warmup: %v", err)
	}
	attempts.Store(0)
	dropNext.Store(true)

	resp, err := p.ChatCompletion(context.Background(), req)
	if err != nil {
		t.Fatalf("expected automatic retry on reused idle connection drop, got err: %v", err)
	}
	if resp.ID != "c1" {
		t.Fatalf("resp.ID = %q, want c1", resp.ID)
	}
	if attempts.Load() != 2 {
		t.Fatalf("attempts = %d, want 2", attempts.Load())
	}

	// Verify streaming also retries once when a reused idle connection drops before first byte.
	// Warm up a pooled connection first (the retry above closed its connection with Close=true).
	if _, err := p.ChatCompletion(context.Background(), req); err != nil {
		t.Fatalf("stream warmup: %v", err)
	}
	attempts.Store(0)
	dropNext.Store(true)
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
		t.Fatalf("expected stream retry on reused idle connection to succeed, got err: %v", sErr)
	}
	if gotChunks == 0 || attempts.Load() != 2 {
		t.Fatalf("stream gotChunks=%d attempts=%d, want >0 and 2", gotChunks, attempts.Load())
	}
}

// A call whose connection the upstream closes before it answers is sent once more, also
// on a fresh connection and after the upstream had the request for some time. Two such
// calls in a row are an error.
func TestOpenAIProvider_RepeatsOnceWhenTheConnectionClosesWithoutAnAnswer(t *testing.T) {
	var attempts, drops atomic.Int32
	var wait atomic.Int64
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		attempts.Add(1)
		if drops.Add(-1) >= 0 {
			_, _ = io.Copy(io.Discard, r.Body)
			time.Sleep(time.Duration(wait.Load()))
			panic(http.ErrAbortHandler)
		}
		switch {
		case r.URL.Path == "/v1/embeddings":
			_, _ = w.Write([]byte(`{"object":"list","data":[{"object":"embedding","index":0,"embedding":[0.5]}],"model":"m","usage":{"prompt_tokens":1,"total_tokens":1}}`))
		case r.Header.Get("Accept") == "text/event-stream":
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = w.Write([]byte("data: {\"id\":\"s1\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"ok\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n"))
		default:
			_, _ = w.Write([]byte(`{"id":"c1","choices":[{"index":0,"message":{"role":"assistant","content":"ok"}}]}`))
		}
	}))
	defer srv.Close()

	req := &models.ChatCompletionRequest{
		Model:    "gpt-4o",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"ping"`)}},
	}
	chat := func(p *Provider) error {
		_, err := p.ChatCompletion(context.Background(), req)
		return err
	}
	for _, c := range []struct {
		name   string
		warm   bool
		wait   time.Duration
		drops  int32
		call   func(*Provider) error
		wantOK bool
	}{
		{name: "chat, fresh connection", drops: 1, call: chat, wantOK: true},
		{name: "chat, used connection, late", warm: true, wait: 1100 * time.Millisecond, drops: 1, call: chat, wantOK: true},
		{name: "chat stream", drops: 1, wantOK: true, call: func(p *Provider) error {
			chunks, errs := p.StreamChatCompletion(context.Background(), req)
			for range chunks {
			}
			return <-errs
		}},
		{name: "embeddings", drops: 1, wantOK: true, call: func(p *Provider) error {
			_, err := p.CreateEmbedding(context.Background(), &models.EmbeddingRequest{Model: "m", Input: json.RawMessage(`"ping"`)})
			return err
		}},
		{name: "two in a row", drops: 2, call: chat},
	} {
		t.Run(c.name, func(t *testing.T) {
			p, err := New("openrouter", config.ProviderConfig{BaseURL: srv.URL, APIKey: "k"})
			if err != nil {
				t.Fatalf("New: %v", err)
			}
			defer p.Close()
			drops.Store(0)
			if c.warm {
				if err := chat(p); err != nil {
					t.Fatalf("warmup: %v", err)
				}
			}
			attempts.Store(0)
			wait.Store(int64(c.wait))
			drops.Store(c.drops)
			if err := c.call(p); (err == nil) != c.wantOK {
				t.Fatalf("error = %v, want an answer: %t", err, c.wantOK)
			}
			if got := attempts.Load(); got != 2 {
				t.Fatalf("the upstream got %d calls, want 2", got)
			}
		})
	}

	// A call that its caller has cancelled is not sent.
	p, err := New("openrouter", config.ProviderConfig{BaseURL: srv.URL, APIKey: "k"})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer p.Close()
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	attempts.Store(0)
	if _, err := p.ChatCompletion(ctx, req); err == nil {
		t.Fatal("expected error for canceled context")
	}
	if got := attempts.Load(); got != 0 {
		t.Fatalf("attempts for canceled context = %d, want 0", got)
	}
}

// Groq's message points at failed_generation, a field the gateway does not
// relay.
func TestProviderErrorDropsTheFailedGenerationPointer(t *testing.T) {
	const body = `{"error":{"message":"Failed to generate JSON. Please adjust your prompt. See 'failed_generation' for more details.","type":"invalid_request_error","code":"json_validate_failed","failed_generation":"{"}}`
	const want = "Failed to generate JSON. Please adjust your prompt."
	if e := parseProviderError(http.StatusBadRequest, []byte(body)); e.Message != want || e.Code != "json_validate_failed" {
		t.Errorf("error = %+v, want message %q", e, want)
	}
	if e, _ := streamErrorEnvelope([]byte(body)); e == nil || e.Message != want {
		t.Errorf("stream error = %+v, want message %q", e, want)
	}
}

// OpenAI retired the Assistants API, so its 404 is no missing object. A
// compatible upstream's 404 still is one, and vector stores are still served.
func TestAssistantsOn404NamesTheRetiredAPIForOpenAIOnly(t *testing.T) {
	for _, c := range []struct {
		name, baseURL string
		call          func(*Provider) error
		wantCode      string
	}{
		{"openai", "https://api.openai.com", proxyAssistants, "route_not_supported_upstream"},
		{"openai stream", "https://api.openai.com", streamAssistants, "route_not_supported_upstream"},
		{"compatible upstream", "https://assistants.example.com", proxyAssistants, "missing"},
		{"compatible upstream stream", "https://assistants.example.com", streamAssistants, "missing"},
		{"openai vector stores", "https://api.openai.com", proxyVectorStores, "missing"},
	} {
		t.Run(c.name, func(t *testing.T) {
			p, err := New("openai", config.ProviderConfig{BaseURL: c.baseURL, APIKey: "k"})
			if err != nil {
				t.Fatal(err)
			}
			p.httpClient.Transport = w2B3Transport(func(*http.Request) (*http.Response, error) {
				return &http.Response{StatusCode: http.StatusNotFound, Header: http.Header{},
					Body: io.NopCloser(strings.NewReader(`{"error":{"message":"No such object","type":"invalid_request_error","code":"missing"}}`))}, nil
			})
			var apiErr *models.APIError
			if !errors.As(c.call(p), &apiErr) || apiErr.Code != c.wantCode {
				t.Fatalf("error = %+v, want code %s", apiErr, c.wantCode)
			}
			if c.wantCode != "missing" && !apiErr.ProviderRejected {
				t.Error("the error does not record that the provider refused the call")
			}
			if c.wantCode != "missing" && (apiErr.Status != http.StatusBadRequest || !strings.Contains(apiErr.Message, "/v1/responses")) {
				t.Errorf("error = %+v, want a 400 naming /v1/responses", apiErr)
			}
		})
	}
}

func proxyAssistants(p *Provider) error {
	_, _, _, err := p.ProxyAssistantsRequest(context.Background(), http.MethodGet, "/v1/assistants", nil, nil)
	return err
}

func streamAssistants(p *Provider) error {
	_, _, _, err := p.StreamAssistantsRequest(context.Background(), http.MethodPost, "/v1/threads/runs", []byte(`{}`), nil)
	return err
}

func proxyVectorStores(p *Provider) error {
	_, _, _, err := p.ProxyVectorStoresRequest(context.Background(), http.MethodGet, "/v1/vector_stores/vs_1", nil, nil)
	return err
}
