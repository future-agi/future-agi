package gemini

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/gauth"
)

type vertexLockedLogBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *vertexLockedLogBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *vertexLockedLogBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

func captureGeminiLogs(t *testing.T) func() string {
	t.Helper()
	buf := &vertexLockedLogBuffer{}
	old := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(buf, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() { slog.SetDefault(old) })
	return buf.String
}

func newVertexMetadataServer(t *testing.T, nextToken func(hit int32) string) (*httptest.Server, *atomic.Int32) {
	t.Helper()
	t.Setenv("GOOGLE_APPLICATION_CREDENTIALS", "")
	var hits atomic.Int32
	meta := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Metadata-Flavor") != "Google" {
			t.Errorf("metadata request missing Google Metadata-Flavor header")
			w.WriteHeader(http.StatusForbidden)
			return
		}
		tok := nextToken(hits.Add(1))
		w.Header().Set("Content-Type", "application/json")
		_, _ = fmt.Fprintf(w, `{"access_token":%q,"expires_in":3600}`, tok)
	}))
	t.Cleanup(meta.Close)
	t.Setenv("GCE_METADATA_HOST", meta.Listener.Addr().String())
	return meta, &hits
}

func newVertexProviderWithMetadata(t *testing.T, upstream *httptest.Server) *Provider {
	t.Helper()
	tp, err := gauth.NewTokenProvider("", gauth.ScopeCloudPlatform)
	if err != nil {
		t.Fatalf("gauth.NewTokenProvider: %v", err)
	}
	p, err := New("vertex-oauth-test", config.ProviderConfig{
		BaseURL: "http://us-central1-aiplatform.googleapis.com",
		Headers: map[string]string{
			"x-gcp-project":  "proj-1",
			"x-gcp-location": "us-central1",
		},
		DialContext: func(ctx context.Context, network, _ string) (net.Conn, error) {
			return (&net.Dialer{}).DialContext(ctx, network, upstream.Listener.Addr().String())
		},
	})
	if err != nil {
		t.Fatalf("gemini.New: %v", err)
	}
	p.tokenProvider = tp
	return p
}

func assertWithheldRejection(t *testing.T, err error, wantStatus int, logs string, forbidden ...string) {
	t.Helper()
	if err == nil {
		t.Fatalf("expected error, got nil")
	}
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) {
		t.Fatalf("error %T is not *models.APIError", err)
	}
	want := models.UpstreamRejection(wantStatus)
	if apiErr.Status != want.Status || apiErr.Type != want.Type || apiErr.Code != want.Code || apiErr.Message != want.Message {
		t.Errorf("got APIError{Status:%d Type:%q Code:%q Message:%q}, want %+v",
			apiErr.Status, apiErr.Type, apiErr.Code, apiErr.Message, *want)
	}
	for _, piece := range forbidden {
		if piece == "" {
			continue
		}
		if strings.Contains(apiErr.Message, piece) || strings.Contains(apiErr.Error(), piece) {
			t.Errorf("returned error leaked forbidden piece %q", piece)
		}
		if strings.Contains(logs, piece) {
			t.Errorf("slog output leaked forbidden piece %q", piece)
		}
	}
	if !strings.Contains(logs, "gemini: upstream error body withheld") {
		t.Errorf("expected withheld warning in logs, got %q", logs)
	}
}

