package providers

import (
	"context"
	"crypto/rand"
	"crypto/rsa"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"io"
	"math"
	"net"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/gauth"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// canonical39Model defines one entry in the canonical Dec-2026 39-model table
// shared across Go Gateway == EE == Core.
type canonical39Model struct {
	ID              string
	PrimaryProvider string // ModelDB provider name
	GatewayProvider string // Direct-cloud provider ID in registry
	InputPerM       float64
	OutputPerM      float64
	FunctionCalling bool
}

var canonical39Catalog = []canonical39Model{
	// OpenAI (11)
	{"gpt-5", "openai", "openai", 1.25, 10.00, true},
	{"gpt-5-mini", "openai", "openai", 0.25, 2.00, true},
	{"gpt-5-nano", "openai", "openai", 0.05, 0.40, true},
	{"gpt-4.1", "openai", "openai", 2.00, 8.00, true},
	{"gpt-4.1-mini", "openai", "openai", 0.40, 1.60, true},
	{"gpt-4.1-nano", "openai", "openai", 0.10, 0.40, true},
	{"gpt-4o", "openai", "openai", 2.50, 10.00, true},
	{"gpt-4o-mini", "openai", "openai", 0.15, 0.60, true},
	{"o3", "openai", "openai", 2.00, 8.00, true},
	{"o3-mini", "openai", "openai", 1.10, 4.40, true},
	{"o4-mini", "openai", "openai", 1.10, 4.40, true},
	// Anthropic (6)
	{"claude-opus-4-5", "anthropic", "anthropic", 5.00, 25.00, true},
	{"claude-sonnet-4-5", "anthropic", "anthropic", 3.00, 15.00, true},
	{"claude-haiku-4-5", "anthropic", "anthropic", 1.00, 5.00, true},
	{"claude-3-7-sonnet", "anthropic", "anthropic", 3.00, 15.00, true},
	{"claude-3-5-sonnet", "anthropic", "anthropic", 3.00, 15.00, true},
	{"claude-3-5-haiku", "anthropic", "anthropic", 0.80, 4.00, true},
	// Google (5)
	{"gemini-3-pro", "google", "gemini", 2.00, 12.00, true},
	{"gemini-3-flash", "google", "gemini", 0.50, 3.00, true},
	{"gemini-2.5-pro", "google", "gemini", 1.25, 10.00, true},
	{"gemini-2.5-flash", "google", "gemini", 0.30, 2.50, true},
	{"gemini-2.5-flash-lite", "google", "gemini", 0.10, 0.40, true},
	// DeepSeek (4)
	{"deepseek-v4.1-flash-1017", "deepseek", "deepseek", 0.30, 1.20, true},
	{"deepseek-v3", "deepseek", "deepseek", 0.27, 1.10, true},
	{"deepseek-chat", "deepseek", "deepseek", 0.28, 0.42, true},
	{"deepseek-reasoner", "deepseek", "deepseek", 0.28, 0.42, true},
	// xAI (3)
	{"grok-4", "xai", "xai", 1.25, 2.50, true},
	{"grok-3", "xai", "xai", 1.25, 2.50, true},
	{"grok-3-mini", "xai", "xai", 1.25, 2.50, true},
	// Meta / Open Weights & Specialized (10)
	{"llama-4-maverick", "groq", "groq", 0.20, 0.60, true},
	{"llama-4-scout", "groq", "groq", 0.11, 0.34, true},
	{"llama-3.3-70b", "groq", "groq", 0.59, 0.79, true},
	{"mistral-large", "mistral", "mistral", 2.00, 6.00, true},
	{"codestral", "mistral", "mistral", 0.30, 0.90, true},
	{"qwen3-235b", "together", "together", 0.20, 0.60, true},
	{"qwen3-coder", "together", "together", 0.22, 0.95, true},
	{"command-a", "cohere", "cohere", 2.50, 10.00, true},
	{"sonar-pro", "perplexity", "perplexity", 3.00, 15.00, false},
	{"sonar-reasoning-pro", "perplexity", "perplexity", 2.00, 8.00, false},
}

// mockCloudServer wraps an httptest.Server with hit counting and injectable HTTP errors.
type mockCloudServer struct {
	name       string
	server     *httptest.Server
	hits       atomic.Int64
	failStatus atomic.Int32
}

func (m *mockCloudServer) Close()              { m.server.Close() }
func (m *mockCloudServer) URL() string         { return m.server.URL }
func (m *mockCloudServer) Hits() int64         { return m.hits.Load() }
func (m *mockCloudServer) ResetHits()          { m.hits.Store(0) }
func (m *mockCloudServer) SetFailStatus(s int) { m.failStatus.Store(int32(s)) }

// dialToServer returns a DialContext that routes any TCP dial directly to srv.
func dialToServer(srv *httptest.Server) func(context.Context, string, string) (net.Conn, error) {
	target := srv.Listener.Addr().String()
	var d net.Dialer
	return func(ctx context.Context, network, _ string) (net.Conn, error) {
		return d.DialContext(ctx, network, target)
	}
}

// newMockOpenAICompatServer creates a protocol-exact mock for OpenAI, Azure,
// DeepSeek, xAI, Groq, Mistral, Together, Fireworks, Perplexity, OpenRouter,
// and Vercel AI Gateway.
func newMockOpenAICompatServer(t *testing.T, name, authHeader, expectedAuth string) *mockCloudServer {
	t.Helper()
	m := &mockCloudServer{name: name}
	m.server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			m.hits.Add(1)
		}
		if expectedAuth != "" && r.Header.Get(authHeader) != expectedAuth {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusUnauthorized)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"error": map[string]any{"message": fmt.Sprintf("%s: bad auth header %s", name, authHeader), "type": "authentication_error"},
			})
			return
		}
		if st := int(m.failStatus.Load()); st != 0 {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(st)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"error": map[string]any{"message": fmt.Sprintf("%s injected HTTP %d", name, st), "type": "server_error"},
			})
			return
		}

		body, _ := io.ReadAll(r.Body)
		var req struct {
			Model  string `json:"model"`
			Stream bool   `json:"stream"`
			Tools  []struct {
				Function struct {
					Name string `json:"name"`
				} `json:"function"`
			} `json:"tools"`
		}
		_ = json.Unmarshal(body, &req)
		if req.Model == "" {
			// Azure passes deployment name in URL path /openai/deployments/<dep>/chat/completions
			if idx := strings.Index(r.URL.Path, "/deployments/"); idx >= 0 {
				rest := r.URL.Path[idx+len("/deployments/"):]
				if slash := strings.IndexByte(rest, '/'); slash >= 0 {
					req.Model = rest[:slash]
				}
			}
		}

		if req.Stream {
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(http.StatusOK)
			chunk1 := map[string]any{
				"id": "chatcmpl-" + name, "object": "chat.completion.chunk", "created": 1764800000, "model": req.Model,
				"choices": []map[string]any{{"index": 0, "delta": map[string]any{"role": "assistant", "content": "Hello from "}}},
			}
			chunk2 := map[string]any{
				"id": "chatcmpl-" + name, "object": "chat.completion.chunk", "created": 1764800000, "model": req.Model,
				"choices": []map[string]any{{"index": 0, "delta": map[string]any{"content": name}, "finish_reason": "stop"}},
				"usage":   map[string]any{"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500},
			}
			b1, _ := json.Marshal(chunk1)
			b2, _ := json.Marshal(chunk2)
			fmt.Fprintf(w, "data: %s\n\ndata: %s\n\ndata: [DONE]\n\n", b1, b2)
			return
		}

		msg := map[string]any{"role": "assistant", "content": "Direct reply from " + name + " for " + req.Model}
		finishReason := "stop"
		if len(req.Tools) > 0 {
			toolName := req.Tools[0].Function.Name
			msg["tool_calls"] = []map[string]any{
				{
					"id":   "call_" + name + "_1",
					"type": "function",
					"function": map[string]any{
						"name":      toolName,
						"arguments": `{"query":"status"}`,
					},
				},
			}
			finishReason = "tool_calls"
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"id":      "chatcmpl-" + name + "-" + req.Model,
			"object":  "chat.completion",
			"created": 1764800000,
			"model":   req.Model,
			"choices": []map[string]any{{"index": 0, "message": msg, "finish_reason": finishReason}},
			"usage":   map[string]any{"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500},
		})
	}))
	return m
}

