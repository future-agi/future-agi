package server

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

func TestSetAgentccHeadersEmitsProviderLatencyMs(t *testing.T) {
	h := &Handlers{}

	t.Run("emits integer milliseconds when provider timing is recorded", func(t *testing.T) {
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.RequestID = "req-1"
		rc.Model = "gpt-4o"
		rc.Provider = "openai"
		rc.RecordTiming("provider", 47*time.Millisecond+800*time.Microsecond)

		w := httptest.NewRecorder()
		h.setAgentccHeaders(w, rc)

		if got := w.Header().Get("x-agentcc-provider-latency-ms"); got != "47" {
			t.Fatalf("x-agentcc-provider-latency-ms = %q, want %q", got, "47")
		}
		if got := w.Header().Get("x-agentcc-latency-ms"); got == "" {
			t.Fatalf("expected x-agentcc-latency-ms to be set")
		}
	})

	t.Run("emits zero when sub-millisecond provider timing is recorded", func(t *testing.T) {
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.RequestID = "req-2"
		rc.Model = "gpt-4o"
		rc.Provider = "openai"
		rc.RecordTiming("provider", 250*time.Microsecond)

		w := httptest.NewRecorder()
		h.setAgentccHeaders(w, rc)

		if got := w.Header().Get("x-agentcc-provider-latency-ms"); got != "0" {
			t.Fatalf("x-agentcc-provider-latency-ms = %q, want %q", got, "0")
		}
	})

	t.Run("omits header when provider timing is absent", func(t *testing.T) {
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.RequestID = "req-3"
		rc.Model = "gpt-4o"
		rc.Provider = "openai"
		rc.Flags.CacheHit = true

		w := httptest.NewRecorder()
		h.setAgentccHeaders(w, rc)

		if got := w.Header().Get("x-agentcc-provider-latency-ms"); got != "" {
			t.Fatalf("x-agentcc-provider-latency-ms = %q, want empty", got)
		}
	})

	t.Run("emits header on error responses when provider failed after timing", func(t *testing.T) {
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.RequestID = "req-4"
		rc.Model = "gpt-4o"
		rc.Provider = "openai"
		rc.RecordTiming("provider", 123*time.Millisecond)

		w := httptest.NewRecorder()
		h.setAgentccErrorHeaders(w, rc)

		if got := w.Header().Get("x-agentcc-provider-latency-ms"); got != "123" {
			t.Fatalf("x-agentcc-provider-latency-ms = %q, want %q", got, "123")
		}
	})
}

func TestDispatchRecordAccumulatesProviderLatency(t *testing.T) {
	ctx, rec := models.WithRequestScope(context.Background(), "req-acc")
	if _, ok := rec.ProviderLatency(); ok {
		t.Fatalf("expected unrecorded dispatch to omit provider latency")
	}
	models.RecordProviderLatency(ctx, 22*time.Millisecond)
	models.RecordProviderLatency(ctx, 35*time.Millisecond)
	got, ok := rec.ProviderLatency()
	if !ok {
		t.Fatalf("expected provider latency to be recorded")
	}
	if got != 57*time.Millisecond {
		t.Fatalf("accumulated provider latency = %v, want %v", got, 57*time.Millisecond)
	}
}

