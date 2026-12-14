package server

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	auditpkg "github.com/futureagi/agentcc-gateway/internal/audit"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	auditplugin "github.com/futureagi/agentcc-gateway/internal/plugins/audit"
	"github.com/futureagi/agentcc-gateway/internal/plugins/logging"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

type vertexTestLockedBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *vertexTestLockedBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *vertexTestLockedBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

type vertexTestAuditSink struct {
	mu     sync.Mutex
	events []*auditpkg.Event
	raw    bytes.Buffer
}

func (s *vertexTestAuditSink) Write(events []*auditpkg.Event) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	enc := json.NewEncoder(&s.raw)
	for _, e := range events {
		s.events = append(s.events, e)
		if err := enc.Encode(e); err != nil {
			return err
		}
	}
	return nil
}

func (s *vertexTestAuditSink) Close() error { return nil }

func (s *vertexTestAuditSink) Snapshot() (string, []*auditpkg.Event) {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := make([]*auditpkg.Event, len(s.events))
	copy(out, s.events)
	return s.raw.String(), out
}

func captureVertexTestLogs(t *testing.T) func() string {
	t.Helper()
	buf := &vertexTestLockedBuffer{}
	old := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(buf, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() { slog.SetDefault(old) })
	return buf.String
}

type vertexTestEnv struct {
	gatewayURL    string
	client        *http.Client
	logs          func() string
	auditSink     *vertexTestAuditSink
	loggingPlugin *logging.Plugin
	auditLogger   *auditpkg.Logger
}

func (e *vertexTestEnv) drainLogsAndAudit() (string, string) {
	e.loggingPlugin.Close()
	e.auditLogger.Close()
	auditText, _ := e.auditSink.Snapshot()
	return e.logs(), auditText
}

func newVertexTestGateway(t *testing.T, bearerToken string, upstreamHandler http.HandlerFunc) *vertexTestEnv {
	t.Helper()
	return newVertexTestGatewayWithHeaders(t, bearerToken, nil, upstreamHandler)
}

func newVertexTestGatewayWithHeaders(t *testing.T, bearerToken string, extraHeaders map[string]string, upstreamHandler http.HandlerFunc) *vertexTestEnv {
	t.Helper()
	// Install slog capture first so LIFO t.Cleanup restores slog.Default()
	// after the gateway, logging plugin, and audit logger have drained.
	logs := captureVertexTestLogs(t)

	upstream := httptest.NewServer(upstreamHandler)
	t.Cleanup(upstream.Close)

	auditSink := &vertexTestAuditSink{}
	auditLogger := auditpkg.NewLoggerWithSinks([]auditpkg.Sink{auditSink}, nil, auditpkg.SeverityInfo, 64)
	t.Cleanup(auditLogger.Close)
	ap := auditplugin.New(auditLogger, true)

	lp := logging.New(config.RequestLoggingConfig{
		Enabled:    true,
		BufferSize: 64,
		Workers:    1,
	}, nil)
	t.Cleanup(lp.Close)

	headers := map[string]string{
		"x-gcp-project":  "proj-vertex",
		"x-gcp-location": "us-central1",
	}
	for k, v := range extraHeaders {
		headers[k] = v
	}

	cfg := config.DefaultConfig()
	// Register a Vertex AI provider with a bearer token that is NOT added to
	// models.AddConfigSecrets or rc.AddLogSecrets, matching per-request OAuth
	// access tokens minted dynamically by gauth.TokenProvider.
	cfg.Providers["vertex"] = config.ProviderConfig{
		BaseURL:   "http://us-central1-aiplatform.googleapis.com",
		APIKey:    bearerToken,
		APIFormat: "gemini",
		Headers:   headers,
		Models: []string{"vertex-gemini"},
		DialContext: func(ctx context.Context, network, _ string) (net.Conn, error) {
			return (&net.Dialer{}).DialContext(ctx, network, upstream.Listener.Addr().String())
		},
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("providers.NewRegistry: %v", err)
	}
	t.Cleanup(func() { _ = registry.Close() })

	srv := New(cfg, "", registry, pipeline.NewEngine(lp, ap), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)

	gw := httptest.NewServer(srv.httpServer.Handler)
	t.Cleanup(gw.Close)

	client := gw.Client()
	client.Timeout = 5 * time.Second
	return &vertexTestEnv{
		gatewayURL:    gw.URL,
		client:        client,
		logs:          logs,
		auditSink:     auditSink,
		loggingPlugin: lp,
		auditLogger:   auditLogger,
	}
}