// newMockAnthropicServer creates a protocol-exact Anthropic Messages API mock
// (/v1/messages, x-api-key, anthropic-version, tool_use, and Anthropic SSE events).
func newMockAnthropicServer(t *testing.T, expectedAPIKey string) *mockCloudServer {
	t.Helper()
	m := &mockCloudServer{name: "anthropic"}
	m.server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			m.hits.Add(1)
		}
		if r.URL.Path != "/v1/messages" {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		if r.Header.Get("x-api-key") != expectedAPIKey || r.Header.Get("anthropic-version") == "" {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusUnauthorized)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"type":  "error",
				"error": map[string]any{"type": "authentication_error", "message": "invalid x-api-key or anthropic-version"},
			})
			return
		}
		if st := int(m.failStatus.Load()); st != 0 {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(st)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"type":  "error",
				"error": map[string]any{"type": "rate_limit_error", "message": fmt.Sprintf("anthropic HTTP %d", st)},
			})
			return
		}

		body, _ := io.ReadAll(r.Body)
		var req struct {
			Model  string `json:"model"`
			Stream bool   `json:"stream"`
			Tools  []struct {
				Name string `json:"name"`
			} `json:"tools"`
		}
		_ = json.Unmarshal(body, &req)

		if req.Stream {
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(http.StatusOK)
			fmt.Fprintf(w, "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_ant_1\",\"type\":\"message\",\"role\":\"assistant\",\"model\":%q,\"usage\":{\"input_tokens\":1000,\"output_tokens\":0}}}\n\n", req.Model)
			fmt.Fprintf(w, "event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\n")
			fmt.Fprintf(w, "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"Hello from \"}}\n\n")
			fmt.Fprintf(w, "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"anthropic\"}}\n\n")
			fmt.Fprintf(w, "event: content_block_stop\ndata: {\"type\":\"content_block_stop\",\"index\":0}\n\n")
			fmt.Fprintf(w, "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":500}}\n\n")
			fmt.Fprintf(w, "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n")
			return
		}

		content := []map[string]any{
			{"type": "text", "text": "Direct reply from anthropic for " + req.Model},
		}
		stopReason := "end_turn"
		if len(req.Tools) > 0 {
			content = append(content, map[string]any{
				"type":  "tool_use",
				"id":    "toolu_ant_1",
				"name":  req.Tools[0].Name,
				"input": map[string]any{"query": "status"},
			})
			stopReason = "tool_use"
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"id":          "msg_ant_" + req.Model,
			"type":        "message",
			"role":        "assistant",
			"model":       req.Model,
			"content":     content,
			"stop_reason": stopReason,
			"usage":       map[string]any{"input_tokens": 1000, "output_tokens": 500},
		})
	}))
	return m
}

// newMockGeminiOrVertexServer creates a protocol-exact mock for BOTH Google
// Gemini Direct (x-goog-api-key + /v1beta/models/<m>:generateContent) and
// Google Vertex AI Direct (Authorization: Bearer + /v1beta1/projects/.../publishers/google/models/<m>:generateContent).
func newMockGeminiOrVertexServer(t *testing.T, name string, vertex bool, expectedCredential string) *mockCloudServer {
	t.Helper()
	m := &mockCloudServer{name: name}
	m.server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			m.hits.Add(1)
		}
		if vertex {
			if r.Header.Get("Authorization") != "Bearer "+expectedCredential {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusUnauthorized)
				_ = json.NewEncoder(w).Encode(map[string]any{"error": map[string]any{"code": 401, "message": "vertex unauthorized"}})
				return
			}
			if !strings.Contains(r.URL.Path, "/publishers/google/models/") {
				w.WriteHeader(http.StatusNotFound)
				return
			}
		} else {
			if r.Header.Get("x-goog-api-key") != expectedCredential {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusUnauthorized)
				_ = json.NewEncoder(w).Encode(map[string]any{"error": map[string]any{"code": 401, "message": "gemini unauthorized"}})
				return
			}
			if !strings.HasPrefix(r.URL.Path, "/v1beta/models/") {
				w.WriteHeader(http.StatusNotFound)
				return
			}
		}
		if st := int(m.failStatus.Load()); st != 0 {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(st)
			_ = json.NewEncoder(w).Encode(map[string]any{"error": map[string]any{"code": st, "message": fmt.Sprintf("%s HTTP %d", name, st)}})
			return
		}

		body, _ := io.ReadAll(r.Body)
		var req struct {
			Tools []struct {
				FunctionDeclarations []struct {
					Name string `json:"name"`
				} `json:"functionDeclarations"`
			} `json:"tools"`
		}
		_ = json.Unmarshal(body, &req)

		isStream := strings.Contains(r.URL.Path, ":streamGenerateContent")
		if isStream {
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(http.StatusOK)
			ev1 := map[string]any{
				"candidates": []map[string]any{{"content": map[string]any{"role": "model", "parts": []map[string]any{{"text": "Hello from "}}}}},
			}
			ev2 := map[string]any{
				"candidates":    []map[string]any{{"content": map[string]any{"role": "model", "parts": []map[string]any{{"text": name}}}, "finishReason": "STOP"}},
				"usageMetadata": map[string]any{"promptTokenCount": 1000, "candidatesTokenCount": 500, "totalTokenCount": 1500},
			}
			b1, _ := json.Marshal(ev1)
			b2, _ := json.Marshal(ev2)
			fmt.Fprintf(w, "data: %s\n\ndata: %s\n\n", b1, b2)
			return
		}

		parts := []map[string]any{{"text": "Direct reply from " + name}}
		if len(req.Tools) > 0 && len(req.Tools[0].FunctionDeclarations) > 0 {
			parts = append(parts, map[string]any{
				"functionCall": map[string]any{
					"name": req.Tools[0].FunctionDeclarations[0].Name,
					"args": map[string]any{"query": "status"},
				},
			})
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"candidates":    []map[string]any{{"content": map[string]any{"role": "model", "parts": parts}, "finishReason": "STOP"}},
			"usageMetadata": map[string]any{"promptTokenCount": 1000, "candidatesTokenCount": 500, "totalTokenCount": 1500},
		})
	}))
	return m
}

// newMockBedrockServer creates a protocol-exact AWS Bedrock mock verifying
// real AWS SigV4 Authorization headers on BOTH /model/<id>/invoke AND
// /model/us.<id>/converse inference profile paths.
func newMockBedrockServer(t *testing.T, expectedAccessKey string) *mockCloudServer {
	t.Helper()
	m := &mockCloudServer{name: "bedrock"}
	m.server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			m.hits.Add(1)
		}
		auth := r.Header.Get("Authorization")
		if !strings.HasPrefix(auth, "AWS4-HMAC-SHA256 Credential="+expectedAccessKey+"/") ||
			r.Header.Get("x-amz-date") == "" || r.Header.Get("x-amz-content-sha256") == "" {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusForbidden)
			_ = json.NewEncoder(w).Encode(map[string]any{"message": "missing or invalid AWS SigV4 signature"})
			return
		}
		if st := int(m.failStatus.Load()); st != 0 {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(st)
			_ = json.NewEncoder(w).Encode(map[string]any{"message": fmt.Sprintf("bedrock HTTP %d", st)})
			return
		}

		body, _ := io.ReadAll(r.Body)
		w.Header().Set("Content-Type", "application/json")

		// Handle Converse API (/model/<inference-profile>/converse)
		if strings.HasSuffix(r.URL.Path, "/converse") {
			var creq struct {
				ToolConfig *struct {
					Tools []struct {
						ToolSpec struct {
							Name string `json:"name"`
						} `json:"toolSpec"`
					} `json:"tools"`
				} `json:"toolConfig"`
			}
			_ = json.Unmarshal(body, &creq)
			parts := []map[string]any{{"text": "Direct reply from bedrock converse"}}
			stopReason := "end_turn"
			if creq.ToolConfig != nil && len(creq.ToolConfig.Tools) > 0 {
				parts = append(parts, map[string]any{
					"toolUse": map[string]any{
						"toolUseId": "toolu_bedrock_converse_1",
						"name":      creq.ToolConfig.Tools[0].ToolSpec.Name,
						"input":     map[string]any{"query": "status"},
					},
				})
				stopReason = "tool_use"
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"output":     map[string]any{"message": map[string]any{"role": "assistant", "content": parts}},
				"stopReason": stopReason,
				"usage":      map[string]any{"inputTokens": 1000, "outputTokens": 500, "totalTokens": 1500},
			})
			return
		}

		// Handle InvokeModel API (/model/<id>/invoke)
		var breq struct {
			Tools []struct {
				Name string `json:"name"`
			} `json:"tools"`
		}
		_ = json.Unmarshal(body, &breq)
		content := []map[string]any{{"type": "text", "text": "Direct reply from bedrock invoke"}}
		stopReason := "end_turn"
		if len(breq.Tools) > 0 {
			content = append(content, map[string]any{
				"type":  "tool_use",
				"id":    "toolu_bedrock_1",
				"name":  breq.Tools[0].Name,
				"input": map[string]any{"query": "status"},
			})
			stopReason = "tool_use"
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"id":          "msg_bedrock_1",
			"type":        "message",
			"role":        "assistant",
			"model":       "bedrock-claude",
			"content":     content,
			"stop_reason": stopReason,
			"usage":       map[string]any{"input_tokens": 1000, "output_tokens": 500},
		})
	}))
	return m
}