func TestVertexOAuthErrorOmittedAcrossEncodings(t *testing.T) {
	const (
		token         = "ya29.a0VertexOAuth&Alpha/001+Secret=Val"
		upstreamNoise = "upstream-diagnostic-marker-991"
	)
	escapedJSON := strings.ReplaceAll(token, "&", `\u0026`)
	slashEscaped := strings.ReplaceAll(token, "/", `\/`)
	unicodeEscaped := `\u0079` + token[1:]
	queryEscaped := url.QueryEscape(token)
	pathEscaped := url.PathEscape(token)
	prefixCrossing500 := strings.Repeat("z", 490) + token + strings.Repeat("y", 40)

	cases := []struct {
		name       string
		httpStatus int
		body       string
		wantStatus int
		forbidden  []string
	}{
		{
			name:       "verbatim JSON message",
			httpStatus: http.StatusUnauthorized,
			body:       fmt.Sprintf(`{"error":{"code":401,"message":"invalid token %s (%s)","status":"UNAUTHENTICATED"}}`, token, upstreamNoise),
			wantStatus: http.StatusUnauthorized,
			forbidden:  []string{token, upstreamNoise},
		},
		{
			name:       "bearer prefixed JSON message",
			httpStatus: http.StatusUnauthorized,
			body:       fmt.Sprintf(`{"error":{"code":401,"message":"rejected Authorization: Bearer %s (%s)","status":"UNAUTHENTICATED"}}`, token, upstreamNoise),
			wantStatus: http.StatusUnauthorized,
			forbidden:  []string{token, upstreamNoise},
		},
		{
			name:       "encoding/json escaped ampersand",
			httpStatus: http.StatusBadRequest,
			body:       fmt.Sprintf(`{"error":{"code":400,"message":"bad credential %s (%s)","status":"INVALID_ARGUMENT"}}`, escapedJSON, upstreamNoise),
			wantStatus: http.StatusBadRequest,
			forbidden:  []string{token, escapedJSON, upstreamNoise},
		},
		{
			name:       "arbitrary unicode JSON escape",
			httpStatus: http.StatusForbidden,
			body:       fmt.Sprintf(`{"error":{"code":403,"message":"denied %s (%s)","status":"PERMISSION_DENIED"}}`, unicodeEscaped, upstreamNoise),
			wantStatus: http.StatusForbidden,
			forbidden:  []string{token, unicodeEscaped, upstreamNoise},
		},
		{
			name:       "JSON array wrapped error with unicode escape",
			httpStatus: http.StatusUnauthorized,
			body:       fmt.Sprintf(`[{"error":{"code":401,"message":"array denied %s (%s)","status":"UNAUTHENTICATED"}}]`, unicodeEscaped, upstreamNoise),
			wantStatus: http.StatusUnauthorized,
			forbidden:  []string{token, unicodeEscaped, upstreamNoise},
		},
		{
			name:       "slash escaped in non-JSON body",
			httpStatus: http.StatusBadGateway,
			body:       fmt.Sprintf("proxy rejected %s (%s)", slashEscaped, upstreamNoise),
			wantStatus: http.StatusBadGateway,
			forbidden:  []string{token, slashEscaped, upstreamNoise},
		},
		{
			name:       "query percent-encoded in non-JSON body",
			httpStatus: http.StatusBadRequest,
			body:       fmt.Sprintf("invalid token=%s (%s)", queryEscaped, upstreamNoise),
			wantStatus: http.StatusBadRequest,
			forbidden:  []string{token, queryEscaped, upstreamNoise},
		},
		{
			name:       "path percent-encoded in non-JSON body",
			httpStatus: http.StatusBadRequest,
			body:       fmt.Sprintf("rejected %s (%s)", pathEscaped, upstreamNoise),
			wantStatus: http.StatusBadRequest,
			forbidden:  []string{token, pathEscaped, upstreamNoise},
		},
		{
			name:       "non-JSON body crossing 500-byte excerpt boundary",
			httpStatus: http.StatusInternalServerError,
			body:       prefixCrossing500,
			wantStatus: http.StatusInternalServerError,
			forbidden:  []string{token, token[:10], "zzzzzzzzzz"},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			logs := captureGeminiLogs(t)
			newVertexMetadataServer(t, func(int32) string { return token })

			var sawAuth atomic.Value
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				sawAuth.Store(r.Header.Get("Authorization"))
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(tc.httpStatus)
				_, _ = io.WriteString(w, tc.body)
			}))
			defer upstream.Close()

			p := newVertexProviderWithMetadata(t, upstream)
			_, err := p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
				Model:    "gemini-2.5-flash",
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
			})

			if got, _ := sawAuth.Load().(string); got != "Bearer "+token {
				t.Fatalf("upstream Authorization = %q, want %q", got, "Bearer "+token)
			}
			assertWithheldRejection(t, err, tc.wantStatus, logs(), tc.forbidden...)
		})
	}
}