func postVertexGateway(t *testing.T, env *vertexTestEnv, path, body string) (int, string) {
	t.Helper()
	resp, err := env.client.Post(env.gatewayURL+path, "application/json", strings.NewReader(body))
	if err != nil {
		t.Fatalf("POST %s: %v", path, err)
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatalf("read response body for %s: %v", path, err)
	}
	return resp.StatusCode, string(raw)
}

func assertNoSecretInResponseOrLogs(t *testing.T, respBody, slogText, auditText string, forbidden ...string) {
	t.Helper()
	for _, piece := range forbidden {
		if piece == "" {
			continue
		}
		if strings.Contains(respBody, piece) {
			t.Errorf("HTTP response body leaked %q: %s", piece, respBody)
		}
		if strings.Contains(slogText, piece) {
			t.Errorf("slog / request.trace logs leaked %q", piece)
		}
		if strings.Contains(auditText, piece) {
			t.Errorf("audit event stream leaked %q", piece)
		}
	}
}

// End-to-end HTTP tests through server.New with real logging and audit plugins
// proving that upstream Vertex errors echoing the per-request bearer token are
// withheld from HTTP responses, operator slog output, request.trace logs, and
// audit events across every gateway route that calls the Vertex provider.
func TestGatewayHTTP_VertexTokenErrorOmittedFromCallerAndLogs(t *testing.T) {
	const (
		token         = "ya29.a0GatewayVertexOAuth&Secret/7788"
		escapedToken  = `ya29.a0GatewayVertexOAuth\u0026Secret/7788`
		upstreamNoise = "vertex-upstream-detail-marker-4421"
	)

	routes := []struct {
		name           string
		path           string
		body           string
		upstreamStatus int
		upstreamBody   string
		wantHTTPStatus int
		wantFixedMsg   string
		expectTrace    bool
	}{
		{
			name:           "chat completions non-stream raw token",
			path:           "/v1/chat/completions",
			body:           `{"model":"vertex-gemini","messages":[{"role":"user","content":"hi"}]}`,
			upstreamStatus: http.StatusUnauthorized,
			upstreamBody:   fmt.Sprintf(`{"error":{"code":401,"message":"invalid token %s (%s)","status":"UNAUTHENTICATED"}}`, token, upstreamNoise),
			wantHTTPStatus: http.StatusUnauthorized,
			wantFixedMsg:   models.UpstreamRejection(http.StatusUnauthorized).Message,
			expectTrace:    true,
		},
		{
			name:           "chat completions non-stream JSON-escaped token",
			path:           "/v1/chat/completions",
			body:           `{"model":"vertex-gemini","messages":[{"role":"user","content":"hi"}]}`,
			upstreamStatus: http.StatusBadRequest,
			upstreamBody:   fmt.Sprintf(`{"error":{"code":400,"message":"bad credential %s (%s)","status":"INVALID_ARGUMENT"}}`, escapedToken, upstreamNoise),
			wantHTTPStatus: http.StatusBadRequest,
			wantFixedMsg:   models.UpstreamRejection(http.StatusBadRequest).Message,
			expectTrace:    true,
		},
		{
			name:           "chat completions non-stream token crossing 500-byte cut",
			path:           "/v1/chat/completions",
			body:           `{"model":"vertex-gemini","messages":[{"role":"user","content":"hi"}]}`,
			upstreamStatus: http.StatusInternalServerError,
			upstreamBody:   strings.Repeat("x", 488) + token + " " + upstreamNoise,
			wantHTTPStatus: http.StatusInternalServerError,
			wantFixedMsg:   models.UpstreamRejection(http.StatusInternalServerError).Message,
			expectTrace:    true,
		},
		{
			name:           "chat completions stream pre-stream 401",
			path:           "/v1/chat/completions",
			body:           `{"model":"vertex-gemini","stream":true,"messages":[{"role":"user","content":"hi"}]}`,
			upstreamStatus: http.StatusUnauthorized,
			upstreamBody:   fmt.Sprintf(`{"error":{"code":401,"message":"stream auth failed %s (%s)","status":"UNAUTHENTICATED"}}`, token, upstreamNoise),
			wantHTTPStatus: http.StatusUnauthorized,
			wantFixedMsg:   models.UpstreamRejection(http.StatusUnauthorized).Message,
			expectTrace:    true,
		},
		{
			name:           "embeddings single",
			path:           "/v1/embeddings",
			body:           `{"model":"vertex-gemini","input":"hello"}`,
			upstreamStatus: http.StatusUnauthorized,
			upstreamBody:   fmt.Sprintf(`{"error":{"code":401,"message":"embed auth failed %s (%s)","status":"UNAUTHENTICATED"}}`, token, upstreamNoise),
			wantHTTPStatus: http.StatusUnauthorized,
			wantFixedMsg:   models.UpstreamRejection(http.StatusUnauthorized).Message,
			expectTrace:    true,
		},
		{
			name:           "embeddings batch",
			path:           "/v1/embeddings",
			body:           `{"model":"vertex-gemini","input":["hello","world"]}`,
			upstreamStatus: http.StatusForbidden,
			upstreamBody:   fmt.Sprintf(`{"error":{"code":403,"message":"batch embed forbidden %s (%s)","status":"PERMISSION_DENIED"}}`, token, upstreamNoise),
			wantHTTPStatus: http.StatusForbidden,
			wantFixedMsg:   models.UpstreamRejection(http.StatusForbidden).Message,
			expectTrace:    true,
		},
		{
			name:           "images generations",
			path:           "/v1/images/generations",
			body:           `{"model":"vertex-gemini","prompt":"a mountain"}`,
			upstreamStatus: http.StatusUnauthorized,
			upstreamBody:   fmt.Sprintf(`{"error":{"code":401,"message":"image auth failed %s (%s)","status":"UNAUTHENTICATED"}}`, token, upstreamNoise),
			wantHTTPStatus: http.StatusUnauthorized,
			wantFixedMsg:   models.UpstreamRejection(http.StatusUnauthorized).Message,
			expectTrace:    true,
		},
		{
			name:           "audio speech",
			path:           "/v1/audio/speech",
			body:           `{"model":"vertex-gemini","input":"hello","voice":"alloy","response_format":"pcm"}`,
			upstreamStatus: http.StatusUnauthorized,
			upstreamBody:   fmt.Sprintf(`{"error":{"code":401,"message":"speech auth failed %s (%s)","status":"UNAUTHENTICATED"}}`, token, upstreamNoise),
			wantHTTPStatus: http.StatusUnauthorized,
			wantFixedMsg:   models.UpstreamRejection(http.StatusUnauthorized).Message,
			expectTrace:    true,
		},
		{
			name:           "translated anthropic messages non-stream",
			path:           "/v1/messages",
			body:           `{"model":"vertex-gemini","max_tokens":32,"messages":[{"role":"user","content":"hi"}]}`,
			upstreamStatus: http.StatusUnauthorized,
			upstreamBody:   fmt.Sprintf(`{"error":{"code":401,"message":"anthropic-via-vertex %s (%s)","status":"UNAUTHENTICATED"}}`, token, upstreamNoise),
			wantHTTPStatus: http.StatusUnauthorized,
			wantFixedMsg:   models.UpstreamRejection(http.StatusUnauthorized).Message,
			expectTrace:    true,
		},
		{
			name:           "translated anthropic messages stream pre-stream",
			path:           "/v1/messages",
			body:           `{"model":"vertex-gemini","max_tokens":32,"stream":true,"messages":[{"role":"user","content":"hi"}]}`,
			upstreamStatus: http.StatusUnauthorized,
			upstreamBody:   fmt.Sprintf(`{"error":{"code":401,"message":"anthropic-stream-via-vertex %s (%s)","status":"UNAUTHENTICATED"}}`, token, upstreamNoise),
			wantHTTPStatus: http.StatusUnauthorized,
			wantFixedMsg:   models.UpstreamRejection(http.StatusUnauthorized).Message,
			expectTrace:    true,
		},
		{
			name:           "native genai generateContent",
			path:           "/v1beta/models/vertex-gemini:generateContent",
			body:           `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`,
			upstreamStatus: http.StatusUnauthorized,
			upstreamBody:   fmt.Sprintf(`{"error":{"code":401,"message":"native generate %s (%s)","status":"UNAUTHENTICATED"}}`, token, upstreamNoise),
			wantHTTPStatus: http.StatusUnauthorized,
			wantFixedMsg:   models.UpstreamRejection(http.StatusUnauthorized).Message,
			expectTrace:    true,
		},
		{
			name:           "native genai streamGenerateContent",
			path:           "/v1beta/models/vertex-gemini:streamGenerateContent",
			body:           `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`,
			upstreamStatus: http.StatusUnauthorized,
			upstreamBody:   fmt.Sprintf(`{"error":{"code":401,"message":"native stream %s (%s)","status":"UNAUTHENTICATED"}}`, token, upstreamNoise),
			wantHTTPStatus: http.StatusUnauthorized,
			wantFixedMsg:   models.UpstreamRejection(http.StatusUnauthorized).Message,
			expectTrace:    true,
		},
	}

	for _, tc := range routes {
		t.Run(tc.name, func(t *testing.T) {
			var sawAuth string
			var authMu sync.Mutex
			env := newVertexTestGateway(t, token, func(w http.ResponseWriter, r *http.Request) {
				authMu.Lock()
				sawAuth = r.Header.Get("Authorization")
				authMu.Unlock()
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(tc.upstreamStatus)
				_, _ = io.WriteString(w, tc.upstreamBody)
			})

			status, respBody := postVertexGateway(t, env, tc.path, tc.body)
			slogText, auditText := env.drainLogsAndAudit()

			authMu.Lock()
			gotAuth := sawAuth
			authMu.Unlock()
			if gotAuth != "Bearer "+token {
				t.Fatalf("upstream Authorization = %q, want %q", gotAuth, "Bearer "+token)
			}
			if status != tc.wantHTTPStatus && !(tc.wantHTTPStatus == http.StatusUnauthorized && status == http.StatusBadGateway) {
				t.Fatalf("HTTP status = %d, want %d (or 502 provider_auth_failed); body = %s", status, tc.wantHTTPStatus, respBody)
			}
			if !strings.Contains(respBody, tc.wantFixedMsg) && !strings.Contains(respBody, "provider_auth_failed") {
				t.Errorf("HTTP response body %q does not contain fixed message %q", respBody, tc.wantFixedMsg)
			}
			assertNoSecretInResponseOrLogs(t, respBody, slogText, auditText, token, token[:12], escapedToken, upstreamNoise)
			if tc.expectTrace && !strings.Contains(slogText, "request.trace") {
				t.Errorf("expected request.trace record in logs")
			}
			if !strings.Contains(auditText, `"action":"request_completed"`) {
				t.Errorf("expected request_completed audit event, got %s", auditText)
			}
		})
	}
}

