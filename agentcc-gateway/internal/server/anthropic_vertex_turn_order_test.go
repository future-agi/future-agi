package server

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

type capturedGeminiPart struct {
	Text             string          `json:"text,omitempty"`
	FunctionCall     json.RawMessage `json:"functionCall,omitempty"`
	FunctionResponse json.RawMessage `json:"functionResponse,omitempty"`
	InlineData       json.RawMessage `json:"inlineData,omitempty"`
	FileData         json.RawMessage `json:"fileData,omitempty"`
}

type capturedGeminiContent struct {
	Role  string               `json:"role"`
	Parts []capturedGeminiPart `json:"parts"`
}

type capturedGeminiRequest struct {
	Contents []capturedGeminiContent `json:"contents"`
}

// assertVertexTurnContract verifies the outbound Gemini/Vertex request body obeys
// Vertex AI's strict turn invariants:
//   - at least one content turn,
//   - final turn is always role "user" (never "model"),
//   - no consecutive same-role turns,
//   - every turn has >= 1 non-empty usable part.
func assertVertexTurnContract(t *testing.T, body []byte) capturedGeminiRequest {
	t.Helper()
	var req capturedGeminiRequest
	if err := json.Unmarshal(body, &req); err != nil {
		t.Fatalf("unmarshal outbound Gemini request: %v; raw=%s", err, string(body))
	}
	if len(req.Contents) == 0 {
		t.Fatalf("outbound contents is empty; raw=%s", string(body))
	}
	last := req.Contents[len(req.Contents)-1]
	if last.Role != "user" {
		t.Fatalf("final outbound role = %q, want %q; raw=%s", last.Role, "user", string(body))
	}
	for i, turn := range req.Contents {
		if i > 0 && turn.Role == req.Contents[i-1].Role {
			t.Fatalf("consecutive same-role turns at contents[%d-1..%d] (%q); raw=%s", i, i, turn.Role, string(body))
		}
		if len(turn.Parts) == 0 {
			t.Fatalf("contents[%d] has 0 parts; raw=%s", i, string(body))
		}
		for j, part := range turn.Parts {
			hasUsable := part.Text != "" ||
				len(part.FunctionCall) > 0 ||
				len(part.FunctionResponse) > 0 ||
				len(part.InlineData) > 0 ||
				len(part.FileData) > 0
			if !hasUsable {
				t.Fatalf("contents[%d].parts[%d] is empty/unusable; raw=%s", i, j, string(body))
			}
		}
	}
	return req
}