func TestVertexOAuthErrorOmittedAcrossAllProviderMethods(t *testing.T) {
	const (
		token1        = "ya29.a0VertexMethodToken/One-0001"
		token2        = "ya29.a0VertexMethodToken/Two-0002"
		upstreamNoise = "vertex-method-detail-marker"
	)

	t.Run("stream pre-stream HTTP 401 and token invalidation", func(t *testing.T) {
		logs := captureGeminiLogs(t)
		_, metaHits := newVertexMetadataServer(t, func(hit int32) string {
			if hit == 1 {
				return token1
			}
			return token2
		})

		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			tok := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = fmt.Fprintf(w, `{"error":{"code":401,"message":"stream rejected %s (%s)","status":"UNAUTHENTICATED"}}`, tok, upstreamNoise)
		}))
		defer upstream.Close()

		p := newVertexProviderWithMetadata(t, upstream)
		req := &models.ChatCompletionRequest{
			Model:    "gemini-2.5-flash",
			Stream:   true,
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
		}

		for i, wantTok := range []string{token1, token2} {
			chunks, errs := p.StreamChatCompletion(context.Background(), req)
			for range chunks {
			}
			err := <-errs
			assertWithheldRejection(t, err, http.StatusUnauthorized, logs(), wantTok, upstreamNoise)
			if i == 0 && metaHits.Load() != 1 {
				t.Fatalf("metadata hits after first call = %d, want 1", metaHits.Load())
			}
		}
		if metaHits.Load() != 2 {
			t.Fatalf("metadata hits after 401 invalidation = %d, want 2", metaHits.Load())
		}
	})

	t.Run("stream mid-stream SSE error event", func(t *testing.T) {
		logs := captureGeminiLogs(t)
		_, metaHits := newVertexMetadataServer(t, func(hit int32) string {
			if hit == 1 {
				return token1
			}
			return token2
		})

		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			tok := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(http.StatusOK)
			_, _ = io.WriteString(w, "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"partial\"}]}}]}\n\n")
			_, _ = fmt.Fprintf(w, "data: {\"error\":{\"code\":401,\"message\":\"midstream revoked %s (%s)\",\"status\":\"UNAUTHENTICATED\"}}\n\n", tok, upstreamNoise)
		}))
		defer upstream.Close()

		p := newVertexProviderWithMetadata(t, upstream)
		chunks, errs := p.StreamChatCompletion(context.Background(), &models.ChatCompletionRequest{
			Model:    "gemini-2.5-flash",
			Stream:   true,
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
		})
		gotChunks := 0
		for range chunks {
			gotChunks++
		}
		err := <-errs
		if gotChunks != 1 {
			t.Errorf("got %d chunks before mid-stream error, want 1", gotChunks)
		}
		assertWithheldRejection(t, err, http.StatusUnauthorized, logs(), token1, upstreamNoise)
		if got := p.tokenProvider.Token(); got != token2 || metaHits.Load() != 2 {
			t.Errorf("mid-stream 401 did not invalidate token: next token=%q hits=%d", got, metaHits.Load())
		}
	})

	t.Run("single embedding", func(t *testing.T) {
		logs := captureGeminiLogs(t)
		_, metaHits := newVertexMetadataServer(t, func(hit int32) string {
			if hit == 1 {
				return token1
			}
			return token2
		})
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			tok := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = fmt.Fprintf(w, `{"error":{"code":401,"message":"embed rejected %s (%s)","status":"UNAUTHENTICATED"}}`, tok, upstreamNoise)
		}))
		defer upstream.Close()

		p := newVertexProviderWithMetadata(t, upstream)
		_, err := p.CreateEmbedding(context.Background(), &models.EmbeddingRequest{
			Model: "text-embedding-004",
			Input: json.RawMessage(`"hello"`),
		})
		assertWithheldRejection(t, err, http.StatusUnauthorized, logs(), token1, upstreamNoise)
		if got := p.tokenProvider.Token(); got != token2 || metaHits.Load() != 2 {
			t.Errorf("embedding 401 did not invalidate token: next token=%q hits=%d", got, metaHits.Load())
		}
	})

	t.Run("batch embedding", func(t *testing.T) {
		logs := captureGeminiLogs(t)
		newVertexMetadataServer(t, func(int32) string { return token1 })
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			tok := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusForbidden)
			_, _ = fmt.Fprintf(w, `{"error":{"code":403,"message":"batch embed denied %s (%s)","status":"PERMISSION_DENIED"}}`, tok, upstreamNoise)
		}))
		defer upstream.Close()

		p := newVertexProviderWithMetadata(t, upstream)
		_, err := p.CreateEmbedding(context.Background(), &models.EmbeddingRequest{
			Model: "text-embedding-004",
			Input: json.RawMessage(`["hello","world"]`),
		})
		assertWithheldRejection(t, err, http.StatusForbidden, logs(), token1, upstreamNoise)
	})

	t.Run("image generation", func(t *testing.T) {
		logs := captureGeminiLogs(t)
		_, metaHits := newVertexMetadataServer(t, func(hit int32) string {
			if hit == 1 {
				return token1
			}
			return token2
		})
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			tok := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = fmt.Fprintf(w, `{"error":{"code":401,"message":"image rejected %s (%s)","status":"UNAUTHENTICATED"}}`, tok, upstreamNoise)
		}))
		defer upstream.Close()

		p := newVertexProviderWithMetadata(t, upstream)
		_, err := p.CreateImage(context.Background(), &models.ImageRequest{
			Model:  "imagen-3.0-generate-001",
			Prompt: "a lighthouse",
		})
		assertWithheldRejection(t, err, http.StatusUnauthorized, logs(), token1, upstreamNoise)
		if got := p.tokenProvider.Token(); got != token2 || metaHits.Load() != 2 {
			t.Errorf("image 401 did not invalidate token: next token=%q hits=%d", got, metaHits.Load())
		}
	})

	t.Run("speech synthesis", func(t *testing.T) {
		logs := captureGeminiLogs(t)
		_, metaHits := newVertexMetadataServer(t, func(hit int32) string {
			if hit == 1 {
				return token1
			}
			return token2
		})
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			tok := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = fmt.Fprintf(w, `{"error":{"code":401,"message":"speech rejected %s (%s)","status":"UNAUTHENTICATED"}}`, tok, upstreamNoise)
		}))
		defer upstream.Close()

		p := newVertexProviderWithMetadata(t, upstream)
		_, _, err := p.CreateSpeech(context.Background(), &models.SpeechRequest{
			Model:          "gemini-2.5-flash",
			Input:          "hello",
			Voice:          "alloy",
			ResponseFormat: "pcm",
		})
		assertWithheldRejection(t, err, http.StatusUnauthorized, logs(), token1, upstreamNoise)
		if got := p.tokenProvider.Token(); got != token2 || metaHits.Load() != 2 {
			t.Errorf("speech 401 did not invalidate token: next token=%q hits=%d", got, metaHits.Load())
		}
	})

	t.Run("native GenerateContent and StreamGenerateContent discard error bodies", func(t *testing.T) {
		logs := captureGeminiLogs(t)
		newVertexMetadataServer(t, func(int32) string { return token1 })
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			tok := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = fmt.Fprintf(w, `{"error":{"code":401,"message":"native rejected %s (%s)","status":"UNAUTHENTICATED"}}`, tok, upstreamNoise)
		}))
		defer upstream.Close()

		p := newVertexProviderWithMetadata(t, upstream)
		body, status, err := p.GenerateContent(context.Background(), "gemini-2.5-flash", []byte(`{}`), nil)
		if err != nil || status != http.StatusUnauthorized || body != nil {
			t.Fatalf("GenerateContent = (%q, %d, %v), want (nil, 401, nil)", string(body), status, err)
		}

		stream, streamStatus, streamErr := p.StreamGenerateContent(context.Background(), "gemini-2.5-flash", []byte(`{}`), nil)
		if stream != nil || streamStatus != http.StatusUnauthorized {
			t.Fatalf("StreamGenerateContent = (%v, %d, %v), want (nil, 401, rejection)", stream, streamStatus, streamErr)
		}
		var apiErr *models.APIError
		if !errors.As(streamErr, &apiErr) || strings.Contains(apiErr.Message, token1) || strings.Contains(apiErr.Message, upstreamNoise) {
			t.Fatalf("StreamGenerateContent err = %v leaked token or detail", streamErr)
		}
		if strings.Contains(logs(), token1) || strings.Contains(logs(), upstreamNoise) {
			t.Errorf("native logs leaked token or detail: %q", logs())
		}
	})
}