func TestGatewayHTTP_VertexMidStreamTokenErrorOmittedFromCallerAndLogs(t *testing.T) {
	const (
		token         = "ya29.a0GatewayMidStreamVertexSecret/9901"
		upstreamNoise = "vertex-midstream-detail-marker"
	)

	cases := []struct {
		name         string
		path         string
		body         string
		wantFixedMsg string
	}{
		{
			name:         "chat completions SSE mid-stream error",
			path:         "/v1/chat/completions",
			body:         `{"model":"vertex-gemini","stream":true,"messages":[{"role":"user","content":"hi"}]}`,
			wantFixedMsg: models.UpstreamRejection(http.StatusUnauthorized).Message,
		},
		{
			name:         "translated anthropic SSE mid-stream error",
			path:         "/v1/messages",
			body:         `{"model":"vertex-gemini","max_tokens":32,"stream":true,"messages":[{"role":"user","content":"hi"}]}`,
			wantFixedMsg: models.UpstreamRejection(http.StatusUnauthorized).Message,
		},
		{
			name:         "native genai SSE mid-stream error",
			path:         "/v1beta/models/vertex-gemini:streamGenerateContent",
			body:         `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`,
			wantFixedMsg: "upstream reported an error in the stream",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			releaseErr := make(chan struct{})
			var releaseOnce sync.Once
			release := func() { releaseOnce.Do(func() { close(releaseErr) }) }
			defer release()

			env := newVertexTestGateway(t, token, func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				w.WriteHeader(http.StatusOK)
				_, _ = io.WriteString(w, "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"hello\"}]}}]}\n\n")
				if f, ok := w.(http.Flusher); ok {
					f.Flush()
				}
				select {
				case <-releaseErr:
				case <-r.Context().Done():
					return
				}
				_, _ = fmt.Fprintf(w, "data: {\"error\":{\"code\":401,\"message\":\"revoked %s (%s)\",\"status\":\"UNAUTHENTICATED\"}}\n\n", token, upstreamNoise)
				if f, ok := w.(http.Flusher); ok {
					f.Flush()
				}
			})

			resp, err := env.client.Post(env.gatewayURL+tc.path, "application/json", strings.NewReader(tc.body))
			if err != nil {
				t.Fatalf("POST %s: %v", tc.path, err)
			}
			defer resp.Body.Close()

			if resp.StatusCode != http.StatusOK {
				raw, _ := io.ReadAll(resp.Body)
				t.Fatalf("SSE HTTP status = %d, want 200; body = %s", resp.StatusCode, string(raw))
			}

			var fullBody strings.Builder
			scanner := bufio.NewScanner(resp.Body)
			sawHello := false
			for scanner.Scan() {
				line := scanner.Text()
				fullBody.WriteString(line)
				fullBody.WriteByte('\n')
				if !sawHello && strings.Contains(line, "hello") {
					sawHello = true
					release()
				}
			}
			if err := scanner.Err(); err != nil {
				t.Fatalf("reading SSE stream: %v", err)
			}
			respBody := fullBody.String()
			slogText, auditText := env.drainLogsAndAudit()

			if !sawHello {
				t.Errorf("SSE body missing initial chunk before error: %s", respBody)
			}
			if !strings.Contains(respBody, tc.wantFixedMsg) {
				t.Errorf("SSE body %q missing fixed withheld error %q", respBody, tc.wantFixedMsg)
			}
			assertNoSecretInResponseOrLogs(t, respBody, slogText, auditText, token, upstreamNoise)
		})
	}
}