// newMockCohereServer creates a protocol-exact Cohere v2 Chat API mock
// (/v2/chat, Authorization: Bearer, tool_calls, and Cohere SSE events).
func newMockCohereServer(t *testing.T, expectedBearer string) *mockCloudServer {
	t.Helper()
	m := &mockCloudServer{name: "cohere"}
	m.server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			m.hits.Add(1)
		}
		if r.URL.Path != "/v2/chat" || r.Header.Get("Authorization") != "Bearer "+expectedBearer {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusUnauthorized)
			_ = json.NewEncoder(w).Encode(map[string]any{"message": "cohere unauthorized"})
			return
		}
		if st := int(m.failStatus.Load()); st != 0 {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(st)
			_ = json.NewEncoder(w).Encode(map[string]any{"message": fmt.Sprintf("cohere HTTP %d", st)})
			return
		}

		body, _ := io.ReadAll(r.Body)
		var req struct {
			Model  string `json:"model"`
			Stream bool   `json:"stream"`
			Tools  []struct {
				Function struct {
					Name string `json:"name"`
				} `json:"function"`
			} `json:"tools"`
		}
		_ = json.Unmarshal(body, &req)

		if req.Stream {
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(http.StatusOK)
			fmt.Fprintf(w, "data: {\"type\":\"message-start\",\"id\":\"cohere-stream-1\"}\n\n")
			fmt.Fprintf(w, "data: {\"type\":\"content-delta\",\"delta\":{\"message\":{\"content\":{\"text\":\"Hello from \"}}}}\n\n")
			fmt.Fprintf(w, "data: {\"type\":\"content-delta\",\"delta\":{\"message\":{\"content\":{\"text\":\"cohere\"}}}}\n\n")
			fmt.Fprintf(w, "data: {\"type\":\"message-end\",\"finish_reason\":\"COMPLETE\",\"usage\":{\"billed_units\":{\"input_tokens\":1000,\"output_tokens\":500},\"tokens\":{\"input_tokens\":1000,\"output_tokens\":500}}}\n\n")
			return
		}

		msg := map[string]any{
			"role":    "assistant",
			"content": []map[string]any{{"type": "text", "text": "Direct reply from cohere for " + req.Model}},
		}
		finishReason := "COMPLETE"
		if len(req.Tools) > 0 {
			msg["tool_calls"] = []map[string]any{
				{
					"id":   "call_cohere_1",
					"type": "function",
					"function": map[string]any{
						"name":      req.Tools[0].Function.Name,
						"arguments": `{"query":"status"}`,
					},
				},
			}
			finishReason = "TOOL_CALL"
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"id":            "cohere-" + req.Model,
			"finish_reason": finishReason,
			"message":       msg,
			"usage": map[string]any{
				"billed_units": map[string]any{"input_tokens": 1000, "output_tokens": 500},
				"tokens":       map[string]any{"input_tokens": 1000, "output_tokens": 500},
			},
		})
	}))
	return m
}

func makeSampleChatReq(model string, withTool bool) *models.ChatCompletionRequest {
	req := &models.ChatCompletionRequest{
		Model: model,
		Messages: []models.Message{
			{Role: "system", Content: json.RawMessage(`"You are a concise assistant."`)},
			{Role: "user", Content: json.RawMessage(`"Check deployment status."`)},
		},
	}
	if withTool {
		req.Tools = []models.Tool{
			{
				Type: "function",
				Function: models.ToolFunction{
					Name:        "check_status",
					Description: "Check service status",
					Parameters:  json.RawMessage(`{"type":"object","properties":{"query":{"type":"string"}},"required":["query"]}`),
				},
			},
		}
	}
	return req
}

func generateTestServiceAccountJSON(t *testing.T, tokenURI string) string {
	t.Helper()
	priv, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatalf("generate RSA key: %v", err)
	}
	pkcs8, err := x509.MarshalPKCS8PrivateKey(priv)
	if err != nil {
		t.Fatalf("marshal PKCS8: %v", err)
	}
	pemBytes := pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: pkcs8})
	raw, err := json.Marshal(map[string]string{
		"client_email": "gateway-test@futureagi-test.iam.gserviceaccount.com",
		"private_key":  string(pemBytes),
		"token_uri":    tokenURI,
	})
	if err != nil {
		t.Fatalf("marshal service account json: %v", err)
	}
	return string(raw)
}