// Regression gate for Vertex AI HTTP 400 "Requests ending with a model turn are not supported."
// Exercises the full HTTP server -> translator -> Gemini provider request path for both
// non-streaming and streaming calls across all Vertex-sensitive turn shapes.
func TestVertexTurnOrderContract_AnthropicMessagesAndChatCompletions(t *testing.T) {
	var (
		mu             sync.Mutex
		capturedBodies [][]byte
	)

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/models" {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"data":[]}`))
			return
		}
		raw, err := io.ReadAll(r.Body)
		if err != nil {
			t.Errorf("read upstream body: %v", err)
			http.Error(w, "read failed", http.StatusInternalServerError)
			return
		}
		mu.Lock()
		capturedBodies = append(capturedBodies, raw)
		mu.Unlock()

		// Enforce Vertex AI's rejection rule on the mock upstream itself.
		var parsed capturedGeminiRequest
		if err := json.Unmarshal(raw, &parsed); err != nil || len(parsed.Contents) == 0 || parsed.Contents[len(parsed.Contents)-1].Role == "model" {
			http.Error(w, `{"error":{"code":400,"message":"Requests ending with a model turn are not supported.","status":"INVALID_ARGUMENT"}}`, http.StatusBadRequest)
			return
		}

		if r.URL.Path == "/v1beta/models/gemini-3.8-flash:streamGenerateContent" {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = w.Write([]byte(
				"data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"ok\"}]},\"finishReason\":\"STOP\"}]," +
					"\"usageMetadata\":{\"promptTokenCount\":10,\"candidatesTokenCount\":2,\"totalTokenCount\":12}}\n\n",
			))
			return
		}
		if r.URL.Path == "/v1beta/models/gemini-3.8-flash:generateContent" {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(
				`{"candidates":[{"content":{"role":"model","parts":[{"text":"ok"}]},"finishReason":"STOP"}],` +
					`"usageMetadata":{"promptTokenCount":10,"candidatesTokenCount":2,"totalTokenCount":12}}`,
			))
			return
		}
		t.Errorf("unexpected upstream path = %q", r.URL.Path)
		http.Error(w, "wrong path", http.StatusNotFound)
	}))
	defer upstream.Close()

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name:     "alk-test",
		Key:      "test-virtual-key",
		Owner:    "test-org",
		KeyType:  "internal",
		Metadata: map[string]string{"access_groups": "alk_authoring"},
	}}
	cfg.Routing.AccessGroups = config.AccessGroupsConfig{
		"alk_authoring": {Models: []string{"vertex_ai/gemini-3.8-flash"}},
	}
	cfg.Providers["vertex"] = config.ProviderConfig{
		BaseURL:   upstream.URL,
		APIKey:    "test-key",
		APIFormat: "gemini",
		Models:    []string{"vertex_ai/gemini-3.8-flash"},
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)

	type testCase struct {
		name     string
		endpoint string
		payload  map[string]any
	}

	cases := []testCase{
		{
			name:     "anthropic_trailing_assistant_prefill",
			endpoint: "/v1/messages",
			payload: map[string]any{
				"model":      "vertex_ai/gemini-3.8-flash",
				"max_tokens": 32,
				"messages": []map[string]any{
					{"role": "user", "content": "Extract JSON."},
					{"role": "assistant", "content": "{"},
				},
			},
		},
		{
			name:     "anthropic_trailing_assistant_after_tool_use_and_tool_result",
			endpoint: "/v1/messages",
			payload: map[string]any{
				"model":      "vertex_ai/gemini-3.8-flash",
				"max_tokens": 32,
				"tools": []map[string]any{{
					"name":         "read_file",
					"description":  "Read a file",
					"input_schema": map[string]any{"type": "object", "properties": map[string]any{"path": map[string]any{"type": "string"}}},
				}},
				"messages": []map[string]any{
					{"role": "user", "content": "Read main.go"},
					{
						"role": "assistant",
						"content": []map[string]any{{
							"type":  "tool_use",
							"id":    "toolu_01",
							"name":  "read_file",
							"input": map[string]any{"path": "main.go"},
						}},
					},
					{
						"role": "user",
						"content": []map[string]any{{
							"type":        "tool_result",
							"tool_use_id": "toolu_01",
							"content":     "package main",
						}},
					},
					{"role": "assistant", "content": "I read main.go."},
				},
			},
		},
		{
			name:     "anthropic_assistant_only",
			endpoint: "/v1/messages",
			payload: map[string]any{
				"model":      "vertex_ai/gemini-3.8-flash",
				"max_tokens": 32,
				"messages": []map[string]any{
					{"role": "assistant", "content": "Previous assistant turn."},
				},
			},
		},
		{
			name:     "anthropic_trailing_empty_user",
			endpoint: "/v1/messages",
			payload: map[string]any{
				"model":      "vertex_ai/gemini-3.8-flash",
				"max_tokens": 32,
				"messages": []map[string]any{
					{"role": "user", "content": "hi"},
					{"role": "assistant", "content": "hello"},
					{"role": "user", "content": ""},
				},
			},
		},
		{
			name:     "chat_completions_trailing_empty_mid_conversation_system",
			endpoint: "/v1/chat/completions",
			payload: map[string]any{
				"model":      "vertex_ai/gemini-3.8-flash",
				"max_tokens": 32,
				"messages": []map[string]any{
					{"role": "user", "content": "hi"},
					{"role": "assistant", "content": "hello"},
					{"role": "system", "content": ""},
				},
			},
		},
	}

	refused := false
	for _, stream := range []bool{false, true} {
		mode := "non_stream"
		if stream {
			mode = "stream"
		}
		for _, tc := range cases {
			t.Run(tc.name+"/"+mode, func(t *testing.T) {
				bodyMap := make(map[string]any, len(tc.payload)+1)
				for k, v := range tc.payload {
					bodyMap[k] = v
				}
				bodyMap["stream"] = stream
				rawReq, err := json.Marshal(bodyMap)
				if err != nil {
					t.Fatalf("marshal request: %v", err)
				}

				mu.Lock()
				before := len(capturedBodies)
				mu.Unlock()

				req := httptest.NewRequest(http.MethodPost, tc.endpoint, bytes.NewReader(rawReq))
				req.Header.Set("Authorization", "Bearer test-virtual-key")
				req.Header.Set("Content-Type", "application/json")
				if tc.endpoint == "/v1/messages" {
					req.Header.Set("anthropic-version", "2023-06-01")
				}
				rec := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(rec, req)

				if rec.Code != http.StatusOK {
					t.Fatalf("status = %d, want 200; body=%s", rec.Code, rec.Body.String())
				}

				mu.Lock()
				sent := capturedBodies[before:]
				mu.Unlock()
				// The model's refusal of a final model turn is met once. The chats
				// after it are sent in the form that the model takes at once.
				if len(sent) == 2 && !refused {
					refused, sent = true, sent[1:]
				}
				if len(sent) != 1 {
					t.Fatalf("captured upstream requests = %d, want 1", len(sent))
				}
				outbound := sent[0]

				assertVertexTurnContract(t, outbound)
			})
		}
	}
}