func TestGatewayHTTP_VertexNonEchoingErrorPreserved(t *testing.T) {
	const (
		token = "ya29.a0GatewayControlVertexSecret/5512"
		msg   = "invalid temperature parameter"
	)

	env := newVertexTestGateway(t, token, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadRequest)
		_, _ = fmt.Fprintf(w, `{"error":{"code":400,"message":%q,"status":"INVALID_ARGUMENT"}}`, msg)
	})

	status, respBody := postVertexGateway(t, env, "/v1/chat/completions", `{"model":"vertex-gemini","messages":[{"role":"user","content":"hi"}]}`)
	slogText, auditText := env.drainLogsAndAudit()

	if status != http.StatusBadRequest {
		t.Fatalf("HTTP status = %d, want 400; body = %s", status, respBody)
	}
	if !strings.Contains(respBody, msg) {
		t.Errorf("expected diagnostic %q in response body %s", msg, respBody)
	}
	assertNoSecretInResponseOrLogs(t, respBody, slogText, auditText, token)
	if strings.Contains(slogText, "gemini: upstream error body withheld") {
		t.Errorf("unexpected withheld log for non-echoing upstream error")
	}
}

func TestGatewayHTTP_VertexPartialTokenEchoOmitted(t *testing.T) {
	const token = "ya29.a0AbGatewayPartialEchoVertexToken4411"
	prefix := token[:20]

	t.Run("HTTP 401 with validation status", func(t *testing.T) {
		env := newVertexTestGateway(t, token, func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = fmt.Fprintf(w, `{"error":{"code":400,"message":"upstream detail %s...","status":"INVALID_ARGUMENT"}}`, prefix)
		})
		status, body := postVertexGateway(t, env, "/v1/chat/completions", `{"model":"vertex-gemini","messages":[{"role":"user","content":"hi"}]}`)
		slogText, auditText := env.drainLogsAndAudit()
		want := models.UpstreamRejection(http.StatusBadRequest)
		if status != want.Status || !strings.Contains(body, want.Message) {
			t.Fatalf("expected a gateway-owned validation error, got status %d", status)
		}
		assertNoSecretInResponseOrLogs(t, body, slogText, auditText, "upstream detail", prefix, token)
	})

	t.Run("401 json ending in ellipsis", func(t *testing.T) {
		env := newVertexTestGateway(t, token, func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = fmt.Fprintf(w, `{"error":{"code":401,"message":"invalid token %s...","status":"UNAUTHENTICATED"}}`, prefix)
		})
		status, respBody := postVertexGateway(t, env, "/v1/chat/completions", `{"model":"vertex-gemini","messages":[{"role":"user","content":"hi"}]}`)
		slogText, auditText := env.drainLogsAndAudit()
		if status != http.StatusUnauthorized {
			t.Fatalf("HTTP status = %d, want 401; body = %s", status, respBody)
		}
		assertNoSecretInResponseOrLogs(t, respBody, slogText, auditText, prefix, token)
	})

	t.Run("non-json 401 stopping at prefix", func(t *testing.T) {
		env := newVertexTestGateway(t, token, func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "text/plain")
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = fmt.Fprintf(w, "unauthorized: %s", prefix)
		})
		status, respBody := postVertexGateway(t, env, "/v1/chat/completions", `{"model":"vertex-gemini","messages":[{"role":"user","content":"hi"}]}`)
		slogText, auditText := env.drainLogsAndAudit()
		if status != http.StatusUnauthorized {
			t.Fatalf("HTTP status = %d, want 401; body = %s", status, respBody)
		}
		assertNoSecretInResponseOrLogs(t, respBody, slogText, auditText, prefix, token)
	})

	t.Run("mid-stream UNAUTHENTICATED with prefix", func(t *testing.T) {
		env := newVertexTestGateway(t, token, func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(http.StatusOK)
			_, _ = fmt.Fprint(w, "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"ok\"}]}}]}\n\n")
			_, _ = fmt.Fprintf(w, "data: {\"error\":{\"code\":401,\"message\":\"revoked %s...\",\"status\":\"UNAUTHENTICATED\"}}\n\n", prefix)
		})
		_, respBody := postVertexGateway(t, env, "/v1/chat/completions", `{"model":"vertex-gemini","stream":true,"messages":[{"role":"user","content":"hi"}]}`)
		slogText, auditText := env.drainLogsAndAudit()
		assertNoSecretInResponseOrLogs(t, respBody, slogText, auditText, prefix, token)
		if !strings.Contains(slogText, "gemini: upstream error body withheld") {
			t.Errorf("expected withheld warning in logs")
		}
	})
}