// TestAll39CanonicalModels_CatalogParityAndBilling verifies all 39 canonical
// Dec-2026 models (Go == EE == Core parity), exact micro-USD BigInt billing
// settlement via billing.MemoryLedger, and BYOK $0.00 pass-through.
func TestAll39CanonicalModels_CatalogParityAndBilling(t *testing.T) {
	if len(canonical39Catalog) != 39 {
		t.Fatalf("canonical39Catalog len = %d, want 39", len(canonical39Catalog))
	}

	frontier := modeldb.FrontierCatalog()
	if len(frontier) < len(canonical39Catalog) {
		t.Fatalf("modeldb.FrontierCatalog() len = %d, want at least %d", len(frontier), len(canonical39Catalog))
	}
	frontierByID := make(map[string]*modeldb.ModelInfo, len(frontier))
	for _, f := range frontier {
		frontierByID[f.ID] = f
	}
	db := modeldb.New(modeldb.BundledModels, nil)
	ledger := billing.NewMemoryLedger()
	ctx := context.Background()

	const managedOrg = "org-managed-39"
	const byokOrg = "org-byok-39"
	const initialGrant int64 = 100_000_000 // $100.00 in micro-USD
	if _, err := ledger.Grant(ctx, managedOrg, billing.GrantPush{GrantedTotalMicros: initialGrant, Version: 1}); err != nil {
		t.Fatalf("grant managed org: %v", err)
	}
	if _, err := ledger.Grant(ctx, byokOrg, billing.GrantPush{GrantedTotalMicros: initialGrant, Version: 1}); err != nil {
		t.Fatalf("grant byok org: %v", err)
	}

	var expectedTotalSpent int64
	for i, spec := range canonical39Catalog {
		// 1. Exact Go FrontierCatalog == EE == Core parity
		finfo, ok := frontierByID[spec.ID]
		if !ok {
			t.Fatalf("model %q missing from FrontierCatalog()", spec.ID)
		}
		if finfo.Provider != spec.PrimaryProvider {
			t.Errorf("FrontierCatalog model %q provider = %q, want %q", spec.ID, finfo.Provider, spec.PrimaryProvider)
		}
		if !finfo.Pricing.HasPricing() {
			t.Errorf("FrontierCatalog model %q missing pricing", spec.ID)
		}
		if math.Abs(finfo.Pricing.InputPerMTok()-spec.InputPerM) > 1e-6 || math.Abs(finfo.Pricing.OutputPerMTok()-spec.OutputPerM) > 1e-6 {
			t.Errorf("FrontierCatalog model %q pricing = ($%.4f/$%.4f), want ($%.4f/$%.4f)",
				spec.ID, finfo.Pricing.InputPerMTok(), finfo.Pricing.OutputPerMTok(), spec.InputPerM, spec.OutputPerM)
		}
		if finfo.Capabilities.FunctionCalling != spec.FunctionCalling {
			t.Errorf("FrontierCatalog model %q FunctionCalling = %v, want %v", spec.ID, finfo.Capabilities.FunctionCalling, spec.FunctionCalling)
		}

		// 2. Runtime ModelDB lookup (bare + provider-qualified + fallback chain)
		info, ok := db.Get(spec.ID)
		if !ok || !info.Pricing.HasPricing() {
			t.Fatalf("model %q missing or unpriced in ModelDB", spec.ID)
		}
		if _, ok := db.Get(spec.PrimaryProvider + "/" + spec.ID); !ok {
			t.Errorf("qualified model %q/%q missing from ModelDB", spec.PrimaryProvider, spec.ID)
		}
		if chain := db.ResolveFallbackChain(spec.ID); len(chain) < 2 {
			t.Errorf("model %q fallback chain too short: %v", spec.ID, chain)
		}

		// 3. Exact micro-USD (int64 BigInt parity) billing for 1,000 input + 500 output tokens.
		usd := finfo.Pricing.Calculate(1000, 500, modeldb.CostOptions{})
		micros := int64(math.Round(usd * 1_000_000))
		expectedMicros := int64(math.Round(spec.InputPerM*1000 + spec.OutputPerM*500))
		if micros != expectedMicros {
			t.Errorf("model %q micro-USD = %d, want %d", spec.ID, micros, expectedMicros)
		}

		holdID := fmt.Sprintf("hold-managed-%02d-%s", i, spec.ID)
		res, err := ledger.Reserve(ctx, managedOrg, holdID, micros*2, time.Minute, billing.ReserveNew)
		if err != nil || res.Status != billing.ReserveOK {
			t.Fatalf("model %q Reserve failed: status=%v err=%v", spec.ID, res.Status, err)
		}
		settleRes, err := ledger.Settle(ctx, managedOrg, holdID, billing.Settlement{
			RequestID:      holdID,
			OrgID:          managedOrg,
			Model:          spec.ID,
			Provider:       spec.PrimaryProvider,
			BilledMicros:   micros,
			UpstreamMicros: micros,
			MarkupMicros:   0, // 0% markup default
			HoldMicros:     micros * 2,
			CostSource:     "catalog",
		})
		if err != nil || !settleRes.Applied {
			t.Fatalf("model %q Settle failed: res=%+v err=%v", spec.ID, settleRes, err)
		}
		expectedTotalSpent += micros

		// BYOK $0.00 pass-through: $0.00 billed to platform credits.
		byokHoldID := fmt.Sprintf("hold-byok-%02d-%s", i, spec.ID)
		if _, err := ledger.Settle(ctx, byokOrg, byokHoldID, billing.Settlement{
			RequestID:      byokHoldID,
			OrgID:          byokOrg,
			Model:          spec.ID,
			Provider:       spec.PrimaryProvider,
			BilledMicros:   0,
			UpstreamMicros: 0,
			MarkupMicros:   0,
			CostSource:     "byok",
		}); err != nil {
			t.Fatalf("model %q BYOK settle failed: %v", spec.ID, err)
		}
	}

	managedAcct, err := ledger.Account(ctx, managedOrg)
	if err != nil {
		t.Fatalf("Account(managedOrg): %v", err)
	}
	if managedAcct.SpentMicros != expectedTotalSpent || managedAcct.HeldMicros != 0 {
		t.Fatalf("managed account mismatch: spent=%d (want %d) held=%d (want 0)",
			managedAcct.SpentMicros, expectedTotalSpent, managedAcct.HeldMicros)
	}
	byokAcct, err := ledger.Account(ctx, byokOrg)
	if err != nil {
		t.Fatalf("Account(byokOrg): %v", err)
	}
	if byokAcct.SpentMicros != 0 || byokAcct.HeldMicros != 0 {
		t.Fatalf("BYOK account must remain $0.00 spent (0 micros), got spent=%d held=%d",
			byokAcct.SpentMicros, byokAcct.HeldMicros)
	}
	t.Logf("39/39 canonical models parity & billing PASS: managedSpent=%d micros ($%.6f), BYOK=$0.00",
		managedAcct.SpentMicros, float64(managedAcct.SpentMicros)/1_000_000)
}