func TestVertexOAuthErrorPreservedWhenTokenNotEchoed(t *testing.T) {
	const (
		token = "ya29.a0VertexControlToken-123456"
		msg   = "context length exceeded for model"
	)
	logs := captureGeminiLogs(t)
	newVertexMetadataServer(t, func(int32) string { return token })

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadRequest)
		_, _ = fmt.Fprintf(w, `{"error":{"code":400,"message":%q,"status":"INVALID_ARGUMENT"}}`, msg)
	}))
	defer upstream.Close()

	p := newVertexProviderWithMetadata(t, upstream)
	_, err := p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model:    "gemini-2.5-flash",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
	})
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) {
		t.Fatalf("expected *models.APIError, got %v", err)
	}
	if apiErr.Status != http.StatusBadRequest || apiErr.Message != msg {
		t.Errorf("got (%d, %q), want (400, %q)", apiErr.Status, apiErr.Message, msg)
	}
	if strings.Contains(logs(), "gemini: upstream error body withheld") {
		t.Errorf("unexpected withheld warning for non-echoing error: %q", logs())
	}
}

func TestVertexOAuthErrorConcurrentTokenRotation(t *testing.T) {
	const (
		token1 = "ya29.a0ConcurrentVertexToken-First-0001"
		token2 = "ya29.a0ConcurrentVertexToken-Second-0002"
	)
	logs := captureGeminiLogs(t)
	_, metaHits := newVertexMetadataServer(t, func(hit int32) string {
		if hit == 1 {
			return token1
		}
		return token2
	})

	req1Arrived := make(chan struct{})
	releaseReq1 := make(chan struct{})
	var releaseOnce sync.Once
	release := func() { releaseOnce.Do(func() { close(releaseReq1) }) }
	defer release()

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		bodyBytes, _ := io.ReadAll(r.Body)
		tok := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
		bodyText := string(bodyBytes)
		if strings.Contains(bodyText, "req-1") {
			close(req1Arrived)
			select {
			case <-releaseReq1:
			case <-r.Context().Done():
				return
			}
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = fmt.Fprintf(w, `{"error":{"code":401,"message":"stale in-flight %s (details-req1)","status":"UNAUTHENTICATED"}}`, tok)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusUnauthorized)
		_, _ = fmt.Fprintf(w, `{"error":{"code":401,"message":"rejected %s (details-other)","status":"UNAUTHENTICATED"}}`, tok)
	}))
	defer upstream.Close()

	p := newVertexProviderWithMetadata(t, upstream)
	makeReq := func(prompt string) *models.ChatCompletionRequest {
		return &models.ChatCompletionRequest{
			Model:    "gemini-2.5-flash",
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(fmt.Sprintf("%q", prompt))}},
		}
	}

	req1ErrCh := make(chan error, 1)
	go func() {
		_, err := p.ChatCompletion(context.Background(), makeReq("req-1"))
		req1ErrCh <- err
	}()
	<-req1Arrived

	// req-2 fails with cached token1 and invalidates it.
	_, err2 := p.ChatCompletion(context.Background(), makeReq("req-2"))
	// req-3 fetches fresh token2 and fails with token2.
	_, err3 := p.ChatCompletion(context.Background(), makeReq("req-3"))

	// Now release req-1 after the provider has rotated past token1.
	release()
	err1 := <-req1ErrCh

	if metaHits.Load() < 2 {
		t.Fatalf("metadata hits = %d, want at least 2 (rotation across concurrent calls)", metaHits.Load())
	}
	capturedLogs := logs()
	assertWithheldRejection(t, err1, http.StatusUnauthorized, capturedLogs, token1, token2, "details-req1")
	assertWithheldRejection(t, err2, http.StatusUnauthorized, capturedLogs, token1, token2, "details-other")
	assertWithheldRejection(t, err3, http.StatusUnauthorized, capturedLogs, token1, token2, "details-other")
}