func TestGatewayHTTP_VertexConfiguredAuthorizationHeaderErrorOmitted(t *testing.T) {
	const (
		headerToken   = "ya29.a0GatewayHeaderOverrideVertexToken8822"
		upstreamNoise = "vertex-http-header-override-detail-7171"
	)

	routes := []struct {
		name string
		path string
		body string
	}{
		{
			name: "chat",
			path: "/v1/chat/completions",
			body: `{"model":"vertex-gemini","messages":[{"role":"user","content":"hi"}]}`,
		},
		{
			name: "stream",
			path: "/v1/chat/completions",
			body: `{"model":"vertex-gemini","stream":true,"messages":[{"role":"user","content":"hi"}]}`,
		},
		{
			name: "embeddings",
			path: "/v1/embeddings",
			body: `{"model":"vertex-gemini","input":"hello"}`,
		},
		{
			name: "image",
			path: "/v1/images/generations",
			body: `{"model":"vertex-gemini","prompt":"a lighthouse"}`,
		},
		{
			name: "speech",
			path: "/v1/audio/speech",
			body: `{"model":"vertex-gemini","input":"hello","voice":"alloy"}`,
		},
	}

	for _, tc := range routes {
		t.Run(tc.name, func(t *testing.T) {
			env := newVertexTestGatewayWithHeaders(t, "", map[string]string{
				"Authorization": "Bearer " + headerToken,
			}, func(w http.ResponseWriter, r *http.Request) {
				tok := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusUnauthorized)
				_, _ = fmt.Fprintf(w, `{"error":{"code":401,"message":"header token rejected %s (%s)","status":"UNAUTHENTICATED"}}`, tok, upstreamNoise)
			})

			status, respBody := postVertexGateway(t, env, tc.path, tc.body)
			slogText, auditText := env.drainLogsAndAudit()
			if status != http.StatusUnauthorized {
				t.Fatalf("%s: HTTP status = %d, want 401; body = %s", tc.name, status, respBody)
			}
			assertNoSecretInResponseOrLogs(t, respBody, slogText, auditText, headerToken, upstreamNoise)
			if !strings.Contains(slogText, "gemini: upstream error body withheld") {
				t.Errorf("%s: expected withheld warning in logs", tc.name)
			}
		})
	}
}