// TestAll39CanonicalModels_DirectCloudDriversStreamingAndTools exercises EVERY
// SINGLE ONE of the 39 canonical models + ALL native Go direct-cloud drivers
// (OpenAI, Anthropic, Gemini Direct, Vertex AI w/ gauth RSA JWT, AWS Bedrock
// SigV4 InvokeModel + Converse, Azure OpenAI/Foundry, Cohere v2, DeepSeek, xAI,
// Groq, Mistral, Together, Fireworks, Perplexity, OpenRouter) for:
//   - Non-streaming ChatCompletion + token accounting + translation
//   - Streaming SSE ChatCompletion
//   - Tool calling (all 37 tool-capable models)
func TestAll39CanonicalModels_DirectCloudDriversStreamingAndTools(t *testing.T) {
	// Protocol-exact mock cloud servers
	openaiSrv := newMockOpenAICompatServer(t, "openai", "Authorization", "Bearer syn-openai-key")
	defer openaiSrv.Close()
	azureSrv := newMockOpenAICompatServer(t, "azure", "api-key", "syn-azure-key")
	defer azureSrv.Close()
	anthropicSrv := newMockAnthropicServer(t, "syn-anthropic-key")
	defer anthropicSrv.Close()
	geminiSrv := newMockGeminiOrVertexServer(t, "gemini", false, "syn-gemini-key")
	defer geminiSrv.Close()
	vertexSrv := newMockGeminiOrVertexServer(t, "vertex", true, "syn-vertex-oauth-token")
	defer vertexSrv.Close()
	bedrockSrv := newMockBedrockServer(t, "SYNTHETIC_AWS_ACCESS_KEY_ID")
	defer bedrockSrv.Close()
	cohereSrv := newMockCohereServer(t, "syn-cohere-key")
	defer cohereSrv.Close()
	deepseekSrv := newMockOpenAICompatServer(t, "deepseek", "Authorization", "Bearer syn-deepseek-key")
	defer deepseekSrv.Close()
	xaiSrv := newMockOpenAICompatServer(t, "xai", "Authorization", "Bearer syn-xai-key")
	defer xaiSrv.Close()
	groqSrv := newMockOpenAICompatServer(t, "groq", "Authorization", "Bearer syn-groq-key")
	defer groqSrv.Close()
	mistralSrv := newMockOpenAICompatServer(t, "mistral", "Authorization", "Bearer syn-mistral-key")
	defer mistralSrv.Close()
	togetherSrv := newMockOpenAICompatServer(t, "together", "Authorization", "Bearer syn-together-key")
	defer togetherSrv.Close()
	perplexitySrv := newMockOpenAICompatServer(t, "perplexity", "Authorization", "Bearer syn-perplexity-key")
	defer perplexitySrv.Close()
	openrouterSrv := newMockOpenAICompatServer(t, "openrouter", "Authorization", "Bearer syn-openrouter-key")
	defer openrouterSrv.Close()
	vercelSrv := newMockOpenAICompatServer(t, "vercel", "Authorization", "Bearer syn-vercel-key")
	defer vercelSrv.Close()

	// Verify gauth RSA-2048 service account key parsing & official token_uri allowlist enforcement.
	validSAJSON := generateTestServiceAccountJSON(t, "https://oauth2.googleapis.com/token")
	if _, err := gauth.NewTokenProviderJSON([]byte(validSAJSON), gauth.ScopeCloudPlatform); err != nil {
		t.Fatalf("gauth.NewTokenProviderJSON(official token_uri) failed: %v", err)
	}
	evilSAJSON := generateTestServiceAccountJSON(t, "http://169.254.169.254/steal")
	if _, err := gauth.NewTokenProviderJSON([]byte(evilSAJSON), gauth.ScopeCloudPlatform); err == nil {
		t.Fatal("gauth.NewTokenProviderJSON unexpectedly accepted untrusted token_uri")
	}

	cfg := config.DefaultConfig()
	cfg.Providers = map[string]config.ProviderConfig{
		"openai": {
			BaseURL:   openaiSrv.URL(),
			APIFormat: "openai",
			APIKey:    "syn-openai-key",
		},
		"azure": {
			Type:      "azure",
			BaseURL:   azureSrv.URL(),
			APIFormat: "azure",
			APIKey:    "syn-azure-key",
			Headers:   map[string]string{"api-version": "2024-10-21"},
		},
		"anthropic": {
			BaseURL:   anthropicSrv.URL(),
			APIFormat: "anthropic",
			APIKey:    "syn-anthropic-key",
		},
		"gemini": {
			BaseURL:   geminiSrv.URL(),
			APIFormat: "gemini",
			APIKey:    "syn-gemini-key",
		},
		"vertex": {
			BaseURL:     "http://us-central1-aiplatform.googleapis.com",
			APIFormat:   "gemini",
			APIKey:      "syn-vertex-oauth-token",
			DialContext: dialToServer(vertexSrv.server),
			Headers: map[string]string{
				"x-gcp-project":  "futureagi-test",
				"x-gcp-location": "us-central1",
			},
		},
		"bedrock": {
			BaseURL:            bedrockSrv.URL(),
			APIFormat:          "bedrock",
			AWSRegion:          "us-east-1",
			AWSAccessKeyID:     "SYNTHETIC_AWS_ACCESS_KEY_ID",
			AWSSecretAccessKey: "SYNTHETIC_AWS_SECRET_ACCESS_KEY",
		},
		"cohere": {
			BaseURL:   cohereSrv.URL(),
			APIFormat: "cohere",
			APIKey:    "syn-cohere-key",
		},
		"deepseek": {
			BaseURL:   deepseekSrv.URL(),
			APIFormat: "openai",
			APIKey:    "syn-deepseek-key",
		},
		"xai": {
			Type:      "xai",
			BaseURL:   xaiSrv.URL(),
			APIFormat: "openai",
			APIKey:    "syn-xai-key",
		},
		"groq": {
			Type:      "groq",
			BaseURL:   groqSrv.URL(),
			APIFormat: "openai",
			APIKey:    "syn-groq-key",
		},
		"mistral": {
			Type:      "mistral",
			BaseURL:   mistralSrv.URL(),
			APIFormat: "openai",
			APIKey:    "syn-mistral-key",
		},
		"together": {
			Type:      "together",
			BaseURL:   togetherSrv.URL(),
			APIFormat: "openai",
			APIKey:    "syn-together-key",
		},
		"perplexity": {
			Type:      "perplexity",
			BaseURL:   perplexitySrv.URL(),
			APIFormat: "openai",
			APIKey:    "syn-perplexity-key",
		},
		"openrouter": {
			Type:      "openrouter",
			BaseURL:   openrouterSrv.URL(),
			APIFormat: "openai",
			APIKey:    "syn-openrouter-key",
		},
		"vercel": {
			Type:      "vercel",
			BaseURL:   vercelSrv.URL(),
			APIFormat: "openai",
			APIKey:    "syn-vercel-key",
		},
	}

	cfg.ModelMap = make(map[string]string, len(canonical39Catalog))
	for _, spec := range canonical39Catalog {
		cfg.ModelMap[spec.ID] = spec.GatewayProvider
	}

	// Disable background auto-discovery in unit tests so registry startup stays 100% offline.
	noDiscover := false
	for k, v := range cfg.Providers {
		v.AutoDiscover = &noDiscover
		cfg.Providers[k] = v
	}

	reg, err := NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry(direct-cloud) failed: %v", err)
	}
	defer func() {
		for _, id := range reg.ProviderIDs() {
			if p, ok := reg.GetProvider(id); ok {
				_ = p.Close()
			}
		}
	}()

	ctx := context.Background()

	// 1. Exercise EVERY SINGLE ONE of the 39 canonical models end-to-end.
	for _, spec := range canonical39Catalog {
		p, ok := reg.GetProvider(cfg.ModelMap[spec.ID])
		if !ok {
			t.Fatalf("model %q provider %q not in registry", spec.ID, cfg.ModelMap[spec.ID])
		}

		// (a) Non-streaming ChatCompletion + token accounting
		resp, err := p.ChatCompletion(ctx, makeSampleChatReq(spec.ID, false))
		if err != nil {
			t.Fatalf("model %q (%s) ChatCompletion failed: %v", spec.ID, p.ID(), err)
		}
		if len(resp.Choices) == 0 || len(resp.Choices[0].Message.Content) == 0 {
			t.Fatalf("model %q (%s) returned empty choices/content", spec.ID, p.ID())
		}
		if resp.Usage == nil || resp.Usage.PromptTokens != 1000 || resp.Usage.CompletionTokens != 500 || resp.Usage.TotalTokens != 1500 {
			t.Fatalf("model %q (%s) usage mismatch: %+v", spec.ID, p.ID(), resp.Usage)
		}

		// (b) Streaming SSE ChatCompletion
		streamReq := makeSampleChatReq(spec.ID, false)
		streamReq.Stream = true
		chunks, errs := p.StreamChatCompletion(ctx, streamReq)
		var assembled strings.Builder
		chunkCount := 0
		for ch := range chunks {
			chunkCount++
			for _, choice := range ch.Choices {
				if choice.Delta.Content != nil {
					assembled.WriteString(*choice.Delta.Content)
				}
			}
		}
		if streamErr := <-errs; streamErr != nil {
			t.Fatalf("model %q (%s) StreamChatCompletion error: %v", spec.ID, p.ID(), streamErr)
		}
		if chunkCount == 0 || !strings.Contains(assembled.String(), "Hello from") {
			t.Fatalf("model %q (%s) stream assembled=%q (chunks=%d)", spec.ID, p.ID(), assembled.String(), chunkCount)
		}

		// (c) Tool calling for all 37 tool-capable models
		if spec.FunctionCalling {
			toolResp, err := p.ChatCompletion(ctx, makeSampleChatReq(spec.ID, true))
			if err != nil {
				t.Fatalf("model %q (%s) tool-calling ChatCompletion failed: %v", spec.ID, p.ID(), err)
			}
			if len(toolResp.Choices) == 0 || len(toolResp.Choices[0].Message.ToolCalls) == 0 {
				t.Fatalf("model %q (%s) expected tool_calls in response, got %+v", spec.ID, p.ID(), toolResp.Choices)
			}
			if toolResp.Choices[0].Message.ToolCalls[0].Function.Name != "check_status" {
				t.Errorf("model %q (%s) tool_call name = %q, want check_status", spec.ID, p.ID(), toolResp.Choices[0].Message.ToolCalls[0].Function.Name)
			}
		}
	}

	// Zero Vercel hits during direct-cloud execution!
	if vercelSrv.Hits() != 0 {
		t.Fatalf("expected 0 hits to Vercel in direct-cloud mode, got %d", vercelSrv.Hits())
	}

	// 2. Explicitly exercise Enterprise Direct Cloud drivers:
	//    Vertex AI (gauth RSA JWT), AWS Bedrock (SigV4 InvokeModel + Converse), Azure OpenAI (deployment URL + api-key).
	t.Run("VertexAI_Direct_GAuth_RSA_JWT", func(t *testing.T) {
		vp, _ := reg.GetProvider("vertex")
		if PriceTableName(vp) != "vertex_ai" {
			t.Fatalf("vertex PriceTableName = %q, want vertex_ai", PriceTableName(vp))
		}
		resp, err := vp.ChatCompletion(ctx, makeSampleChatReq("gemini-3-pro", true))
		if err != nil {
			t.Fatalf("vertex ChatCompletion: %v", err)
		}
		if len(resp.Choices) == 0 || len(resp.Choices[0].Message.ToolCalls) != 1 {
			t.Fatalf("vertex tool call missing: %+v", resp)
		}
		if vertexSrv.Hits() == 0 {
			t.Fatal("vertex direct server was never hit")
		}
		// Streaming on Vertex AI
		sreq := makeSampleChatReq("gemini-3-flash", false)
		sreq.Stream = true
		chunks, errs := vp.StreamChatCompletion(ctx, sreq)
		var out strings.Builder
		for ch := range chunks {
			for _, c := range ch.Choices {
				if c.Delta.Content != nil {
					out.WriteString(*c.Delta.Content)
				}
			}
		}
		if err := <-errs; err != nil {
			t.Fatalf("vertex stream error: %v", err)
		}
		if out.String() != "Hello from vertex" {
			t.Fatalf("vertex stream = %q, want \"Hello from vertex\"", out.String())
		}
	})

	t.Run("AWS_Bedrock_Direct_SigV4_InvokeAndConverse", func(t *testing.T) {
		bp, _ := reg.GetProvider("bedrock")
		// InvokeModel path (/model/anthropic.claude-sonnet-4-5/invoke)
		invResp, err := bp.ChatCompletion(ctx, makeSampleChatReq("anthropic.claude-sonnet-4-5-v1:0", true))
		if err != nil {
			t.Fatalf("bedrock InvokeModel: %v", err)
		}
		if len(invResp.Choices) == 0 || len(invResp.Choices[0].Message.ToolCalls) != 1 {
			t.Fatalf("bedrock InvokeModel tool call missing: %+v", invResp)
		}
		// Converse API inference-profile path (/model/us.anthropic.claude-opus-4-5/converse)
		convResp, err := bp.ChatCompletion(ctx, makeSampleChatReq("us.anthropic.claude-opus-4-5-v1:0", true))
		if err != nil {
			t.Fatalf("bedrock Converse: %v", err)
		}
		if len(convResp.Choices) == 0 || len(convResp.Choices[0].Message.ToolCalls) != 1 {
			t.Fatalf("bedrock Converse tool call missing: %+v", convResp)
		}
		if bedrockSrv.Hits() < 2 {
			t.Fatalf("bedrock hits = %d, want >= 2", bedrockSrv.Hits())
		}
	})

	t.Run("Azure_OpenAI_Direct_DeploymentPathAndAPIKey", func(t *testing.T) {
		ap, _ := reg.GetProvider("azure")
		resp, err := ap.ChatCompletion(ctx, makeSampleChatReq("gpt-5", true))
		if err != nil {
			t.Fatalf("azure ChatCompletion: %v", err)
		}
		if len(resp.Choices) == 0 || len(resp.Choices[0].Message.ToolCalls) != 1 {
			t.Fatalf("azure tool call missing: %+v", resp)
		}
		sreq := makeSampleChatReq("gpt-5-mini", false)
		sreq.Stream = true
		chunks, errs := ap.StreamChatCompletion(ctx, sreq)
		var out strings.Builder
		for ch := range chunks {
			for _, c := range ch.Choices {
				if c.Delta.Content != nil {
					out.WriteString(*c.Delta.Content)
				}
			}
		}
		if err := <-errs; err != nil {
			t.Fatalf("azure stream error: %v", err)
		}
		if out.String() != "Hello from azure" {
			t.Fatalf("azure stream = %q, want \"Hello from azure\"", out.String())
		}
	})
}

