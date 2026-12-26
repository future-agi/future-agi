package server

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	anthropicprov "github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	geminiprov "github.com/futureagi/agentcc-gateway/internal/providers/gemini"
)

func TestNativePassthroughErrorsRedactCredentialsAndKeepValidJSON(t *testing.T) {
	const (
		host   = "api.provider.invalid"
		urlKey = "SYNTHURLKEY917NATIVE"
		bearer = "SYNTHBEARER917NATIVE"
		skKey  = "sk-proj-SYNTHNATIVE9170001"
		msg    = "rejected https://" + host + "/v1/call?alt=sse&key=" + urlKey + " with Authorization: Bearer " + bearer + " and " + skKey
	)

	anthErrJSON, err := json.Marshal(map[string]any{
		"type": "error",
		"error": map[string]any{
			"type":    "insufficient_quota",
			"code":    "insufficient_quota",
			"message": msg,
		},
	})
	if err != nil {
		t.Fatal(err)
	}

	gemErrJSON, err := json.Marshal(map[string]any{
		"error": map[string]any{
			"code":    429,
			"status":  "RESOURCE_EXHAUSTED",
			"message": "insufficient_quota: " + msg,
		},
	})
	if err != nil {
		t.Fatal(err)
	}

	checkRedacted := func(t *testing.T, label, text string) {
		t.Helper()
		for _, secret := range []string{urlKey, bearer, skKey} {
			if strings.Contains(text, secret) {
				t.Errorf("%s leaked %q:\n%s", label, secret, text)
			}
		}
		if !strings.Contains(text, "insufficient_quota") {
			t.Errorf("%s lost error code insufficient_quota:\n%s", label, text)
		}
		if !strings.Contains(text, host) {
			t.Errorf("%s lost diagnostic host %q:\n%s", label, host, text)
		}
		if strings.Contains(text, "REDACTEDREDACTED") {
			t.Errorf("%s contains repeated placeholder:\n%s", label, text)
		}
	}

	postNative := func(t *testing.T, srv *Server, path, body string) *httptest.ResponseRecorder {
		t.Helper()
		req := httptest.NewRequest(http.MethodPost, path, bytes.NewBufferString(body))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("anthropic-version", "2023-06-01")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	t.Run("anthropic_adapter_http_error", func(t *testing.T) {
		up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.Copy(io.Discard, r.Body)
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusTooManyRequests)
			_, _ = w.Write(anthErrJSON)
		}))
		defer up.Close()

		p, err := anthropicprov.New("anth-native-test", config.ProviderConfig{
			BaseURL: up.URL, APIKey: "test-key", APIFormat: "anthropic",
		})
		if err != nil {
			t.Fatal(err)
		}
		defer func() { _ = p.Close() }()

		gotBody, status, _, err := p.CreateAnthropicMessage(context.Background(), []byte(`{"model":"claude-sonnet-5-5","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`), nil)
		if err != nil || status != http.StatusTooManyRequests {
			t.Fatalf("status=%d err=%v", status, err)
		}
		if !json.Valid(gotBody) {
			t.Fatalf("returned error body is not valid JSON: %s", gotBody)
		}
		checkRedacted(t, "CreateAnthropicMessage", string(gotBody))

		countBody, countStatus, _, err := p.CountAnthropicTokens(context.Background(), []byte(`{"model":"claude-sonnet-5-5","messages":[{"role":"user","content":"hi"}]}`), nil)
		if err != nil || countStatus != http.StatusTooManyRequests {
			t.Fatalf("count status=%d err=%v", countStatus, err)
		}
		if !json.Valid(countBody) {
			t.Fatalf("returned count_tokens error body is not valid JSON: %s", countBody)
		}
		checkRedacted(t, "CountAnthropicTokens", string(countBody))
	})

	t.Run("gemini_adapter_http_error", func(t *testing.T) {
		up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.Copy(io.Discard, r.Body)
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusTooManyRequests)
			_, _ = w.Write(gemErrJSON)
		}))
		defer up.Close()

		p, err := geminiprov.New("gem-native-test", config.ProviderConfig{
			BaseURL: up.URL, APIKey: "test-key", APIFormat: "gemini",
		})
		if err != nil {
			t.Fatal(err)
		}
		defer func() { _ = p.Close() }()

		gotBody, status, _, err := p.GenerateContent(context.Background(), "gemini-3.7-flash", []byte(`{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`), nil)
		if err != nil || status != http.StatusTooManyRequests {
			t.Fatalf("status=%d err=%v", status, err)
		}
		if !json.Valid(gotBody) {
			t.Fatalf("returned gemini error body is not valid JSON: %s", gotBody)
		}
		checkRedacted(t, "GenerateContent", string(gotBody))
	})

	t.Run("anthropic_messages_http_error", func(t *testing.T) {
		up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.Copy(io.Discard, r.Body)
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusTooManyRequests)
			_, _ = w.Write(anthErrJSON)
		}))
		defer up.Close()

		srv := streamingServer(t, up.URL)
		w := postNative(t, srv, "/v1/messages", `{"model":"claude-sonnet-5-5","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`)
		if !json.Valid(w.Body.Bytes()) {
			t.Fatalf("response is not valid JSON: %s", w.Body.String())
		}
		checkRedacted(t, "/v1/messages HTTP error", w.Body.String())
	})

	t.Run("anthropic_count_tokens_http_error", func(t *testing.T) {
		up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.Copy(io.Discard, r.Body)
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusTooManyRequests)
			_, _ = w.Write(anthErrJSON)
		}))
		defer up.Close()

		srv := streamingServer(t, up.URL)
		w := postNative(t, srv, "/v1/messages/count_tokens", `{"model":"claude-sonnet-5-5","messages":[{"role":"user","content":"hi"}]}`)
		if !json.Valid(w.Body.Bytes()) {
			t.Fatalf("response is not valid JSON: %s", w.Body.String())
		}
		checkRedacted(t, "/v1/messages/count_tokens HTTP error", w.Body.String())
	})

	t.Run("anthropic_messages_200_error_body", func(t *testing.T) {
		up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.Copy(io.Discard, r.Body)
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write(anthErrJSON)
		}))
		defer up.Close()

		srv := streamingServer(t, up.URL)
		w := postNative(t, srv, "/v1/messages", `{"model":"claude-sonnet-5-5","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`)
		if !json.Valid(w.Body.Bytes()) {
			t.Fatalf("200 error body is not valid JSON: %s", w.Body.String())
		}
		checkRedacted(t, "/v1/messages 200 error body", w.Body.String())
	})

	t.Run("anthropic_messages_200_success_untouched", func(t *testing.T) {
		successBody, err := json.Marshal(map[string]any{
			"id":          "msg_ok_917",
			"type":        "message",
			"role":        "assistant",
			"model":       "claude-sonnet-5-5",
			"content":     []any{map[string]any{"type": "text", "text": msg}},
			"stop_reason": "end_turn",
			"usage":       map[string]any{"input_tokens": 5, "output_tokens": 7},
		})
		if err != nil {
			t.Fatal(err)
		}
		up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.Copy(io.Discard, r.Body)
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write(successBody)
		}))
		defer up.Close()

		srv := streamingServer(t, up.URL)
		w := postNative(t, srv, "/v1/messages", `{"model":"claude-sonnet-5-5","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`)
		if w.Code != http.StatusOK || w.Body.String() != string(successBody) {
			t.Errorf("successful content altered:\n got: %s\nwant: %s", w.Body.String(), string(successBody))
		}
	})

	t.Run("anthropic_stream_error_event", func(t *testing.T) {
		up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.Copy(io.Discard, r.Body)
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(http.StatusOK)
			_, _ = io.WriteString(w, "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"claude-sonnet-5-5\",\"content\":[],\"usage\":{\"input_tokens\":5,\"output_tokens\":1}}}\n\n")
			_, _ = io.WriteString(w, "event: error\ndata: "+string(anthErrJSON)+"\n\n")
		}))
		defer up.Close()

		srv := streamingServer(t, up.URL)
		w := postNative(t, srv, "/v1/messages", `{"model":"claude-sonnet-5-5","max_tokens":16,"stream":true,"messages":[{"role":"user","content":"hi"}]}`)
		body := w.Body.String()
		checkRedacted(t, "anthropic stream error event", body)
		idx := strings.Index(body, "event: error\ndata: ")
		if idx < 0 {
			t.Fatalf("missing error event frame: %s", body)
		}
		rest := body[idx+len("event: error\ndata: "):]
		line, _, _ := strings.Cut(rest, "\n")
		if !json.Valid([]byte(line)) {
			t.Errorf("error event data is not valid JSON: %s", line)
		}
	})

	t.Run("anthropic_stream_content_untouched", func(t *testing.T) {
		deltaJSON, err := json.Marshal(map[string]any{
			"type":  "content_block_delta",
			"index": 0,
			"delta": map[string]any{"type": "text_delta", "text": msg},
		})
		if err != nil {
			t.Fatal(err)
		}
		deltaFrame := "event: content_block_delta\ndata: " + string(deltaJSON) + "\n\n"
		up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.Copy(io.Discard, r.Body)
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(http.StatusOK)
			_, _ = io.WriteString(w, "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"claude-sonnet-5-5\",\"content\":[],\"usage\":{\"input_tokens\":5,\"output_tokens\":1}}}\n\n")
			_, _ = io.WriteString(w, deltaFrame)
			_, _ = io.WriteString(w, "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n")
		}))
		defer up.Close()

		srv := streamingServer(t, up.URL)
		w := postNative(t, srv, "/v1/messages", `{"model":"claude-sonnet-5-5","max_tokens":16,"stream":true,"messages":[{"role":"user","content":"hi"}]}`)
		if !strings.Contains(w.Body.String(), deltaFrame) {
			t.Errorf("streamed model content altered:\n got: %s\nwant substring: %s", w.Body.String(), deltaFrame)
		}
	})

	t.Run("gemini_generate_content_http_error", func(t *testing.T) {
		up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.Copy(io.Discard, r.Body)
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusTooManyRequests)
			_, _ = w.Write(gemErrJSON)
		}))
		defer up.Close()

		srv := streamingServer(t, up.URL)
		w := postNative(t, srv, "/v1beta/models/gemini-3.7-flash:generateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`)
		if !json.Valid(w.Body.Bytes()) {
			t.Fatalf("response is not valid JSON: %s", w.Body.String())
		}
		checkRedacted(t, "gemini generateContent HTTP error", w.Body.String())
	})

	t.Run("gemini_generate_content_200_error_body", func(t *testing.T) {
		up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.Copy(io.Discard, r.Body)
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write(gemErrJSON)
		}))
		defer up.Close()

		srv := streamingServer(t, up.URL)
		w := postNative(t, srv, "/v1beta/models/gemini-3.7-flash:generateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`)
		if !json.Valid(w.Body.Bytes()) {
			t.Fatalf("200 error body is not valid JSON: %s", w.Body.String())
		}
		checkRedacted(t, "gemini generateContent 200 error body", w.Body.String())
	})

	t.Run("gemini_generate_content_200_success_untouched", func(t *testing.T) {
		successBody, err := json.Marshal(map[string]any{
			"candidates": []any{map[string]any{
				"content": map[string]any{
					"role":  "model",
					"parts": []any{map[string]any{"text": msg}},
				},
			}},
			"modelVersion": "gemini-3.7-flash",
		})
		if err != nil {
			t.Fatal(err)
		}
		up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.Copy(io.Discard, r.Body)
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write(successBody)
		}))
		defer up.Close()

		srv := streamingServer(t, up.URL)
		w := postNative(t, srv, "/v1beta/models/gemini-3.7-flash:generateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`)
		if w.Code != http.StatusOK || w.Body.String() != string(successBody) {
			t.Errorf("successful gemini content altered:\n got: %s\nwant: %s", w.Body.String(), string(successBody))
		}
	})

	t.Run("gemini_stream_error_event", func(t *testing.T) {
		up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.Copy(io.Discard, r.Body)
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(http.StatusOK)
			_, _ = io.WriteString(w, "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"hello\"}]}}],\"modelVersion\":\"gemini-3.7-flash\"}\n\n")
			_, _ = io.WriteString(w, "data: "+string(gemErrJSON)+"\n\n")
		}))
		defer up.Close()

		srv := streamingServer(t, up.URL)
		w := postNative(t, srv, "/v1beta/models/gemini-3.7-flash:streamGenerateContent?alt=sse", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`)
		body := w.Body.String()
		checkRedacted(t, "gemini stream error event", body)
		idx := strings.LastIndex(body, "data: ")
		if idx < 0 {
			t.Fatalf("missing data frame: %s", body)
		}
		line, _, _ := strings.Cut(body[idx+len("data: "):], "\n")
		if !json.Valid([]byte(line)) {
			t.Errorf("gemini stream error data is not valid JSON: %s", line)
		}
	})

	t.Run("gemini_stream_content_untouched", func(t *testing.T) {
		chunkJSON, err := json.Marshal(map[string]any{
			"candidates": []any{map[string]any{
				"content": map[string]any{
					"role":  "model",
					"parts": []any{map[string]any{"text": msg}},
				},
			}},
			"modelVersion": "gemini-3.7-flash",
		})
		if err != nil {
			t.Fatal(err)
		}
		chunkFrame := "data: " + string(chunkJSON) + "\n\n"
		up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.Copy(io.Discard, r.Body)
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(http.StatusOK)
			_, _ = io.WriteString(w, chunkFrame)
		}))
		defer up.Close()

		srv := streamingServer(t, up.URL)
		w := postNative(t, srv, "/v1beta/models/gemini-3.7-flash:streamGenerateContent?alt=sse", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`)
		if !strings.Contains(w.Body.String(), chunkFrame) {
			t.Errorf("streamed gemini content altered:\n got: %s\nwant substring: %s", w.Body.String(), chunkFrame)
		}
	})
}
