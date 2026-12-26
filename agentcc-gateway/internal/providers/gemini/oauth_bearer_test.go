package gemini

import (
	"context"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func newGeminiDialProvider(t *testing.T, upstream *httptest.Server, apiKey string, oauthBearer bool, headers map[string]string) *Provider {
	t.Helper()
	p, err := New("gemini-oauth-test", config.ProviderConfig{
		BaseURL:     "http://generativelanguage.googleapis.com",
		APIKey:      apiKey,
		OAuthBearer: oauthBearer,
		Headers:     headers,
		DialContext: func(ctx context.Context, network, _ string) (net.Conn, error) {
			return (&net.Dialer{}).DialContext(ctx, network, upstream.Listener.Addr().String())
		},
	})
	if err != nil {
		t.Fatalf("gemini.New: %v", err)
	}
	t.Cleanup(func() { _ = p.Close() })
	return p
}

func TestGeminiOAuthBearer_UsesAuthorizationHeaderWithoutAPIKeyHeader(t *testing.T) {
	const token = "ya29.oauth-test-token-123456"

	var mu sync.Mutex
	type recorded struct {
		path string
		hdr  http.Header
	}
	var reqs []recorded

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		reqs = append(reqs, recorded{path: r.URL.Path, hdr: r.Header.Clone()})
		mu.Unlock()

		switch {
		case strings.Contains(r.URL.Path, ":streamGenerateContent"):
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = w.Write([]byte("data: {\"candidates\":[{\"content\":{\"parts\":[{\"text\":\"hi\"}]},\"finishReason\":\"STOP\"}]}\n\n"))
		case strings.Contains(r.URL.Path, ":embedContent"):
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"embedding":{"values":[0.1,0.2]}}`))
		default:
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"candidates":[{"content":{"parts":[{"text":"ok"}]},"finishReason":"STOP"}]}`))
		}
	}))
	defer upstream.Close()

	// Include x-goog-api-key in provider headers to confirm OAuth mode strips it on chat and native paths.
	p := newGeminiDialProvider(t, upstream, token, true, map[string]string{
		"X-Goog-Api-Key": "must-not-be-sent",
	})
	if p.vertexAI {
		t.Fatal("expected generativelanguage.googleapis.com provider to have vertexAI=false")
	}

	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()

	chatReq := &models.ChatCompletionRequest{
		Model:    "gemini-2.5-flash",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
	}
	if _, err := p.ChatCompletion(ctx, chatReq); err != nil {
		t.Fatalf("ChatCompletion: %v", err)
	}

	chunks, errs := p.StreamChatCompletion(ctx, chatReq)
	for range chunks {
	}
	for err := range errs {
		if err != nil {
			t.Fatalf("StreamChatCompletion: %v", err)
		}
	}

	// Build a clean OAuth provider without configured x-goog-api-key for embedding.
	embedProvider := newGeminiDialProvider(t, upstream, token, true, nil)
	if _, err := embedProvider.CreateEmbedding(ctx, &models.EmbeddingRequest{
		Model: "text-embedding-004",
		Input: json.RawMessage(`"hello world"`),
	}); err != nil {
		t.Fatalf("CreateEmbedding: %v", err)
	}

	callerHeaders := map[string]string{
		"X-Goog-Api-Key": "caller-key-must-not-be-sent",
		"Authorization":  "Bearer caller-token-must-not-be-sent",
	}
	if _, status, _, err := p.GenerateContent(ctx, "gemini-2.5-flash", []byte(`{"contents":[]}`), callerHeaders); err != nil || status != http.StatusOK {
		t.Fatalf("GenerateContent: status=%d err=%v", status, err)
	}

	stream, status, err := p.StreamGenerateContent(ctx, "gemini-2.5-flash", []byte(`{"contents":[]}`), callerHeaders)
	if err != nil || status != http.StatusOK {
		t.Fatalf("StreamGenerateContent: status=%d err=%v", status, err)
	}
	_, _ = io.Copy(io.Discard, stream)
	_ = stream.Close()

	mu.Lock()
	defer mu.Unlock()
	if len(reqs) != 5 {
		t.Fatalf("got %d upstream requests, want 5", len(reqs))
	}
	wantAuth := "Bearer " + token
	for _, r := range reqs {
		if got := r.hdr.Get("Authorization"); got != wantAuth {
			t.Errorf("%s: Authorization = %q, want %q", r.path, got, wantAuth)
		}
		if got := r.hdr.Get("x-goog-api-key"); got != "" {
			t.Errorf("%s: x-goog-api-key = %q, want empty", r.path, got)
		}
	}
}