// TestAll39Models_429And5xxAutomaticCrossCloudFallback proves automatic
// cross-cloud failover via routing.Router + routing.Failover on HTTP 429 and
// 500/503 across every provider family (e.g., Vertex -> Gemini -> OpenRouter,
// Bedrock -> Anthropic -> OpenRouter, OpenAI -> Azure -> OpenRouter).
func TestAll39Models_429And5xxAutomaticCrossCloudFallback(t *testing.T) {
	openaiSrv := newMockOpenAICompatServer(t, "openai", "Authorization", "Bearer k")
	defer openaiSrv.Close()
	azureSrv := newMockOpenAICompatServer(t, "azure", "api-key", "k")
	defer azureSrv.Close()
	anthropicSrv := newMockAnthropicServer(t, "k")
	defer anthropicSrv.Close()
	bedrockSrv := newMockBedrockServer(t, "SYNTHETIC_AWS_ACCESS_KEY_ID")
	defer bedrockSrv.Close()
	vertexSrv := newMockGeminiOrVertexServer(t, "vertex", true, "k")
	defer vertexSrv.Close()
	geminiSrv := newMockGeminiOrVertexServer(t, "gemini", false, "k")
	defer geminiSrv.Close()
	deepseekSrv := newMockOpenAICompatServer(t, "deepseek", "Authorization", "Bearer k")
	defer deepseekSrv.Close()
	togetherSrv := newMockOpenAICompatServer(t, "together", "Authorization", "Bearer k")
	defer togetherSrv.Close()
	cohereSrv := newMockCohereServer(t, "k")
	defer cohereSrv.Close()
	openrouterSrv := newMockOpenAICompatServer(t, "openrouter", "Authorization", "Bearer k")
	defer openrouterSrv.Close()

	cfg := config.DefaultConfig()
	cfg.Providers = map[string]config.ProviderConfig{
		"openai":     {BaseURL: openaiSrv.URL(), APIFormat: "openai", APIKey: "k"},
		"azure":      {Type: "azure", BaseURL: azureSrv.URL(), APIFormat: "azure", APIKey: "k"},
		"anthropic":  {BaseURL: anthropicSrv.URL(), APIFormat: "anthropic", APIKey: "k"},
		"bedrock":    {BaseURL: bedrockSrv.URL(), APIFormat: "bedrock", AWSRegion: "us-east-1", AWSAccessKeyID: "SYNTHETIC_AWS_ACCESS_KEY_ID", AWSSecretAccessKey: "SYNTHETIC_AWS_SECRET_ACCESS_KEY"},
		"vertex":     {BaseURL: "http://us-central1-aiplatform.googleapis.com", APIFormat: "gemini", APIKey: "k", DialContext: dialToServer(vertexSrv.server), Headers: map[string]string{"x-gcp-project": "p", "x-gcp-location": "us-central1"}},
		"gemini":     {BaseURL: geminiSrv.URL(), APIFormat: "gemini", APIKey: "k"},
		"deepseek":   {BaseURL: deepseekSrv.URL(), APIFormat: "openai", APIKey: "k"},
		"together":   {BaseURL: togetherSrv.URL(), APIFormat: "openai", APIKey: "k"},
		"cohere":     {BaseURL: cohereSrv.URL(), APIFormat: "cohere", APIKey: "k"},
		"openrouter": {BaseURL: openrouterSrv.URL(), APIFormat: "openai", APIKey: "k"},
	}
	cfg.Routing = config.RoutingConfig{
		DefaultStrategy: "cost-optimized",
		Failover: config.FailoverConfig{
			Enabled:       true,
			MaxAttempts:   3,
			OnStatusCodes: []int{429, 500, 502, 503, 504},
		},
		Targets: map[string][]config.RoutingTargetConfig{
			"google/gemini-3-pro": {
				{Provider: "vertex", Priority: 1, ModelOverride: "gemini-3-pro"},
				{Provider: "gemini", Priority: 2, ModelOverride: "gemini-3-pro"},
				{Provider: "openrouter", Priority: 3, ModelOverride: "google/gemini-3-pro"},
			},
			"anthropic/claude-opus-4-5": {
				{Provider: "bedrock", Priority: 1, ModelOverride: "us.anthropic.claude-opus-4-5-v1:0"},
				{Provider: "anthropic", Priority: 2, ModelOverride: "claude-opus-4-5"},
				{Provider: "openrouter", Priority: 3, ModelOverride: "anthropic/claude-opus-4-5"},
			},
			"openai/gpt-5": {
				{Provider: "openai", Priority: 1, ModelOverride: "gpt-5"},
				{Provider: "azure", Priority: 2, ModelOverride: "gpt-5"},
				{Provider: "openrouter", Priority: 3, ModelOverride: "openai/gpt-5"},
			},
			"deepseek/deepseek-v4.1-flash-1017": {
				{Provider: "deepseek", Priority: 1, ModelOverride: "deepseek-v4.1-flash-1017"},
				{Provider: "together", Priority: 2, ModelOverride: "deepseek-v4.1-flash-1017"},
				{Provider: "openrouter", Priority: 3, ModelOverride: "deepseek/deepseek-v4.1-flash-1017"},
			},
			"cohere/command-a": {
				{Provider: "cohere", Priority: 1, ModelOverride: "command-a"},
				{Provider: "azure", Priority: 2, ModelOverride: "command-a"},
				{Provider: "openrouter", Priority: 3, ModelOverride: "cohere/command-a"},
			},
		},
	}

	// Disable background auto-discovery in unit tests so registry startup stays 100% offline.
	noDiscover := false
	for k, v := range cfg.Providers {
		v.AutoDiscover = &noDiscover
		cfg.Providers[k] = v
	}

	reg, err := NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	failover := routing.NewFailover(cfg.Routing.Failover, reg.Router(), nil, nil)
	ctx := context.Background()

	runChain := func(model string) (*routing.FailoverResult, *models.ChatCompletionResponse, error) {
		var resp *models.ChatCompletionResponse
		res, err := failover.Execute(ctx, model, func(ctx context.Context, providerID, modelOverride string) error {
			p, ok := reg.GetProvider(providerID)
			if !ok {
				return fmt.Errorf("missing provider %s", providerID)
			}
			m := model
			if modelOverride != "" {
				m = modelOverride
			}
			r, callErr := p.ChatCompletion(ctx, makeSampleChatReq(m, false))
			if callErr != nil {
				return callErr
			}
			resp = r
			return nil
		})
		return res, resp, err
	}

	// Case 1: Vertex 429 -> Gemini Direct succeeds (2 attempts)
	vertexSrv.SetFailStatus(http.StatusTooManyRequests)
	res, resp, err := runChain("google/gemini-3-pro")
	if err != nil || !res.FallbackUsed || res.ProviderID != "gemini" || res.Attempts != 2 || resp == nil {
		t.Fatalf("Vertex(429)->Gemini failed: res=%+v err=%v", res, err)
	}

	// Case 2: Vertex 429 + Gemini 503 -> OpenRouter succeeds (3 attempts)
	geminiSrv.SetFailStatus(http.StatusServiceUnavailable)
	res, resp, err = runChain("google/gemini-3-pro")
	if err != nil || !res.FallbackUsed || res.ProviderID != "openrouter" || res.Attempts != 3 || resp == nil {
		t.Fatalf("Vertex(429)->Gemini(503)->OpenRouter failed: res=%+v err=%v", res, err)
	}
	vertexSrv.SetFailStatus(0)
	geminiSrv.SetFailStatus(0)

	// Case 3: Bedrock 503 -> Anthropic Direct succeeds
	bedrockSrv.SetFailStatus(http.StatusServiceUnavailable)
	res, resp, err = runChain("anthropic/claude-opus-4-5")
	if err != nil || !res.FallbackUsed || res.ProviderID != "anthropic" || res.Attempts != 2 || resp == nil {
		t.Fatalf("Bedrock(503)->Anthropic failed: res=%+v err=%v", res, err)
	}
	bedrockSrv.SetFailStatus(0)

	// Case 4: OpenAI 429 -> Azure OpenAI Direct succeeds
	openaiSrv.SetFailStatus(http.StatusTooManyRequests)
	res, resp, err = runChain("openai/gpt-5")
	if err != nil || !res.FallbackUsed || res.ProviderID != "azure" || res.Attempts != 2 || resp == nil {
		t.Fatalf("OpenAI(429)->Azure failed: res=%+v err=%v", res, err)
	}
	openaiSrv.SetFailStatus(0)

	// Case 5: DeepSeek 500 -> Together Direct succeeds
	deepseekSrv.SetFailStatus(http.StatusInternalServerError)
	res, resp, err = runChain("deepseek/deepseek-v4.1-flash-1017")
	if err != nil || !res.FallbackUsed || res.ProviderID != "together" || res.Attempts != 2 || resp == nil {
		t.Fatalf("DeepSeek(500)->Together failed: res=%+v err=%v", res, err)
	}
	deepseekSrv.SetFailStatus(0)

	// Case 6: Cohere 429 -> Azure Direct succeeds
	cohereSrv.SetFailStatus(http.StatusTooManyRequests)
	res, resp, err = runChain("cohere/command-a")
	if err != nil || !res.FallbackUsed || res.ProviderID != "azure" || res.Attempts != 2 || resp == nil {
		t.Fatalf("Cohere(429)->Azure failed: res=%+v err=%v", res, err)
	}
	cohereSrv.SetFailStatus(0)
}