func TestVertexPartialTokenEchoOmitted(t *testing.T) {
	const token = "ya29.a0AbPartialEchoVertexOAuthToken998877"
	prefix := token[:20]

	for _, tc := range []struct {
		name       string
		httpStatus int
		bodyStatus string
		wantStatus int
	}{
		{"HTTP 401 with validation status", http.StatusUnauthorized, "INVALID_ARGUMENT", http.StatusBadRequest},
		{"HTTP 403 with unknown status", http.StatusForbidden, "UNKNOWN", http.StatusBadGateway},
		{"HTTP 400 with refusal status", http.StatusBadRequest, "PERMISSION_DENIED", http.StatusForbidden},
	} {
		t.Run(tc.name, func(t *testing.T) {
			logs := captureGeminiLogs(t)
			p := &Provider{vertexAI: true}
			body := fmt.Sprintf(`{"error":{"message":"upstream detail %s...","status":%q}}`, prefix, tc.bodyStatus)
			err := p.parseError(tc.httpStatus, []byte(body), token)
			assertWithheldRejection(t, err, tc.wantStatus, logs(), "upstream detail", prefix, token)
		})
	}

	t.Run("large diagnostic keeps HTTP fallback", func(t *testing.T) {
		logs := captureGeminiLogs(t)
		p := &Provider{vertexAI: true}
		body := fmt.Sprintf(`{"error":{"message":"%s","status":"NOT_FOUND"}}`, strings.Repeat("x", maxVertexErrorInspectionBytes))
		err := p.parseError(http.StatusBadRequest, []byte(body), token)
		assertWithheldRejection(t, err, http.StatusBadRequest, logs(), prefix, token)
	})

	t.Run("401 json ending in ellipsis", func(t *testing.T) {
		logs := captureGeminiLogs(t)
		newVertexMetadataServer(t, func(int32) string { return token })
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = fmt.Fprintf(w, `{"error":{"code":401,"message":"invalid token %s...","status":"UNAUTHENTICATED"}}`, prefix)
		}))
		defer upstream.Close()

		p := newVertexProviderWithMetadata(t, upstream)
		_, err := p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
			Model:    "gemini-2.5-flash",
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
		})
		assertWithheldRejection(t, err, http.StatusUnauthorized, logs(), prefix, token)
	})

	t.Run("non-json 401 stopping at prefix", func(t *testing.T) {
		logs := captureGeminiLogs(t)
		newVertexMetadataServer(t, func(int32) string { return token })
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "text/plain")
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = fmt.Fprintf(w, "unauthorized: %s", prefix)
		}))
		defer upstream.Close()

		p := newVertexProviderWithMetadata(t, upstream)
		_, err := p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
			Model:    "gemini-2.5-flash",
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
		})
		assertWithheldRejection(t, err, http.StatusUnauthorized, logs(), prefix, token)
	})

	t.Run("mid-stream UNAUTHENTICATED with prefix", func(t *testing.T) {
		logs := captureGeminiLogs(t)
		newVertexMetadataServer(t, func(int32) string { return token })
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(http.StatusOK)
			_, _ = io.WriteString(w, "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"ok\"}]}}]}\n\n")
			_, _ = fmt.Fprintf(w, "data: {\"error\":{\"code\":401,\"message\":\"revoked %s...\",\"status\":\"UNAUTHENTICATED\"}}\n\n", prefix)
		}))
		defer upstream.Close()

		p := newVertexProviderWithMetadata(t, upstream)
		chunks, errs := p.StreamChatCompletion(context.Background(), &models.ChatCompletionRequest{
			Model:    "gemini-2.5-flash",
			Stream:   true,
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
		})
		for range chunks {
		}
		err := <-errs
		assertWithheldRejection(t, err, http.StatusUnauthorized, logs(), prefix, token)
	})
}