func TestGeminiOAuthBearerFalse_KeepsAPIKeyHeader(t *testing.T) {
	const apiKey = "AIza-api-key-test"

	var mu sync.Mutex
	var reqs []http.Header

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		reqs = append(reqs, r.Header.Clone())
		mu.Unlock()
		switch {
		case strings.Contains(r.URL.Path, ":streamGenerateContent"):
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = w.Write([]byte("data: {\"candidates\":[{\"content\":{\"parts\":[{\"text\":\"hi\"}]},\"finishReason\":\"STOP\"}]}\n\n"))
		case strings.Contains(r.URL.Path, ":embedContent"):
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"embedding":{"values":[0.1,0.2]}}`))
		default:
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"candidates":[{"content":{"parts":[{"text":"ok"}]},"finishReason":"STOP"}]}`))
		}
	}))
	defer upstream.Close()

	p := newGeminiDialProvider(t, upstream, apiKey, false, nil)
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()

	chatReq := &models.ChatCompletionRequest{
		Model:    "gemini-2.5-flash",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
	}
	if _, err := p.ChatCompletion(ctx, chatReq); err != nil {
		t.Fatalf("ChatCompletion: %v", err)
	}
	chunks, errs := p.StreamChatCompletion(ctx, chatReq)
	for range chunks {
	}
	for err := range errs {
		if err != nil {
			t.Fatalf("StreamChatCompletion: %v", err)
		}
	}
	if _, err := p.CreateEmbedding(ctx, &models.EmbeddingRequest{
		Model: "text-embedding-004",
		Input: json.RawMessage(`"hello world"`),
	}); err != nil {
		t.Fatalf("CreateEmbedding: %v", err)
	}
	if _, status, _, err := p.GenerateContent(ctx, "gemini-2.5-flash", []byte(`{"contents":[]}`), nil); err != nil || status != http.StatusOK {
		t.Fatalf("GenerateContent: status=%d err=%v", status, err)
	}
	stream, status, err := p.StreamGenerateContent(ctx, "gemini-2.5-flash", []byte(`{"contents":[]}`), nil)
	if err != nil || status != http.StatusOK {
		t.Fatalf("StreamGenerateContent: status=%d err=%v", status, err)
	}
	_, _ = io.Copy(io.Discard, stream)
	_ = stream.Close()

	mu.Lock()
	defer mu.Unlock()
	if len(reqs) != 5 {
		t.Fatalf("got %d upstream requests, want 5", len(reqs))
	}
	for i, hdr := range reqs {
		if got := hdr.Get("x-goog-api-key"); got != apiKey {
			t.Errorf("request %d: x-goog-api-key = %q, want %q", i, got, apiKey)
		}
		if got := hdr.Get("Authorization"); got != "" {
			t.Errorf("request %d: Authorization = %q, want empty", i, got)
		}
	}
}

func TestGeminiOAuthBearer_RedactsTokenInErrorsAndStripsOnRedirect(t *testing.T) {
	const token = "ya29.secret-oauth-token-redact-me"

	var targetAuth string
	target := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		targetAuth = r.Header.Get("Authorization")
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"candidates":[{"content":{"parts":[{"text":"ok"}]},"finishReason":"STOP"}]}`))
	}))
	defer target.Close()

	redirecting := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, target.URL+"/v1beta/models/gemini-2.5-flash:generateContent", http.StatusTemporaryRedirect)
	}))
	defer redirecting.Close()

	pRedirect, err := New("gemini-oauth-redirect", config.ProviderConfig{
		BaseURL:     redirecting.URL,
		APIKey:      token,
		OAuthBearer: true,
	})
	if err != nil {
		t.Fatalf("gemini.New(redirect): %v", err)
	}
	t.Cleanup(func() { _ = pRedirect.Close() })

	if _, err := pRedirect.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model:    "gemini-2.5-flash",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
	}); err != nil {
		t.Fatalf("redirected ChatCompletion: %v", err)
	}
	if targetAuth != "" {
		t.Fatalf("cross-origin redirect leaked Authorization header: %q", targetAuth)
	}

	errSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusUnauthorized)
		_, _ = w.Write([]byte(`{"error":{"status":"UNAUTHENTICATED","message":"invalid token ` + token + `"}}`))
	}))
	defer errSrv.Close()

	pErr := newGeminiDialProvider(t, errSrv, token, true, nil)
	_, err = pErr.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model:    "gemini-2.5-flash",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
	})
	if err == nil {
		t.Fatal("expected error from 401 upstream")
	}
	if strings.Contains(err.Error(), token) {
		t.Fatalf("error leaked OAuth token: %v", err)
	}
}

func TestGeminiOAuthBearer_WithholdsAuthAndOversizedErrorBodies(t *testing.T) {
	const token = "ya29.oauth-withhold-token-987654"
	cases := []struct {
		name       string
		status     int
		body       string
		wantStatus int
		forbid     string
	}{
		{
			name:       "unauthorized",
			status:     http.StatusUnauthorized,
			body:       `{"error":{"status":"UNAUTHENTICATED","message":"upstream secret detail 401"}}`,
			wantStatus: http.StatusUnauthorized,
			forbid:     "upstream secret detail 401",
		},
		{
			name:       "forbidden",
			status:     http.StatusForbidden,
			body:       `{"error":{"status":"PERMISSION_DENIED","message":"upstream secret detail 403"}}`,
			wantStatus: http.StatusForbidden,
			forbid:     "upstream secret detail 403",
		},
		{
			name:       "oversized_error_body",
			status:     http.StatusBadRequest,
			body:       `{"error":{"status":"INVALID_ARGUMENT","message":"oversized marker ` + strings.Repeat("x", maxVertexErrorInspectionBytes+1024) + `"}}`,
			wantStatus: http.StatusBadRequest,
			forbid:     "oversized marker",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			errSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(tc.status)
				_, _ = w.Write([]byte(tc.body))
			}))
			defer errSrv.Close()

			p := newGeminiDialProvider(t, errSrv, token, true, nil)
			if p.vertexAI {
				t.Fatal("expected generativelanguage.googleapis.com provider to have vertexAI=false")
			}
			_, err := p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
				Model:    "gemini-2.5-flash",
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
			})
			if err == nil {
				t.Fatalf("expected error for status %d", tc.status)
			}
			if strings.Contains(err.Error(), tc.forbid) {
				t.Fatalf("error leaked upstream body text %q: %v", tc.forbid, err)
			}
			want := models.UpstreamRejection(tc.wantStatus).Message
			if !strings.Contains(err.Error(), want) {
				t.Fatalf("error = %q, want gateway-owned message %q", err.Error(), want)
			}
		})
	}
}