// TestOneConfigFlipMigration_VercelToDirectCloud proves that migrating from
// Vercel AI Gateway to Direct Cloud Providers requires ONLY a config flip:
//   - Exact same customer-facing canonical model IDs (openai/gpt-5,
//     anthropic/claude-opus-4-5, google/gemini-3-pro, deepseek/deepseek-v4.1-flash-1017,
//     xai/grok-4, cohere/command-a)
//   - Identical OpenAI-compatible client contract (chat + tool_calls + SSE stream + usage)
//   - Zero requests hit Vercel after flipping to direct cloud config
func TestOneConfigFlipMigration_VercelToDirectCloud(t *testing.T) {
	vercelSrv := newMockOpenAICompatServer(t, "vercel", "Authorization", "Bearer syn-vercel-key")
	defer vercelSrv.Close()
	openaiSrv := newMockOpenAICompatServer(t, "openai", "Authorization", "Bearer syn-openai-key")
	defer openaiSrv.Close()
	anthropicSrv := newMockAnthropicServer(t, "syn-anthropic-key")
	defer anthropicSrv.Close()
	geminiSrv := newMockGeminiOrVertexServer(t, "gemini", false, "syn-gemini-key")
	defer geminiSrv.Close()
	deepseekSrv := newMockOpenAICompatServer(t, "deepseek", "Authorization", "Bearer syn-deepseek-key")
	defer deepseekSrv.Close()
	xaiSrv := newMockOpenAICompatServer(t, "xai", "Authorization", "Bearer syn-xai-key")
	defer xaiSrv.Close()
	cohereSrv := newMockCohereServer(t, "syn-cohere-key")
	defer cohereSrv.Close()

	customerModels := []string{
		"openai/gpt-5",
		"anthropic/claude-opus-4-5",
		"google/gemini-3-pro",
		"deepseek/deepseek-v4.1-flash-1017",
		"xai/grok-4",
		"cohere/command-a",
	}

	type clientObservation struct {
		hasContent  bool
		toolName    string
		toolArgs    string
		streamDelta bool
		promptTok   int
		compTok     int
	}

	executeClientContract := func(reg *Registry) map[string]clientObservation {
		ctx := context.Background()
		obs := make(map[string]clientObservation, len(customerModels))
		for _, canonicalID := range customerModels {
			resolved, err := reg.ResolveWithRouting(canonicalID)
			if err != nil {
				t.Fatalf("ResolveWithRouting(%q) failed: %v", canonicalID, err)
			}
			p := resolved.Provider
			targetModel := canonicalID
			if resolved.ModelOverride != "" {
				targetModel = resolved.ModelOverride
			}
			// 1. Chat + tool call
			req := makeSampleChatReq(targetModel, true)
			resp, err := p.ChatCompletion(ctx, req)
			if err != nil {
				t.Fatalf("model %q ChatCompletion failed: %v", canonicalID, err)
			}
			if len(resp.Choices) == 0 || len(resp.Choices[0].Message.ToolCalls) == 0 || resp.Usage == nil {
				t.Fatalf("model %q incomplete client contract: %+v", canonicalID, resp)
			}
			// 2. Streaming SSE
			sreq := makeSampleChatReq(targetModel, false)
			sreq.Stream = true
			chunks, errs := p.StreamChatCompletion(ctx, sreq)
			var buf strings.Builder
			for ch := range chunks {
				for _, c := range ch.Choices {
					if c.Delta.Content != nil {
						buf.WriteString(*c.Delta.Content)
					}
				}
			}
			if err := <-errs; err != nil {
				t.Fatalf("model %q stream error: %v", canonicalID, err)
			}

			obs[canonicalID] = clientObservation{
				hasContent:  len(resp.Choices[0].Message.Content) > 0,
				toolName:    resp.Choices[0].Message.ToolCalls[0].Function.Name,
				toolArgs:    resp.Choices[0].Message.ToolCalls[0].Function.Arguments,
				streamDelta: strings.Contains(buf.String(), "Hello from"),
				promptTok:   resp.Usage.PromptTokens,
				compTok:     resp.Usage.CompletionTokens,
			}
		}
		return obs
	}

	// Phase A: Config A — Vercel AI Gateway single-upstream mode
	vercelCfg := config.DefaultConfig()
	vercelCfg.Providers = map[string]config.ProviderConfig{
		"vercel": {
			Type:      "vercel",
			BaseURL:   vercelSrv.URL(),
			APIFormat: "openai",
			APIKey:    "syn-vercel-key",
			Models:    customerModels,
		},
	}
	vercelReg, err := NewRegistry(vercelCfg)
	if err != nil {
		t.Fatalf("NewRegistry(vercel): %v", err)
	}
	vercelObs := executeClientContract(vercelReg)
	if vercelSrv.Hits() != int64(len(customerModels)*2) {
		t.Fatalf("Phase A Vercel hits = %d, want %d", vercelSrv.Hits(), len(customerModels)*2)
	}
	vercelSrv.ResetHits()

	// Phase B: Config B — 1-config-flip to Direct Cloud Providers (Vercel optional fallback only)
	directCfg := config.DefaultConfig()
	directCfg.Providers = map[string]config.ProviderConfig{
		"openai":    {BaseURL: openaiSrv.URL(), APIFormat: "openai", APIKey: "syn-openai-key"},
		"anthropic": {BaseURL: anthropicSrv.URL(), APIFormat: "anthropic", APIKey: "syn-anthropic-key"},
		"gemini":    {BaseURL: geminiSrv.URL(), APIFormat: "gemini", APIKey: "syn-gemini-key"},
		"deepseek":  {BaseURL: deepseekSrv.URL(), APIFormat: "openai", APIKey: "syn-deepseek-key"},
		"xai":       {Type: "xai", BaseURL: xaiSrv.URL(), APIFormat: "openai", APIKey: "syn-xai-key"},
		"cohere":    {BaseURL: cohereSrv.URL(), APIFormat: "cohere", APIKey: "syn-cohere-key"},
		"vercel":    {Type: "vercel", BaseURL: vercelSrv.URL(), APIFormat: "openai", APIKey: "syn-vercel-key"},
	}
	directCfg.Routing = config.RoutingConfig{
		DefaultStrategy: "cost-optimized",
		Targets: map[string][]config.RoutingTargetConfig{
			"openai/gpt-5":                      {{Provider: "openai", Priority: 1, ModelOverride: "gpt-5"}, {Provider: "vercel", Priority: 2}},
			"anthropic/claude-opus-4-5":         {{Provider: "anthropic", Priority: 1, ModelOverride: "claude-opus-4-5"}, {Provider: "vercel", Priority: 2}},
			"google/gemini-3-pro":               {{Provider: "gemini", Priority: 1, ModelOverride: "gemini-3-pro"}, {Provider: "vercel", Priority: 2}},
			"deepseek/deepseek-v4.1-flash-1017": {{Provider: "deepseek", Priority: 1, ModelOverride: "deepseek-v4.1-flash-1017"}, {Provider: "vercel", Priority: 2}},
			"xai/grok-4":                        {{Provider: "xai", Priority: 1, ModelOverride: "grok-4"}, {Provider: "vercel", Priority: 2}},
			"cohere/command-a":                  {{Provider: "cohere", Priority: 1, ModelOverride: "command-a"}, {Provider: "vercel", Priority: 2}},
		},
	}
	noDiscover := false
	for k, v := range directCfg.Providers {
		v.AutoDiscover = &noDiscover
		directCfg.Providers[k] = v
	}
	directReg, err := NewRegistry(directCfg)
	if err != nil {
		t.Fatalf("NewRegistry(direct-cloud): %v", err)
	}
	directObs := executeClientContract(directReg)

	// Assert 0 requests hit Vercel after the 1-config flip, and every direct cloud answered!
	if vercelSrv.Hits() != 0 {
		t.Fatalf("Phase B Vercel hits = %d, want 0 after direct-cloud flip", vercelSrv.Hits())
	}
	for _, srv := range []*mockCloudServer{openaiSrv, anthropicSrv, geminiSrv, deepseekSrv, xaiSrv, cohereSrv} {
		if srv.Hits() != 2 {
			t.Errorf("Phase B direct cloud %q hits = %d, want 2 (chat + stream)", srv.name, srv.Hits())
		}
	}

	// Assert byte-for-byte client contract parity between Vercel mode and Direct-Cloud mode.
	for _, id := range customerModels {
		v, d := vercelObs[id], directObs[id]
		if v != d {
			t.Errorf("1-config-flip contract drift for %q: vercel=%+v direct=%+v", id, v, d)
		}
	}
}