func TestVertexConfiguredAuthorizationHeaderErrorOmitted(t *testing.T) {
	const (
		headerToken   = "ya29.a0ConfiguredHeaderOverrideToken6655"
		upstreamNoise = "vertex-header-override-detail-9091"
	)

	newHeaderProvider := func(t *testing.T, upstream *httptest.Server) *Provider {
		t.Helper()
		p, err := New("vertex-header-auth", config.ProviderConfig{
			BaseURL: "http://us-central1-aiplatform.googleapis.com",
			Headers: map[string]string{
				"x-gcp-project":  "proj-1",
				"x-gcp-location": "us-central1",
				"Authorization":  "Bearer " + headerToken,
			},
			DialContext: func(ctx context.Context, network, _ string) (net.Conn, error) {
				return (&net.Dialer{}).DialContext(ctx, network, upstream.Listener.Addr().String())
			},
		})
		if err != nil {
			t.Fatalf("gemini.New: %v", err)
		}
		return p
	}

	echoHandler := func(w http.ResponseWriter, r *http.Request) {
		tok := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusUnauthorized)
		_, _ = fmt.Fprintf(w, `{"error":{"code":401,"message":"header token rejected %s (%s)","status":"UNAUTHENTICATED"}}`, tok, upstreamNoise)
	}

	t.Run("chat", func(t *testing.T) {
		logs := captureGeminiLogs(t)
		upstream := httptest.NewServer(http.HandlerFunc(echoHandler))
		defer upstream.Close()
		p := newHeaderProvider(t, upstream)
		_, err := p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
			Model:    "gemini-2.5-flash",
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
		})
		assertWithheldRejection(t, err, http.StatusUnauthorized, logs(), headerToken, upstreamNoise)
	})

	t.Run("stream", func(t *testing.T) {
		logs := captureGeminiLogs(t)
		upstream := httptest.NewServer(http.HandlerFunc(echoHandler))
		defer upstream.Close()
		p := newHeaderProvider(t, upstream)
		chunks, errs := p.StreamChatCompletion(context.Background(), &models.ChatCompletionRequest{
			Model:    "gemini-2.5-flash",
			Stream:   true,
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
		})
		for range chunks {
		}
		assertWithheldRejection(t, <-errs, http.StatusUnauthorized, logs(), headerToken, upstreamNoise)
	})

	t.Run("embeddings", func(t *testing.T) {
		logs := captureGeminiLogs(t)
		upstream := httptest.NewServer(http.HandlerFunc(echoHandler))
		defer upstream.Close()
		p := newHeaderProvider(t, upstream)
		_, err := p.CreateEmbedding(context.Background(), &models.EmbeddingRequest{
			Model: "text-embedding-004",
			Input: json.RawMessage(`"hello"`),
		})
		assertWithheldRejection(t, err, http.StatusUnauthorized, logs(), headerToken, upstreamNoise)
	})

	t.Run("image", func(t *testing.T) {
		logs := captureGeminiLogs(t)
		upstream := httptest.NewServer(http.HandlerFunc(echoHandler))
		defer upstream.Close()
		p := newHeaderProvider(t, upstream)
		_, err := p.CreateImage(context.Background(), &models.ImageRequest{
			Model:  "imagen-3.0-generate-001",
			Prompt: "a lighthouse",
		})
		assertWithheldRejection(t, err, http.StatusUnauthorized, logs(), headerToken, upstreamNoise)
	})

	t.Run("speech", func(t *testing.T) {
		logs := captureGeminiLogs(t)
		upstream := httptest.NewServer(http.HandlerFunc(echoHandler))
		defer upstream.Close()
		p := newHeaderProvider(t, upstream)
		_, _, err := p.CreateSpeech(context.Background(), &models.SpeechRequest{
			Model:          "gemini-2.5-flash",
			Input:          "hello",
			Voice:          "alloy",
			ResponseFormat: "pcm",
		})
		assertWithheldRejection(t, err, http.StatusUnauthorized, logs(), headerToken, upstreamNoise)
	})
}
