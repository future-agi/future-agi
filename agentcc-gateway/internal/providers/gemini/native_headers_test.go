package gemini

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// On the native GenAI path upstream authenticates with the provider's
// configured credential only, on the Gemini API and on Vertex AI. A caller
// key among the forwarded headers neither replaces that credential nor
// travels next to it, and only allowlisted caller headers are passed on.
func TestNativeGenAI_ConfiguredCredentialIsTheOnlyOne(t *testing.T) {
	for _, tc := range []struct {
		name      string
		vertexAI  bool
		keyHeader string
		wantKey   string
		wantAuth  string
	}{
		{name: "gemini api", keyHeader: "X-Goog-Api-Key", wantKey: "provider-key"},
		{name: "gemini api, lowercase header", keyHeader: "x-goog-api-key", wantKey: "provider-key"},
		{name: "vertex", vertexAI: true, keyHeader: "X-Goog-Api-Key", wantAuth: "Bearer provider-key"},
		{name: "vertex, lowercase header", vertexAI: true, keyHeader: "x-goog-api-key", wantAuth: "Bearer provider-key"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var mu sync.Mutex
			var captured []http.Header
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				mu.Lock()
				captured = append(captured, r.Header.Clone())
				mu.Unlock()
				if r.URL.Query().Get("alt") == "sse" {
					w.Header().Set("Content-Type", "text/event-stream")
					_, _ = w.Write([]byte("data: {\"candidates\":[]}\n\n"))
					return
				}
				w.Header().Set("Content-Type", "application/json")
				_, _ = w.Write([]byte(`{}`))
			}))
			defer server.Close()

			p := &Provider{
				id:           "native-test",
				baseURL:      server.URL,
				apiKey:       "provider-key",
				vertexAI:     tc.vertexAI,
				nativeClient: common.NewNativeRelayClient(server.Client().Transport, 10*time.Second),
				semaphore:    make(chan struct{}, 1),
			}
			forwarded := map[string]string{
				tc.keyHeader:          "caller-key",
				"Authorization":       "Bearer caller-key",
				"X-Goog-User-Project": "caller-project",
				"X-Goog-Api-Client":   "genai-py/1.0",
			}
			ctx := context.Background()
			if _, _, err := p.GenerateContent(ctx, "gemini-1.5-pro", []byte(`{}`), forwarded); err != nil {
				t.Fatalf("GenerateContent() error = %v", err)
			}
			if _, _, err := p.GenAICountTokens(ctx, "gemini-1.5-pro", []byte(`{}`), forwarded); err != nil {
				t.Fatalf("GenAICountTokens() error = %v", err)
			}
			if _, _, err := p.EmbedContent(ctx, "gemini-1.5-pro", []byte(`{}`), forwarded); err != nil {
				t.Fatalf("EmbedContent() error = %v", err)
			}
			stream, _, err := p.StreamGenerateContent(ctx, "gemini-1.5-pro", []byte(`{}`), forwarded)
			if err != nil {
				t.Fatalf("StreamGenerateContent() error = %v", err)
			}
			_, _ = io.Copy(io.Discard, stream)
			_ = stream.Close()

			mu.Lock()
			defer mu.Unlock()
			if len(captured) != 4 {
				t.Fatalf("upstream saw %d requests, want 4", len(captured))
			}
			for i, h := range captured {
				if got := h.Get("X-Goog-Api-Key"); got != tc.wantKey {
					t.Errorf("request %d: X-Goog-Api-Key = %q, want %q", i, got, tc.wantKey)
				}
				if got := h.Get("Authorization"); got != tc.wantAuth {
					t.Errorf("request %d: Authorization = %q, want %q", i, got, tc.wantAuth)
				}
				if got := h.Get("X-Goog-User-Project"); got != "" {
					t.Errorf("request %d: X-Goog-User-Project = %q, want it not forwarded", i, got)
				}
				if got := h.Get("X-Goog-Api-Client"); got != "genai-py/1.0" {
					t.Errorf("request %d: X-Goog-Api-Client = %q, want it forwarded", i, got)
				}
			}
		})
	}
}

// Operator-configured provider headers still fill in on the native path, and
// a configured credential still wins over them.
func TestNativeGenAI_ProviderHeadersStillApply(t *testing.T) {
	var captured http.Header
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		captured = r.Header.Clone()
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{}`))
	}))
	defer server.Close()

	p := &Provider{
		id:           "native-test",
		baseURL:      server.URL,
		apiKey:       "provider-key",
		nativeClient: common.NewNativeRelayClient(server.Client().Transport, 10*time.Second),
		semaphore:    make(chan struct{}, 1),
		headers: map[string]string{
			"X-Operator-Tag": "configured",
			"X-Goog-Api-Key": "configured-header-key",
		},
	}
	if _, _, err := p.GenerateContent(context.Background(), "gemini-1.5-pro", []byte(`{}`), nil); err != nil {
		t.Fatalf("GenerateContent() error = %v", err)
	}
	if got := captured.Get("X-Operator-Tag"); got != "configured" {
		t.Errorf("X-Operator-Tag = %q, want the configured header", got)
	}
	if got := captured.Get("X-Goog-Api-Key"); got != "provider-key" {
		t.Errorf("X-Goog-Api-Key = %q, want the provider key", got)
	}
}