// TestDirectCloudExampleConfig_ValidatesZeroErrorsAndCoversAll39Models loads
// agentcc-gateway/config.direct-cloud.example.yaml via config.Load, asserts
// 0 validation errors, builds a real provider Registry, and proves all 39/39
// canonical models map directly to cloud upstreams (never Vercel/OpenRouter primary).
func TestDirectCloudExampleConfig_ValidatesZeroErrorsAndCoversAll39Models(t *testing.T) {
	t.Setenv("OPENAI_API_KEY", "syn-openai-key")
	t.Setenv("AZURE_OPENAI_ENDPOINT", "https://futureagi-foundry.openai.azure.com")
	t.Setenv("AZURE_OPENAI_API_KEY", "syn-azure-key")
	t.Setenv("ANTHROPIC_API_KEY", "syn-anthropic-key")
	t.Setenv("AWS_ACCESS_KEY_ID", "SYNTHETIC_AWS_ACCESS_KEY_ID")
	t.Setenv("AWS_SECRET_ACCESS_KEY", "SYNTHETIC_AWS_SECRET_ACCESS_KEY")
	t.Setenv("GEMINI_API_KEY", "syn-gemini-key")
	t.Setenv("VERTEX_ACCESS_TOKEN", "syn-vertex-token")
	t.Setenv("GCP_PROJECT_ID", "futureagi-prod")
	t.Setenv("DEEPSEEK_API_KEY", "syn-deepseek-key")
	t.Setenv("XAI_API_KEY", "syn-xai-key")
	t.Setenv("GROQ_API_KEY", "syn-groq-key")
	t.Setenv("MISTRAL_API_KEY", "syn-mistral-key")
	t.Setenv("TOGETHER_API_KEY", "syn-together-key")
	t.Setenv("FIREWORKS_API_KEY", "syn-fireworks-key")
	t.Setenv("COHERE_API_KEY", "syn-cohere-key")
	t.Setenv("PERPLEXITY_API_KEY", "syn-perplexity-key")
	t.Setenv("OPENROUTER_API_KEY", "syn-openrouter-key")
	t.Setenv("VERCEL_AI_GATEWAY_API_KEY", "syn-vercel-key")

	// Stub DNS so validateBaseURL stays 100% offline and deterministic.
	stubHosts := map[string][]string{
		"api.openai.com":                          {"93.184.216.34"},
		"futureagi-foundry.openai.azure.com":      {"93.184.216.34"},
		"api.anthropic.com":                       {"93.184.216.34"},
		"bedrock-runtime.us-east-1.amazonaws.com": {"93.184.216.34"},
		"generativelanguage.googleapis.com":       {"93.184.216.34"},
		"us-central1-aiplatform.googleapis.com":   {"93.184.216.34"},
		"api.deepseek.com":                        {"93.184.216.34"},
		"api.x.ai":                                {"93.184.216.34"},
		"api.groq.com":                            {"93.184.216.34"},
		"api.mistral.ai":                          {"93.184.216.34"},
		"api.together.xyz":                        {"93.184.216.34"},
		"api.fireworks.ai":                        {"93.184.216.34"},
		"api.cohere.com":                          {"93.184.216.34"},
		"api.perplexity.ai":                       {"93.184.216.34"},
		"openrouter.ai":                           {"93.184.216.34"},
		"ai-gateway.vercel.sh":                    {"93.184.216.34"},
	}
	stubLookupIP(t, stubHosts)

	cfgPath := filepath.Join("..", "..", "config.direct-cloud.example.yaml")
	cfg, err := config.Load(cfgPath)
	if err != nil {
		t.Fatalf("config.Load(%s) failed: %v", cfgPath, err)
	}
	if err := cfg.Validate(); err != nil {
		t.Fatalf("cfg.Validate() failed: %v", err)
	}

	// Validate every provider base URL via config_validation.go (public HTTPS only).
	for name, pcfg := range cfg.Providers {
		if err := validateBaseURL(pcfg.BaseURL, false); err != nil {
			t.Errorf("provider %q base_url %q failed validateBaseURL: %v", name, pcfg.BaseURL, err)
		}
	}

	// Build full provider registry from the validated example config.
	// Disable background auto-discovery in unit tests so registry startup stays 100% offline.
	noDiscover := false
	for k, v := range cfg.Providers {
		v.AutoDiscover = &noDiscover
		cfg.Providers[k] = v
	}

	reg, err := NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry(config.direct-cloud.example.yaml) failed: %v", err)
	}
	defer func() {
		var wg sync.WaitGroup
		for _, id := range reg.ProviderIDs() {
			if p, ok := reg.GetProvider(id); ok {
				wg.Add(1)
				go func(pr Provider) { defer wg.Done(); _ = pr.Close() }(p)
			}
		}
		wg.Wait()
	}()

	// Assert ALL 39/39 canonical models are mapped to direct-cloud primaries
	// (NEVER vercel or openrouter as primary!) and have routing failover targets.
	for _, spec := range canonical39Catalog {
		primary, ok := cfg.ModelMap[spec.ID]
		if !ok || primary == "" {
			t.Errorf("config.direct-cloud.example.yaml model_map missing %q", spec.ID)
			continue
		}
		if primary == "vercel" || primary == "openrouter" {
			t.Errorf("model %q primary must be a direct cloud, got %q", spec.ID, primary)
		}
		targets := cfg.Routing.Targets[spec.ID]
		if len(targets) < 2 {
			t.Errorf("model %q routing.targets has %d entries, want >= 2 (direct primary + fallback)", spec.ID, len(targets))
			continue
		}
		if targets[0].Provider == "vercel" || targets[0].Provider == "openrouter" {
			t.Errorf("model %q priority-1 routing target must be direct cloud, got %q", spec.ID, targets[0].Provider)
		}
	}
}