func TestHandlersEmitProviderLatencyMsOnSuccessAndProviderErrors(t *testing.T) {
	var upstreamStatus atomic.Int32
	upstreamStatus.Store(http.StatusOK)

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		time.Sleep(20 * time.Millisecond)
		var bodyMap map[string]any
		_ = json.NewDecoder(r.Body).Decode(&bodyMap)
		wantStream, _ := bodyMap["stream"].(bool)

		status := int(upstreamStatus.Load())
		if status != http.StatusOK {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(status)
			switch {
			case r.URL.Path == "/v1/messages":
				_, _ = w.Write([]byte(`{"type":"error","error":{"type":"api_error","message":"synthetic anthropic failure"}}`))
			case strings.Contains(r.URL.Path, ":generateContent") || strings.Contains(r.URL.Path, ":streamGenerateContent"):
				_, _ = w.Write([]byte(`{"error":{"code":500,"message":"synthetic gemini failure","status":"INTERNAL"}}`))
			default:
				_, _ = w.Write([]byte(`{"error":{"message":"synthetic upstream failure","type":"server_error"}}`))
			}
			return
		}

		switch {
		case r.URL.Path == "/v1/embeddings":
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"object":"list","data":[{"object":"embedding","index":0,"embedding":[0.1,0.2]}],"model":"text-embedding-3-small","usage":{"prompt_tokens":2,"total_tokens":2}}`))
		case r.URL.Path == "/v1/completions" && !wantStream:
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"id":"cmpl-1","object":"text_completion","created":1700000000,"model":"gpt-4o","choices":[{"index":0,"text":"ok","finish_reason":"stop"}],"usage":{"prompt_tokens":2,"completion_tokens":1,"total_tokens":3}}`))
		case r.URL.Path == "/v1/responses" && wantStream:
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte("event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"id\":\"resp_1\",\"object\":\"response\",\"status\":\"completed\",\"model\":\"gpt-4o\",\"output\":[{\"type\":\"message\",\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\",\"text\":\"ok\"}]}],\"usage\":{\"input_tokens\":2,\"output_tokens\":1,\"total_tokens\":3}}}\n\n"))
		case r.URL.Path == "/v1/responses":
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"id":"resp_1","object":"response","status":"completed","model":"gpt-4o","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"ok"}]}],"usage":{"input_tokens":2,"output_tokens":1,"total_tokens":3}}`))
		case r.URL.Path == "/v1/messages" && wantStream:
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte("event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"claude-3-5-sonnet-20241022\",\"content\":[],\"usage\":{\"input_tokens\":3,\"output_tokens\":0}}}\n\n" +
				"event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\n" +
				"event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"ok\"}}\n\n" +
				"event: content_block_stop\ndata: {\"type\":\"content_block_stop\",\"index\":0}\n\n" +
				"event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":1}}\n\n" +
				"event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"))
		case r.URL.Path == "/v1/messages":
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"id":"msg_1","type":"message","role":"assistant","model":"claude-3-5-sonnet-20241022","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":3,"output_tokens":1}}`))
		case strings.Contains(r.URL.Path, ":streamGenerateContent"):
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte("data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"ok\"}]},\"finishReason\":\"STOP\"}],\"usageMetadata\":{\"promptTokenCount\":2,\"candidatesTokenCount\":1,\"totalTokenCount\":3}}\n\n"))
		case strings.Contains(r.URL.Path, ":generateContent"):
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"candidates":[{"content":{"role":"model","parts":[{"text":"ok"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":2,"candidatesTokenCount":1,"totalTokenCount":3}}`))
		case wantStream:
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte("data: {\"id\":\"chatcmpl-1\",\"object\":\"chat.completion.chunk\",\"created\":1700000000,\"model\":\"gpt-4o\",\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"ok\"},\"finish_reason\":\"stop\"}],\"usage\":{\"prompt_tokens\":3,\"completion_tokens\":1,\"total_tokens\":4}}\n\n" +
				"data: [DONE]\n\n"))
		default:
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"id":"chatcmpl-1","object":"chat.completion","created":1700000000,"model":"gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":3,"completion_tokens":1,"total_tokens":4}}`))
		}
	}))
	defer upstream.Close()

	off := false
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = false
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL:      upstream.URL,
		APIKey:       "scale-mock",
		APIFormat:    "openai",
		Models:       []string{"gpt-4o", "text-embedding-3-small"},
		AutoDiscover: &off,
	}
	cfg.Providers["anthropic"] = config.ProviderConfig{
		BaseURL:      upstream.URL,
		APIKey:       "scale-mock",
		APIFormat:    "anthropic",
		Models:       []string{"claude-3-5-sonnet-20241022"},
		AutoDiscover: &off,
	}
	cfg.Providers["gemini"] = config.ProviderConfig{
		BaseURL:      upstream.URL,
		APIKey:       "scale-mock",
		APIFormat:    "gemini",
		Models:       []string{"gemini-2.0-flash"},
		AutoDiscover: &off,
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)

	postJSON := func(path, body string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, path, bytes.NewBufferString(body))
		req.Header.Set("Content-Type", "application/json")
		rec := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rec, req)
		return rec
	}

	assertProviderLatencyPresent := func(t *testing.T, rec *httptest.ResponseRecorder, wantMinMs int) {
		t.Helper()
		raw := rec.Header().Get("x-agentcc-provider-latency-ms")
		if raw == "" {
			t.Fatalf("status=%d missing x-agentcc-provider-latency-ms header (body=%s)", rec.Code, rec.Body.String())
		}
		ms, err := strconv.Atoi(raw)
		if err != nil || ms < wantMinMs {
			t.Fatalf("x-agentcc-provider-latency-ms = %q, want integer >= %d", raw, wantMinMs)
		}
		totalRaw := rec.Header().Get("x-agentcc-latency-ms")
		if totalRaw == "" {
			t.Fatalf("status=%d missing x-agentcc-latency-ms header", rec.Code)
		}
		totalMs, err := strconv.Atoi(totalRaw)
		if err != nil {
			t.Fatalf("x-agentcc-latency-ms = %q, want integer", totalRaw)
		}
		if ms > totalMs+1 {
			t.Fatalf("provider latency %dms exceeded total latency %dms", ms, totalMs)
		}
	}

	cases := []struct {
		name         string
		path         string
		body         string
		upstreamCode int
		expectError  bool
	}{
		{"chat non-stream 200", "/v1/chat/completions", `{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`, http.StatusOK, false},
		{"chat stream 200", "/v1/chat/completions", `{"model":"gpt-4o","stream":true,"messages":[{"role":"user","content":"hi"}]}`, http.StatusOK, false},
		{"chat non-stream 500", "/v1/chat/completions", `{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`, http.StatusInternalServerError, true},
		{"chat non-stream 429", "/v1/chat/completions", `{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`, http.StatusTooManyRequests, true},
		{"chat stream 500", "/v1/chat/completions", `{"model":"gpt-4o","stream":true,"messages":[{"role":"user","content":"hi"}]}`, http.StatusInternalServerError, true},
		{"chat stream 429", "/v1/chat/completions", `{"model":"gpt-4o","stream":true,"messages":[{"role":"user","content":"hi"}]}`, http.StatusTooManyRequests, true},

		{"completions non-stream 200", "/v1/completions", `{"model":"gpt-4o","prompt":"hi"}`, http.StatusOK, false},
		{"completions stream 200", "/v1/completions", `{"model":"gpt-4o","stream":true,"prompt":"hi"}`, http.StatusOK, false},
		{"completions non-stream 500", "/v1/completions", `{"model":"gpt-4o","prompt":"hi"}`, http.StatusInternalServerError, true},
		{"completions stream 500", "/v1/completions", `{"model":"gpt-4o","stream":true,"prompt":"hi"}`, http.StatusInternalServerError, true},

		{"embeddings 200", "/v1/embeddings", `{"model":"text-embedding-3-small","input":"hello"}`, http.StatusOK, false},
		{"embeddings 500", "/v1/embeddings", `{"model":"text-embedding-3-small","input":"hello"}`, http.StatusInternalServerError, true},

		{"responses non-stream 200", "/v1/responses", `{"model":"gpt-4o","input":"hi"}`, http.StatusOK, false},
		{"responses stream 200", "/v1/responses", `{"model":"gpt-4o","stream":true,"input":"hi"}`, http.StatusOK, false},
		{"responses non-stream 500", "/v1/responses", `{"model":"gpt-4o","input":"hi"}`, http.StatusInternalServerError, true},
		{"responses stream 500", "/v1/responses", `{"model":"gpt-4o","stream":true,"input":"hi"}`, http.StatusInternalServerError, true},

		{"anthropic messages non-stream 200", "/v1/messages", `{"model":"claude-3-5-sonnet-20241022","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`, http.StatusOK, false},
		{"anthropic messages stream 200", "/v1/messages", `{"model":"claude-3-5-sonnet-20241022","max_tokens":16,"stream":true,"messages":[{"role":"user","content":"hi"}]}`, http.StatusOK, false},
		{"anthropic messages non-stream 500", "/v1/messages", `{"model":"claude-3-5-sonnet-20241022","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`, http.StatusInternalServerError, true},
		{"anthropic messages non-stream 429", "/v1/messages", `{"model":"claude-3-5-sonnet-20241022","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`, http.StatusTooManyRequests, true},
		{"anthropic messages stream 500", "/v1/messages", `{"model":"claude-3-5-sonnet-20241022","max_tokens":16,"stream":true,"messages":[{"role":"user","content":"hi"}]}`, http.StatusInternalServerError, true},
		{"anthropic messages stream 429", "/v1/messages", `{"model":"claude-3-5-sonnet-20241022","max_tokens":16,"stream":true,"messages":[{"role":"user","content":"hi"}]}`, http.StatusTooManyRequests, true},

		{"gemini generateContent 200", "/v1beta/models/gemini-2.0-flash:generateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`, http.StatusOK, false},
		{"gemini generateContent 500", "/v1beta/models/gemini-2.0-flash:generateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`, http.StatusInternalServerError, true},
		{"gemini streamGenerateContent 200", "/v1beta/models/gemini-2.0-flash:streamGenerateContent?alt=sse", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`, http.StatusOK, false},
		{"gemini streamGenerateContent 500", "/v1beta/models/gemini-2.0-flash:streamGenerateContent?alt=sse", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`, http.StatusInternalServerError, true},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			upstreamStatus.Store(int32(tc.upstreamCode))
			rec := postJSON(tc.path, tc.body)
			if tc.expectError {
				if rec.Code < 400 {
					t.Fatalf("status = %d, want error status >= 400 (body=%s)", rec.Code, rec.Body.String())
				}
			} else if rec.Code != http.StatusOK {
				t.Fatalf("status = %d, want 200 (body=%s)", rec.Code, rec.Body.String())
			}
			assertProviderLatencyPresent(t, rec, 15)
		})
	}

	t.Run("pre-dispatch refusals omit provider latency", func(t *testing.T) {
		upstreamStatus.Store(http.StatusOK)
		rec400 := postJSON("/v1/chat/completions", `{"model":"gpt-4o","messages":[]}`)
		if rec400.Code != http.StatusBadRequest {
			t.Fatalf("missing messages status = %d, want 400", rec400.Code)
		}
		if got := rec400.Header().Get("x-agentcc-provider-latency-ms"); got != "" {
			t.Fatalf("pre-dispatch 400 must omit x-agentcc-provider-latency-ms, got %q", got)
		}

		rec404 := postJSON("/v1/chat/completions", `{"model":"unknown-provider/no-such-model","messages":[{"role":"user","content":"hi"}]}`)
		if rec404.Code != http.StatusNotFound {
			t.Fatalf("unknown provider status = %d, want 404 (body=%s)", rec404.Code, rec404.Body.String())
		}
		if got := rec404.Header().Get("x-agentcc-provider-latency-ms"); got != "" {
			t.Fatalf("pre-dispatch 404 must omit x-agentcc-provider-latency-ms, got %q", got)
		}
	})
}
