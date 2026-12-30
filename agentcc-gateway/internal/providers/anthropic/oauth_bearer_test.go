package anthropic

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

func TestMergeAnthropicBeta(t *testing.T) {
	tests := []struct {
		name     string
		existing string
		required string
		want     string
	}{
		{"empty", "", "oauth-2025-04-20", "claude-code-20250219,oauth-2025-04-20"},
		{"adds required preserving order", "prompt-caching-2024-07-31, files-api-2025-04-14", "oauth-2025-04-20", "claude-code-20250219,oauth-2025-04-20,prompt-caching-2024-07-31,files-api-2025-04-14"},
		{"deduplicates existing and required", "oauth-2025-04-20, prompt-caching-2024-07-31, oauth-2025-04-20", "oauth-2025-04-20", "claude-code-20250219,oauth-2025-04-20,prompt-caching-2024-07-31"},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			if got := mergeOAuthAnthropicBetas(tc.existing); got != tc.want {
				t.Fatalf("mergeOAuthAnthropicBetas(%q) = %q, want %q", tc.existing, got, tc.want)
			}
		})
	}
}

func TestOAuthBearerHeadersAcrossAllMethods(t *testing.T) {
	var (
		mu      sync.Mutex
		headers []http.Header
		paths   []string
	)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		headers = append(headers, r.Header.Clone())
		paths = append(paths, r.URL.Path)
		mu.Unlock()

		switch r.URL.Path {
		case "/v1/messages/count_tokens":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"input_tokens":7}`))
		case "/v1/messages":
			if strings.Contains(r.Header.Get("Accept"), "text/event-stream") || r.Header.Get("X-Test-Stream") == "1" {
				w.Header().Set("Content-Type", "text/event-stream")
				_, _ = w.Write([]byte("event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"model\":\"claude-sonnet-4-5\",\"role\":\"assistant\",\"usage\":{\"input_tokens\":5,\"output_tokens\":1}}}\n\n"))
				_, _ = w.Write([]byte("event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"))
				return
			}
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"id":"msg_1","type":"message","model":"claude-sonnet-4-5","role":"assistant","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":5,"output_tokens":1}}`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	token := "sk-ant-oat01-test-token"
	p, err := New("anthropic-oauth-test", config.ProviderConfig{
		BaseURL:       srv.URL,
		APIKey:        token,
		OAuthBearer:   true,
		MaxConcurrent: 4,
		ConnPoolSize:  4,
		Headers: map[string]string{
			"x-api-key":      "config-api-key-must-be-dropped",
			"anthropic-beta": "prompt-caching-2024-07-31",
		},
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer p.Close()

	chatReq := &models.ChatCompletionRequest{
		Model:    "claude-sonnet-4-5",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
	}

	// 1. ChatCompletion
	if _, err := p.ChatCompletion(context.Background(), chatReq); err != nil {
		t.Fatalf("ChatCompletion: %v", err)
	}

	// 2. StreamChatCompletion
	chunks, errs := p.StreamChatCompletion(context.Background(), chatReq)
	for range chunks {
	}
	if err := <-errs; err != nil {
		t.Fatalf("StreamChatCompletion: %v", err)
	}

	nativeBody := []byte(`{"model":"claude-sonnet-4-5","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`)
	nativeHeaders := map[string]string{
		"x-api-key":      "caller-api-key-must-be-dropped",
		"anthropic-beta": "claude-code-20250219,oauth-2025-04-20,files-api-2025-04-14",
	}

	// 3. CreateAnthropicMessage
	if _, status, _, err := p.CreateAnthropicMessage(context.Background(), nativeBody, nativeHeaders); err != nil || status != http.StatusOK {
		t.Fatalf("CreateAnthropicMessage status=%d err=%v", status, err)
	}

	// 4. CountAnthropicTokens
	if _, status, _, err := p.CountAnthropicTokens(context.Background(), nativeBody, nativeHeaders); err != nil || status != http.StatusOK {
		t.Fatalf("CountAnthropicTokens status=%d err=%v", status, err)
	}

	// 5. StreamAnthropicMessage
	streamHeaders := map[string]string{
		"x-api-key":      "caller-api-key-must-be-dropped",
		"anthropic-beta": "files-api-2025-04-14",
		"X-Test-Stream":  "1",
	}
	rc, status, err := p.StreamAnthropicMessage(context.Background(), nativeBody, streamHeaders)
	if err != nil || status != http.StatusOK {
		t.Fatalf("StreamAnthropicMessage status=%d err=%v", status, err)
	}
	_, _ = io.ReadAll(rc)
	_ = rc.Close()

	mu.Lock()
	defer mu.Unlock()
	if len(headers) != 5 {
		t.Fatalf("recorded %d requests (%v), want 5", len(headers), paths)
	}
	wantBetas := []string{
		"claude-code-20250219,oauth-2025-04-20,prompt-caching-2024-07-31",
		"claude-code-20250219,oauth-2025-04-20,prompt-caching-2024-07-31",
		"claude-code-20250219,oauth-2025-04-20,files-api-2025-04-14",
		"claude-code-20250219,oauth-2025-04-20,files-api-2025-04-14",
		"claude-code-20250219,oauth-2025-04-20,files-api-2025-04-14",
	}
	for i, h := range headers {
		if got := h.Get("Authorization"); got != "Bearer "+token {
			t.Errorf("call %d (%s): Authorization = %q, want Bearer %s", i, paths[i], got, token)
		}
		if got := h.Get("x-api-key"); got != "" {
			t.Errorf("call %d (%s): x-api-key must be empty for OAuthBearer, got %q", i, paths[i], got)
		}
		if got := h.Get("anthropic-beta"); got != wantBetas[i] {
			t.Errorf("call %d (%s): anthropic-beta = %q, want %q", i, paths[i], got, wantBetas[i])
		}
		if ua := strings.ToLower(h.Get("User-Agent")); strings.Contains(ua, "claude-code/") {
			t.Errorf("call %d (%s): unexpected fake claude-code User-Agent %q", i, paths[i], ua)
		}
	}
}

func TestAPIKeyModePreservesXAPIKey(t *testing.T) {
	var gotHeader http.Header
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotHeader = r.Header.Clone()
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"msg_1","type":"message","model":"claude-sonnet-4-5","role":"assistant","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":1,"output_tokens":1}}`))
	}))
	defer srv.Close()

	p, err := New("anthropic-apikey-test", config.ProviderConfig{
		BaseURL:     srv.URL,
		APIKey:      "sk-ant-api03-test",
		OAuthBearer: false,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer p.Close()

	_, err = p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model:    "claude-sonnet-4-5",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
	})
	if err != nil {
		t.Fatalf("ChatCompletion: %v", err)
	}
	if gotHeader.Get("x-api-key") != "sk-ant-api03-test" {
		t.Fatalf("x-api-key = %q, want sk-ant-api03-test", gotHeader.Get("x-api-key"))
	}
	if gotHeader.Get("Authorization") != "" {
		t.Fatalf("Authorization must be empty in API-key mode, got %q", gotHeader.Get("Authorization"))
	}
	if gotHeader.Get("anthropic-beta") != "" {
		t.Fatalf("anthropic-beta must be empty in API-key mode, got %q", gotHeader.Get("anthropic-beta"))
	}
}
