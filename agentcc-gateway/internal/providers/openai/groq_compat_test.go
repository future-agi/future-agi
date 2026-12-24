package openai

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestSupportsNativeTextCompletion(t *testing.T) {
	cases := []struct {
		name string
		cfg  config.ProviderConfig
		want bool
	}{
		{"openai official host", config.ProviderConfig{BaseURL: "https://api.openai.com/v1"}, true},
		{"generic self-hosted", config.ProviderConfig{BaseURL: "http://127.0.0.1:8000/v1"}, true},
		{"openrouter host", config.ProviderConfig{BaseURL: "https://openrouter.ai/api/v1", Type: "openrouter"}, true},
		{"groq host", config.ProviderConfig{BaseURL: "https://api.groq.com/openai/v1"}, false},
		{"groq type on proxy", config.ProviderConfig{BaseURL: "http://127.0.0.1:8080/v1", Type: "groq"}, false},
		{"mistral host", config.ProviderConfig{BaseURL: "https://api.mistral.ai/v1"}, false},
		{"perplexity host", config.ProviderConfig{BaseURL: "https://api.perplexity.ai"}, false},
		{"cohere compat host", config.ProviderConfig{BaseURL: "https://api.cohere.com/compatibility/v1"}, false},
		{"google compat host", config.ProviderConfig{BaseURL: "https://generativelanguage.googleapis.com/v1beta/openai"}, false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			p, err := New("test", tc.cfg)
			if err != nil {
				t.Fatalf("New: %v", err)
			}
			t.Cleanup(func() { _ = p.Close() })
			if got := p.SupportsNativeTextCompletion(); got != tc.want {
				t.Fatalf("SupportsNativeTextCompletion() = %v, want %v", got, tc.want)
			}
		})
	}
}

func TestChatMetadataStrippedForGroqAndPreservedForOpenAI(t *testing.T) {
	var (
		mu         sync.Mutex
		seenBodies []map[string]any
	)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			w.WriteHeader(http.StatusOK)
			return
		}
		raw, err := io.ReadAll(r.Body)
		if err != nil {
			t.Errorf("read body: %v", err)
			w.WriteHeader(http.StatusInternalServerError)
			return
		}
		var payload map[string]any
		if err := json.Unmarshal(raw, &payload); err != nil {
			t.Errorf("decode body: %v", err)
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		mu.Lock()
		seenBodies = append(seenBodies, payload)
		mu.Unlock()
		if payload["stream"] == true {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, "data: {\"id\":\"cmpl-1\",\"object\":\"chat.completion.chunk\",\"model\":\"llama-3.1-8b-instant\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"ok\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n")
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"id":"cmpl-1","object":"chat.completion","model":"llama-3.1-8b-instant","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}`)
	}))
	t.Cleanup(srv.Close)

	req := &models.ChatCompletionRequest{
		Model:    "llama-3.1-8b-instant",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
		Extra: map[string]json.RawMessage{
			"metadata": json.RawMessage(`{"session_id":"sess-1","env":"prod"}`),
		},
	}

	groqProv, err := New("groq", config.ProviderConfig{BaseURL: srv.URL, APIKey: "k", Type: "groq"})
	if err != nil {
		t.Fatalf("New groq: %v", err)
	}
	t.Cleanup(func() { _ = groqProv.Close() })

	if _, err := groqProv.ChatCompletion(context.Background(), req); err != nil {
		t.Fatalf("groq ChatCompletion: %v", err)
	}
	chunks, errs := groqProv.StreamChatCompletion(context.Background(), req)
	for range chunks {
	}
	if err := <-errs; err != nil {
		t.Fatalf("groq StreamChatCompletion: %v", err)
	}

	// Caller's request must not be mutated (retries/fallbacks to OpenAI still see metadata).
	if _, ok := req.Extra["metadata"]; !ok {
		t.Fatalf("caller req.Extra[\"metadata\"] was mutated")
	}

	openaiProv, err := New("openai", config.ProviderConfig{BaseURL: srv.URL, APIKey: "k"})
	if err != nil {
		t.Fatalf("New openai: %v", err)
	}
	t.Cleanup(func() { _ = openaiProv.Close() })

	if _, err := openaiProv.ChatCompletion(context.Background(), req); err != nil {
		t.Fatalf("openai ChatCompletion: %v", err)
	}

	mu.Lock()
	bodies := append([]map[string]any(nil), seenBodies...)
	mu.Unlock()

	if len(bodies) != 3 {
		t.Fatalf("captured %d upstream requests, want 3", len(bodies))
	}
	for i, label := range []string{"groq non-stream", "groq stream"} {
		if _, hasMeta := bodies[i]["metadata"]; hasMeta {
			t.Errorf("%s forwarded metadata upstream: %v", label, bodies[i]["metadata"])
		}
	}
	meta, ok := bodies[2]["metadata"].(map[string]any)
	if !ok || meta["session_id"] != "sess-1" || meta["env"] != "prod" {
		t.Errorf("generic openai upstream metadata = %v, want preserved", bodies[2]["metadata"])
	}
}

func TestParseProviderErrorUnwrapsGoogleArrayEnvelope(t *testing.T) {
	const googleObj = `{"error":{"code":400,"message":"API key not valid. Please pass a valid API key.","status":"INVALID_ARGUMENT"}}`
	const googleArr = `[` + googleObj + `]`

	for name, raw := range map[string]string{"object": googleObj, "array": googleArr} {
		t.Run(name, func(t *testing.T) {
			apiErr := parseProviderError(http.StatusBadRequest, []byte(raw))
			if apiErr.Status != http.StatusBadRequest || apiErr.ProviderStatus != http.StatusBadRequest {
				t.Fatalf("status=(%d, provider=%d), want (400, 400)", apiErr.Status, apiErr.ProviderStatus)
			}
			if apiErr.Code != "INVALID_ARGUMENT" {
				t.Fatalf("code = %q, want INVALID_ARGUMENT", apiErr.Code)
			}
			if !strings.Contains(apiErr.Message, "Please pass a valid API key") {
				t.Fatalf("message = %q, want Google invalid key text", apiErr.Message)
			}
		})
	}
}
