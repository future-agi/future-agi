package server

import (
	"bytes"
	"context"
	"crypto/subtle"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	agentcca2a "github.com/futureagi/agentcc-gateway/internal/a2a"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type metadataPostPlugin struct{}

type presetResolvedModelPlugin struct{}

func testStrPtr(s string) *string { return &s }

func (p *metadataPostPlugin) Name() string  { return "metadata_post" }
func (p *metadataPostPlugin) Priority() int { return 100 }
func (p *metadataPostPlugin) ProcessRequest(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (p *metadataPostPlugin) ProcessResponse(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	rc.Metadata["cost"] = "0.004500"
	return pipeline.ResultContinue()
}

func (p *presetResolvedModelPlugin) Name() string  { return "preset_resolved_model" }
func (p *presetResolvedModelPlugin) Priority() int { return 5 }
func (p *presetResolvedModelPlugin) ProcessRequest(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	rc.ResolvedModel = rc.Model
	return pipeline.ResultContinue()
}
func (p *presetResolvedModelPlugin) ProcessResponse(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// testModelDBPtr returns a shared atomic pointer to a test ModelDB (uses bundled data).
func testModelDBPtr() *atomic.Pointer[modeldb.ModelDB] {
	db := modeldb.New(modeldb.BundledModels, nil)
	var ptr atomic.Pointer[modeldb.ModelDB]
	ptr.Store(db)
	return &ptr
}

// startMockOpenAI creates a mock OpenAI API server for testing.
func startMockOpenAI(t *testing.T) *httptest.Server {
	t.Helper()
	return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.URL.Path == "/v1/chat/completions" && r.Method == "POST":
			var req models.ChatCompletionRequest
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
				w.WriteHeader(400)
				json.NewEncoder(w).Encode(models.ErrorResponse{
					Error: models.ErrorDetail{Message: "bad request", Type: "invalid_request_error", Code: "bad_request"},
				})
				return
			}

			if req.Stream {
				// Streaming response.
				w.Header().Set("Content-Type", "text/event-stream")
				w.WriteHeader(200)
				flusher := w.(http.Flusher)

				chunk1 := models.StreamChunk{
					ID:      "chatcmpl-test",
					Object:  "chat.completion.chunk",
					Created: 1700000000,
					Model:   req.Model,
					Choices: []models.StreamChoice{
						{Index: 0, Delta: models.Delta{Role: "assistant"}},
					},
				}
				data1, _ := json.Marshal(chunk1)
				fmt.Fprintf(w, "data: %s\n\n", data1)
				flusher.Flush()

				content := "Hello! How can I help you?"
				chunk2 := models.StreamChunk{
					ID:      "chatcmpl-test",
					Object:  "chat.completion.chunk",
					Created: 1700000000,
					Model:   req.Model,
					Choices: []models.StreamChoice{
						{Index: 0, Delta: models.Delta{Content: &content}},
					},
				}
				data2, _ := json.Marshal(chunk2)
				fmt.Fprintf(w, "data: %s\n\n", data2)
				flusher.Flush()

				done := "stop"
				chunk3 := models.StreamChunk{
					ID:      "chatcmpl-test",
					Object:  "chat.completion.chunk",
					Created: 1700000000,
					Model:   req.Model,
					Choices: []models.StreamChoice{
						{Index: 0, Delta: models.Delta{}, FinishReason: &done},
					},
				}
				data3, _ := json.Marshal(chunk3)
				fmt.Fprintf(w, "data: %s\n\n", data3)
				flusher.Flush()

				fmt.Fprint(w, "data: [DONE]\n\n")
				flusher.Flush()
				return
			}

			// Non-streaming response.
			resp := models.ChatCompletionResponse{
				ID:      "chatcmpl-test-123",
				Object:  "chat.completion",
				Created: 1700000000,
				Model:   req.Model,
				Choices: []models.Choice{
					{
						Index: 0,
						Message: models.Message{
							Role:    "assistant",
							Content: json.RawMessage(`"Hello! How can I help you today?"`),
						},
						FinishReason: "stop",
					},
				},
				Usage: &models.Usage{
					PromptTokens:     10,
					CompletionTokens: 20,
					TotalTokens:      30,
				},
			}
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(200)
			json.NewEncoder(w).Encode(resp)

		case r.URL.Path == "/v1/models" && r.Method == "GET":
			resp := models.ModelListResponse{
				Object: "list",
				Data: []models.ModelObject{
					{ID: "gpt-4o", Object: "model", OwnedBy: "openai"},
				},
			}
			w.Header().Set("Content-Type", "application/json")
			json.NewEncoder(w).Encode(resp)

		case r.URL.Path == "/v1/embeddings" && r.Method == "POST":
			var req models.EmbeddingRequest
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
				w.WriteHeader(http.StatusBadRequest)
				json.NewEncoder(w).Encode(models.ErrorResponse{
					Error: models.ErrorDetail{Message: "bad request", Type: "invalid_request_error", Code: "bad_request"},
				})
				return
			}
			if req.Model != "gpt-4o" && req.Model != "gpt-4o-mini" {
				w.WriteHeader(http.StatusNotFound)
				json.NewEncoder(w).Encode(models.ErrorResponse{
					Error: models.ErrorDetail{Message: "model not found", Type: "invalid_request_error", Code: "model_not_found"},
				})
				return
			}
			resp := models.EmbeddingResponse{
				Object: "list",
				Data: []models.EmbeddingData{{
					Object:    "embedding",
					Index:     0,
					Embedding: json.RawMessage(`[0.1,0.2,0.3]`),
				}},
				Model: req.Model,
				Usage: &models.EmbeddingUsage{PromptTokens: 3, TotalTokens: 3},
			}
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			json.NewEncoder(w).Encode(resp)

		case r.URL.Path == "/v1/responses" && r.Method == "POST":
			var req models.ResponsesRequest
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
				w.WriteHeader(400)
				json.NewEncoder(w).Encode(models.ErrorResponse{
					Error: models.ErrorDetail{Message: "bad request", Type: "invalid_request_error", Code: "bad_request"},
				})
				return
			}

			resp := map[string]any{
				"id":         "resp_test_123",
				"object":     "response",
				"created_at": 1700000000,
				"status":     "completed",
				"model":      req.Model,
				"output": []map[string]any{{
					"id":     "msg_test_123",
					"type":   "message",
					"status": "completed",
					"role":   "assistant",
					"content": []map[string]any{{
						"type": "output_text",
						"text": "2 + 2 equals 4.",
					}},
				}},
				"usage": map[string]any{
					"input_tokens":  10,
					"output_tokens": 5,
					"total_tokens":  15,
				},
			}
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(200)
			json.NewEncoder(w).Encode(resp)

		default:
			w.WriteHeader(404)
		}
	}))
}

func startMockOpenAIWithUsageChunk(t *testing.T) *httptest.Server {
	t.Helper()
	return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.URL.Path == "/v1/chat/completions" && r.Method == "POST":
			var req models.ChatCompletionRequest
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
				w.WriteHeader(400)
				json.NewEncoder(w).Encode(models.ErrorResponse{
					Error: models.ErrorDetail{Message: "bad request", Type: "invalid_request_error", Code: "bad_request"},
				})
				return
			}

			if req.Stream {
				w.Header().Set("Content-Type", "text/event-stream")
				w.WriteHeader(200)
				flusher := w.(http.Flusher)

				chunks := []models.StreamChunk{
					{
						ID:      "chatcmpl-test",
						Object:  "chat.completion.chunk",
						Created: 1700000000,
						Model:   req.Model,
						Choices: []models.StreamChoice{{Index: 0, Delta: models.Delta{Role: "assistant"}}},
					},
					{
						ID:      "chatcmpl-test",
						Object:  "chat.completion.chunk",
						Created: 1700000000,
						Model:   req.Model,
						Choices: []models.StreamChoice{{Index: 0, Delta: models.Delta{Content: testStrPtr("Hello! How can I help you?")}}},
					},
					{
						ID:      "chatcmpl-test",
						Object:  "chat.completion.chunk",
						Created: 1700000000,
						Model:   req.Model,
						Choices: []models.StreamChoice{},
						Usage:   &models.Usage{PromptTokens: 10, CompletionTokens: 20, TotalTokens: 30},
					},
				}
				for _, chunk := range chunks {
					data, _ := json.Marshal(chunk)
					fmt.Fprintf(w, "data: %s\n\n", data)
					flusher.Flush()
				}
				fmt.Fprint(w, "data: [DONE]\n\n")
				flusher.Flush()
				return
			}

			w.WriteHeader(http.StatusBadRequest)
		default:
			w.WriteHeader(404)
		}
	}))
}

func startValidatedMockOpenAI(t *testing.T, delay time.Duration) *httptest.Server {
	t.Helper()
	return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.URL.Path == "/v1/chat/completions" && r.Method == "POST":
			var req models.ChatCompletionRequest
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
				w.WriteHeader(http.StatusBadRequest)
				json.NewEncoder(w).Encode(models.ErrorResponse{
					Error: models.ErrorDetail{Message: "bad request", Type: "invalid_request_error", Code: "bad_request"},
				})
				return
			}

			if req.Model != "gpt-4o" && req.Model != "gpt-4o-mini" {
				w.WriteHeader(http.StatusBadRequest)
				json.NewEncoder(w).Encode(models.ErrorResponse{
					Error: models.ErrorDetail{Message: "unknown model", Type: "invalid_request_error", Code: "model_not_found"},
				})
				return
			}

			if delay > 0 {
				select {
				case <-time.After(delay):
				case <-r.Context().Done():
					return
				}
			}

			resp := models.ChatCompletionResponse{
				ID:      "chatcmpl-test-validated",
				Object:  "chat.completion",
				Created: 1700000000,
				Model:   req.Model,
				Choices: []models.Choice{{
					Index: 0,
					Message: models.Message{
						Role:    "assistant",
						Content: json.RawMessage(`"validated response"`),
					},
					FinishReason: "stop",
				}},
				Usage: &models.Usage{PromptTokens: 10, CompletionTokens: 20, TotalTokens: 30},
			}
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			json.NewEncoder(w).Encode(resp)

		case r.URL.Path == "/v1/models" && r.Method == "GET":
			resp := models.ModelListResponse{
				Object: "list",
				Data: []models.ModelObject{
					{ID: "gpt-4o", Object: "model", OwnedBy: "openai"},
					{ID: "gpt-4o-mini", Object: "model", OwnedBy: "openai"},
				},
			}
			w.Header().Set("Content-Type", "application/json")
			json.NewEncoder(w).Encode(resp)

		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
}

func startMockAnthropicNative(t *testing.T) *httptest.Server {
	t.Helper()
	return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.URL.Path == "/v1/messages" && r.Method == "POST":
			if got := r.Header.Get("x-api-key"); got != "test-api-key" {
				w.WriteHeader(http.StatusUnauthorized)
				json.NewEncoder(w).Encode(map[string]any{"error": map[string]any{"type": "authentication_error", "message": "bad api key"}})
				return
			}
			if got := r.Header.Get("anthropic-version"); got == "" {
				w.WriteHeader(http.StatusBadRequest)
				json.NewEncoder(w).Encode(map[string]any{"error": map[string]any{"type": "invalid_request_error", "message": "missing anthropic-version"}})
				return
			}
			resp := map[string]any{
				"id":    "msg_test_123",
				"type":  "message",
				"role":  "assistant",
				"model": "claude-haiku-4-5",
				"content": []map[string]any{{
					"type": "text",
					"text": "ANTHROPIC_OK",
				}},
				"stop_reason": "end_turn",
				"usage": map[string]any{
					"input_tokens":  10,
					"output_tokens": 5,
				},
			}
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			json.NewEncoder(w).Encode(resp)
		case r.URL.Path == "/v1/messages/count_tokens" && r.Method == "POST":
			if got := r.Header.Get("x-api-key"); got != "test-api-key" {
				w.WriteHeader(http.StatusUnauthorized)
				json.NewEncoder(w).Encode(map[string]any{"error": map[string]any{"type": "authentication_error", "message": "bad api key"}})
				return
			}
			if got := r.Header.Get("anthropic-version"); got == "" {
				w.WriteHeader(http.StatusBadRequest)
				json.NewEncoder(w).Encode(map[string]any{"error": map[string]any{"type": "invalid_request_error", "message": "missing anthropic-version"}})
				return
			}
			resp := map[string]any{
				"input_tokens": 1,
			}
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			json.NewEncoder(w).Encode(resp)
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
}

// routingFixtureConfig is the base config for routing-only fixtures. They
// state that request authentication is off instead of inheriting it from
// config.DefaultConfig, so a change to that default cannot change what they
// exercise. Authentication tests below turn it on and install their own keys.
func routingFixtureConfig() *config.Config {
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = false
	return cfg
}

func createTestServer(t *testing.T, mockURL string) *Server {
	t.Helper()

	cfg := routingFixtureConfig()
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL:   mockURL,
		APIFormat: "openai",
		Models:    []string{"gpt-4o", "gpt-4o-mini"},
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}

	engine := pipeline.NewEngine()
	srv := New(cfg, "", registry, engine, nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true) // Mark ready for tests (normally set by Start).
	return srv
}

func testAdminBearerCheck(token string) adminBearerCheck {
	s := &Server{cfg: &config.Config{Admin: config.AdminConfig{Token: token}}}
	return s.matchAdminBearer
}

func TestAdminBearerComparesBothCandidates(t *testing.T) {
	for _, tc := range []struct {
		name, current, previous, header string
		allowed                         bool
	}{
		{"current match", "new", "old", "Bearer new", true},
		{"previous match", "new", "old", "Bearer old", true},
		{"no match", "new", "old", "Bearer other", false},
		{"empty configuration", "", "", "Bearer ", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var candidates []string
			compare := func(bearer, candidate []byte) int {
				if string(bearer) != tc.header {
					t.Error("comparison must use the request header")
				}
				candidates = append(candidates, string(candidate))
				return subtle.ConstantTimeCompare(bearer, candidate)
			}
			admin := config.AdminConfig{Token: tc.current, PreviousToken: tc.previous}
			configured, allowed := compareAdminBearer(tc.header, admin, compare)
			if configured != (tc.current != "") || allowed != tc.allowed {
				t.Error("unexpected authorization decision")
			}
			if !slices.Equal(candidates, []string{"Bearer " + tc.current, "Bearer " + tc.previous}) {
				t.Error("expected one comparison with each configured slot")
			}
		})
	}
}

// sourceFuncBody returns the text of the named function in a package source
// file, from its declaration to the next top-level declaration.
func sourceFuncBody(t *testing.T, file, decl string) string {
	t.Helper()
	raw, err := os.ReadFile(file)
	if err != nil {
		t.Fatalf("reading %s: %v", file, err)
	}
	src := string(raw)
	start := strings.Index(src, decl)
	if start < 0 {
		t.Fatalf("%s: declaration %q not found", file, decl)
	}
	body := src[start+len(decl):]
	if end := strings.Index(body, "\nfunc "); end >= 0 {
		body = body[:end]
	}
	return body
}

func TestAdminConfigReadsUseLockedGetter(t *testing.T) {
	for _, tc := range []struct{ file, decl string }{
		{"server.go", "func (s *Server) configHandler("},
		{"server.go", "func (s *Server) matchAdminBearer("},
		{"admin_video.go", "func (s *Server) emitVideoAudit("},
	} {
		body := sourceFuncBody(t, tc.file, tc.decl)
		if strings.Contains(body, "s.cfg") {
			t.Errorf("%s reads s.cfg directly; use currentConfig()", tc.decl)
		}
		if !strings.Contains(body, "s.currentConfig()") {
			t.Errorf("%s must read the config through currentConfig()", tc.decl)
		}
	}
}

func TestMatchAdminBearerUsesConstantTimeCompare(t *testing.T) {
	body := sourceFuncBody(t, "server.go", "func (s *Server) matchAdminBearer(")
	if !strings.Contains(body, "compareAdminBearer(header, admin, subtle.ConstantTimeCompare)") {
		t.Error("matchAdminBearer must compare with subtle.ConstantTimeCompare")
	}
}

func TestAdminRoutesDuringTokenRotation(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()
	cfg := routingFixtureConfig()
	cfg.Cluster.Enabled = true
	cfg.Providers["openai"] = config.ProviderConfig{
		APIFormat: "openai",
		BaseURL:   mock.URL,
		Rotation:  config.RotationConfig{Enabled: true},
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	s := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, metrics.NewRegistry(), testModelDBPtr(), tenant.NewStore(), nil)
	defer s.Shutdown(context.Background())

	for _, tc := range []struct {
		name, current, previous, header string
		allowed                         bool
	}{
		{"current during overlap", "new", "old", "Bearer new", true},
		{"previous during overlap", "new", "old", "Bearer old", true},
		{"wrong bearer", "new", "old", "Bearer other", false},
		{"no bearer prefix", "new", "old", "old", false},
		{"current after rotation", "new", "", "Bearer new", true},
		{"previous after rotation", "new", "", "Bearer old", false},
		{"empty bearer", "new", "", "Bearer ", false},
		{"missing header", "new", "", "", false},
		{"only previous configured", "", "old", "Bearer old", false},
		{"empty current and bearer", "", "old", "Bearer ", false},
		{"no tokens or header", "", "", "", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			next := *cfg
			next.Admin = config.AdminConfig{Token: tc.current, PreviousToken: tc.previous}
			if err := s.applyReload(s.cfg, &next); err != nil {
				t.Fatalf("applying token configuration: %v", err)
			}
			for _, route := range []struct {
				path    string
				noToken int
			}{
				{"/-/config", http.StatusUnauthorized},
				{"/-/metrics", http.StatusUnauthorized},
				{"/-/keys", http.StatusForbidden},
				{"/-/orgs/configs", http.StatusForbidden},
				{"/-/admin/providers/openai/rotation", http.StatusForbidden},
				{"/-/cluster/nodes", http.StatusForbidden},
			} {
				req := httptest.NewRequest(http.MethodGet, route.path, nil)
				if tc.header != "" {
					req.Header.Set("Authorization", tc.header)
				}
				w := httptest.NewRecorder()
				s.httpServer.Handler.ServeHTTP(w, req)
				want := http.StatusUnauthorized
				if tc.allowed {
					want = http.StatusOK
				} else if tc.current == "" {
					want = route.noToken
				}
				if w.Code != want {
					t.Errorf("%s status = %d, want %d", route.path, w.Code, want)
				}
			}
		})
	}
}

func TestAdminRouteHonorsRetirementAcrossOverlappingReloads(t *testing.T) {
	for _, key := range []string{"AGENTCC_ADMIN_TOKEN", "AGENTCC_ADMIN_TOKEN_PREVIOUS"} {
		t.Setenv(key, "")
		if err := os.Unsetenv(key); err != nil {
			t.Fatal(err)
		}
	}
	path := filepath.Join(t.TempDir(), "gateway.yaml")
	const currentOnly = "auth:\n  enabled: false\nadmin:\n  token: current\n"
	if err := os.WriteFile(path, []byte(currentOnly+"  previous_token: retiring\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	cfg, err := config.Load(path)
	if err != nil {
		t.Fatal(err)
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	s := New(cfg, path, registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	defer s.Shutdown(context.Background())
	request := func(method, route, token string) *http.Request {
		r := httptest.NewRequest(method, route, nil)
		r.Header.Set("Authorization", "Bearer "+token)
		return r
	}
	serve := func(r *http.Request) int {
		w := httptest.NewRecorder()
		s.httpServer.Handler.ServeHTTP(w, r)
		return w.Code
	}
	checkKeys := func(token string, want int) {
		t.Helper()
		if got := serve(request(http.MethodGet, "/-/keys", token)); got != want {
			t.Fatalf("keys status = %d, want %d", got, want)
		}
	}
	checkKeys("retiring", http.StatusOK)

	older := httptest.NewRecorder()
	s.reloadConfig(older, request(http.MethodPost, "/-/reload", "current"), func(path string) (*config.Config, error) {
		overlap, err := config.Load(path)
		if err != nil {
			return nil, err
		}
		if err := os.WriteFile(path, []byte(currentOnly), 0o600); err != nil {
			return nil, err
		}
		// Finish retirement while the older reload still holds its file snapshot.
		retired := make(chan int, 1)
		go func() { retired <- serve(request(http.MethodPost, "/-/reload", "current")) }()
		select {
		case got := <-retired:
			if got != http.StatusOK {
				t.Fatalf("retirement status = %d, want 200", got)
			}
		case <-time.After(10 * time.Second):
			t.Fatal("timed out waiting for retirement")
		}
		checkKeys("retiring", http.StatusUnauthorized)
		return overlap, nil
	})
	if older.Code != http.StatusConflict {
		t.Errorf("superseded reload status = %d, want 409", older.Code)
	}
	checkKeys("retiring", http.StatusUnauthorized)
	checkKeys("current", http.StatusOK)
}

func TestReloadRequiresRestartWhenSyncTokenChanges(t *testing.T) {
	t.Setenv("AGENTCC_ADMIN_TOKEN", "")
	if err := os.Unsetenv("AGENTCC_ADMIN_TOKEN"); err != nil {
		t.Fatal(err)
	}
	t.Setenv("AGENTCC_ADMIN_TOKEN_PREVIOUS", "")
	t.Setenv("AGENTCC_CONTROL_PLANE_URL", "http://backend.example.test")

	for _, tc := range []struct {
		name, syncToken string
		wantStatus      int
	}{
		{"inherited token", "", http.StatusBadRequest},
		{"separate token", "sync-test-token", http.StatusOK},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv("AGENTCC_CONTROL_PLANE_TOKEN", tc.syncToken)
			path := filepath.Join(t.TempDir(), "gateway.yaml")
			if err := os.WriteFile(path, []byte("admin:\n  token: first-test-token\n"), 0o600); err != nil {
				t.Fatal(err)
			}
			cfg, err := config.Load(path)
			if err != nil {
				t.Fatal(err)
			}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatal(err)
			}
			s := New(cfg, path, registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
			defer s.Shutdown(context.Background())

			const next = "admin:\n  token: next-test-token\nrouting:\n  model_timeouts:\n    test-model: 3s\n"
			if err := os.WriteFile(path, []byte(next), 0o600); err != nil {
				t.Fatal(err)
			}
			req := httptest.NewRequest(http.MethodPost, "/-/reload", nil)
			req.Header.Set("Authorization", "Bearer first-test-token")
			w := httptest.NewRecorder()
			s.reloadHandler(w, req)
			if w.Code != tc.wantStatus {
				t.Fatalf("reload status = %d, want %d", w.Code, tc.wantStatus)
			}
			if tc.wantStatus == http.StatusBadRequest && !strings.Contains(w.Body.String(), "restart") {
				t.Error("reload response must tell the operator to restart")
			}
			wantApplied := tc.wantStatus == http.StatusOK
			_, acceptsFirst := s.matchAdminBearer("Bearer first-test-token")
			_, acceptsNext := s.matchAdminBearer("Bearer next-test-token")
			if acceptsFirst != !wantApplied || acceptsNext != wantApplied {
				t.Error("only a successful reload may replace the inbound token")
			}
			timeouts := s.handlers.modelTimeouts.Load()
			hasNewTimeout := timeouts != nil && (*timeouts)["test-model"] == 3*time.Second
			if hasNewTimeout != wantApplied {
				t.Error("only a successful reload may apply the new model timeout")
			}
		})
	}
}

func TestAdminKeyRoutesAvailableWhenRequestAuthDisabled(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	cfg := routingFixtureConfig()
	cfg.Admin.Token = "admin-secret"
	cfg.Auth.Enabled = false
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL:   mock.URL,
		APIFormat: "openai",
		Models:    []string{"gpt-4o", "gpt-4o-mini"},
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}

	engine := pipeline.NewEngine()
	srv := New(cfg, "", registry, engine, nil, nil, nil, nil, testModelDBPtr(), nil, nil)

	req := httptest.NewRequest(http.MethodGet, "/-/keys", nil)
	req.Header.Set("Authorization", "Bearer admin-secret")
	w := httptest.NewRecorder()

	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want %d. Body: %s", w.Code, http.StatusOK, w.Body.String())
	}
}

func createAnthropicAuthTestServer(t *testing.T, mockURL string) *Server {
	t.Helper()

	cfg := routingFixtureConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name:    "test-service",
		Key:     "test-api-key",
		Owner:   "test-org",
		KeyType: "internal",
	}}
	cfg.Providers["anthropic"] = config.ProviderConfig{
		BaseURL:   mockURL,
		APIKey:    "test-api-key",
		APIFormat: "anthropic",
		Headers: map[string]string{
			"anthropic-version": "2023-06-01",
		},
		Models: []string{"claude-haiku-4-5"},
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}

	engine := pipeline.NewEngine()
	srv := New(cfg, "", registry, engine, nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)
	return srv
}

func createOrgScopedAnthropicTestServer(t *testing.T, mockURL string) *Server {
	t.Helper()

	cfg := routingFixtureConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name:    "org-user",
		Key:     "sk-agentcc-org-anthropic",
		Owner:   "user",
		KeyType: "byok",
		Metadata: map[string]string{
			"org_id": "org-claude",
		},
	}}
	cfg.Providers["anthropic"] = config.ProviderConfig{
		BaseURL:   mockURL,
		APIKey:    "global-should-not-be-used",
		APIFormat: "anthropic",
		Headers: map[string]string{
			"anthropic-version": "2023-06-01",
		},
		Models: []string{"claude-global-only"},
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}

	tenantStore := tenant.NewStore()
	tenantStore.Set("org-claude", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"anthropic": {
				Enabled: true,
				APIKey:  "test-api-key",
				Models:  []string{"claude-haiku-4-5"},
			},
		},
	})

	engine := pipeline.NewEngine()
	srv := New(cfg, "", registry, engine, nil, nil, nil, nil, testModelDBPtr(), tenantStore, nil)
	srv.ready.Store(true)
	return srv
}

func createTestServerWithPlugins(t *testing.T, mockURL string, plugins ...pipeline.Plugin) *Server {
	t.Helper()

	cfg := routingFixtureConfig()
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL:   mockURL,
		APIFormat: "openai",
		Models:    []string{"gpt-4o", "gpt-4o-mini"},
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}

	engine := pipeline.NewEngine(plugins...)
	srv := New(cfg, "", registry, engine, nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true) // Mark ready for tests (normally set by Start).
	return srv
}

func createAuthRequiredTestServerWithPlugins(t *testing.T, mockURL string, plugins ...pipeline.Plugin) *Server {
	t.Helper()

	cfg := routingFixtureConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name:    "test-service",
		Key:     "sk-test-key-001",
		Owner:   "test-org",
		KeyType: "internal",
	}}
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL:   mockURL,
		APIFormat: "openai",
		Models:    []string{"gpt-4o", "gpt-4o-mini"},
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}

	engine := pipeline.NewEngine(plugins...)
	srv := New(cfg, "", registry, engine, nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)
	return srv
}

func createAuthRequiredTestServer(t *testing.T, mockURL string) *Server {
	t.Helper()

	cfg := routingFixtureConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name:    "test-service",
		Key:     "sk-test-key-001",
		Owner:   "test-org",
		KeyType: "internal",
	}}
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL:   mockURL,
		APIFormat: "openai",
		Models:    []string{"gpt-4o", "gpt-4o-mini"},
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}

	engine := pipeline.NewEngine()
	// Intentionally pass nil keyStore to verify the server wires auth defensively
	// from cfg.Auth when auth is enabled.
	srv := New(cfg, "", registry, engine, nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)
	return srv
}

func createAuthRequiredA2ATestServer(t *testing.T, mockURL string) *Server {
	t.Helper()

	cfg := routingFixtureConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name:    "test-service",
		Key:     "sk-test-key-001",
		Owner:   "test-org",
		KeyType: "internal",
	}}
	cfg.A2A.Enabled = true
	cfg.A2A.Card = config.A2ACardConfig{
		Name:        "Agentcc LLM Gateway",
		Description: "Route to any LLM with guardrails, caching, and observability",
		Version:     "1.0.0",
	}
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL:   mockURL,
		APIFormat: "openai",
		Models:    []string{"gpt-4o", "gpt-4o-mini"},
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}

	engine := pipeline.NewEngine()
	srv := New(cfg, "", registry, engine, nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)
	return srv
}

func createByokAuthTestServer(t *testing.T, mockURL string) *Server {
	t.Helper()

	cfg := routingFixtureConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name:    "byok-user",
		Key:     "sk-agentcc-byok-test",
		Owner:   "user",
		KeyType: "byok",
	}}
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL:   mockURL,
		APIFormat: "openai",
		Models:    []string{"gpt-4o", "gpt-4o-mini"},
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}

	engine := pipeline.NewEngine()
	srv := New(cfg, "", registry, engine, nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)
	return srv
}

func createOrgScopedModelsTestServer(t *testing.T, mockURL string) *Server {
	t.Helper()

	cfg := routingFixtureConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name:    "org-user",
			Key:     "sk-agentcc-org-test",
			Owner:   "user",
			KeyType: "byok",
			Metadata: map[string]string{
				"org_id": "org-123",
			},
		},
		{
			Name:    "org-internal",
			Key:     "sk-agentcc-org-internal-test",
			Owner:   "test-org",
			KeyType: "internal",
			Metadata: map[string]string{
				"org_id": "org-123",
			},
		},
		{
			Name:    "non-org-user",
			Key:     "sk-agentcc-no-org-test",
			Owner:   "user",
			KeyType: "byok",
		},
	}
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL:   mockURL,
		APIKey:    "platform-openai-key",
		APIFormat: "openai",
		Models:    []string{"gpt-4o", "gpt-4o-mini"},
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}

	tenantStore := tenant.NewStore()
	tenantStore.Set("org-123", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"openai": {
				Enabled: true,
				APIKey:  "org-openai-key",
				Models:  []string{"gpt-4o"},
			},
			"anthropic": {
				Enabled: true,
				APIKey:  "org-anthropic-key",
				Models:  []string{"claude-sonnet-4-6"},
			},
		},
	})

	engine := pipeline.NewEngine()
	srv := New(cfg, "", registry, engine, nil, nil, nil, nil, testModelDBPtr(), tenantStore, nil)
	srv.ready.Store(true)
	return srv
}

func createByokA2ATestServer(t *testing.T, mockURL string) *Server {
	t.Helper()

	cfg := routingFixtureConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name:    "byok-user",
		Key:     "sk-agentcc-byok-test",
		Owner:   "user",
		KeyType: "byok",
	}}
	cfg.A2A.Enabled = true
	cfg.A2A.Card = config.A2ACardConfig{
		Name:        "Agentcc LLM Gateway",
		Description: "Route to any LLM with guardrails, caching, and observability",
		Version:     "1.0.0",
	}
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL:   mockURL,
		APIFormat: "openai",
		Models:    []string{"gpt-4o", "gpt-4o-mini"},
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}

	engine := pipeline.NewEngine()
	srv := New(cfg, "", registry, engine, nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)
	return srv
}

func TestHealthEndpoints(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	srv := createTestServer(t, mock.URL)

	tests := []struct {
		path       string
		wantStatus int
	}{
		{"/healthz", 200},
		{"/livez", 200},
		{"/readyz", 200},
	}

	for _, tt := range tests {
		t.Run(tt.path, func(t *testing.T) {
			req := httptest.NewRequest("GET", tt.path, nil)
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)

			if w.Code != tt.wantStatus {
				t.Errorf("status = %d, want %d", w.Code, tt.wantStatus)
			}
		})
	}
}

func TestChatCompletionNonStreaming(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	srv := createTestServer(t, mock.URL)

	reqBody := `{"model":"gpt-4o","messages":[{"role":"user","content":"Hello"}]}`
	req := httptest.NewRequest("POST", "/v1/chat/completions", bytes.NewBufferString(reqBody))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()

	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != 200 {
		t.Fatalf("status = %d, want 200. Body: %s", w.Code, w.Body.String())
	}

	var resp models.ChatCompletionResponse
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("parsing response: %v", err)
	}

	if resp.ID == "" {
		t.Error("response ID should not be empty")
	}
	if len(resp.Choices) == 0 {
		t.Error("response should have choices")
	}
	if resp.Usage == nil || resp.Usage.TotalTokens == 0 {
		t.Error("response should have usage")
	}

	// Verify Agentcc headers.
	if w.Header().Get("x-agentcc-request-id") == "" {
		t.Error("x-agentcc-request-id header should be set")
	}
	if w.Header().Get("x-agentcc-trace-id") == "" {
		t.Error("x-agentcc-trace-id header should be set")
	}
	if w.Header().Get("x-agentcc-provider") != "openai" {
		t.Errorf("x-agentcc-provider = %q, want %q", w.Header().Get("x-agentcc-provider"), "openai")
	}
}

func TestChatCompletionMissingAPIKeyReturnsUnauthorized(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	srv := createAuthRequiredTestServer(t, mock.URL)

	reqBody := `{"model":"gpt-4o","messages":[{"role":"user","content":"Hello"}]}`
	req := httptest.NewRequest("POST", "/v1/chat/completions", bytes.NewBufferString(reqBody))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()

	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusUnauthorized {
		t.Fatalf("status = %d, want %d. Body: %s", w.Code, http.StatusUnauthorized, w.Body.String())
	}

	var resp models.ErrorResponse
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("parsing error response: %v", err)
	}
	if resp.Error.Message != "Invalid or missing API key" {
		t.Fatalf("error.message = %q, want %q", resp.Error.Message, "Invalid or missing API key")
	}
	if resp.Error.Type != models.ErrTypeAuthentication {
		t.Fatalf("error.type = %q, want %q", resp.Error.Type, models.ErrTypeAuthentication)
	}
	if resp.Error.Code != "invalid_api_key" {
		t.Fatalf("error.code = %q, want %q", resp.Error.Code, "invalid_api_key")
	}
}

func TestChatCompletionInvalidAPIKeyReturnsUnauthorized(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	srv := createAuthRequiredTestServer(t, mock.URL)

	reqBody := `{"model":"gpt-4o","messages":[{"role":"user","content":"Hello"}]}`
	req := httptest.NewRequest("POST", "/v1/chat/completions", bytes.NewBufferString(reqBody))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer NOTAKEY")
	w := httptest.NewRecorder()

	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusUnauthorized {
		t.Fatalf("status = %d, want %d. Body: %s", w.Code, http.StatusUnauthorized, w.Body.String())
	}

	var resp models.ErrorResponse
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("parsing error response: %v", err)
	}
	if resp.Error.Message != "Invalid or missing API key" {
		t.Fatalf("error.message = %q, want %q", resp.Error.Message, "Invalid or missing API key")
	}
	if resp.Error.Type != models.ErrTypeAuthentication {
		t.Fatalf("error.type = %q, want %q", resp.Error.Type, models.ErrTypeAuthentication)
	}
	if resp.Error.Code != "invalid_api_key" {
		t.Fatalf("error.code = %q, want %q", resp.Error.Code, "invalid_api_key")
	}
}

func TestA2AAgentCardAvailableUnderV1WithAuth(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	srv := createAuthRequiredA2ATestServer(t, mock.URL)

	req := httptest.NewRequest("GET", "/v1/.well-known/agent.json", nil)
	req.Header.Set("Authorization", "Bearer sk-test-key-001")
	w := httptest.NewRecorder()

	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want %d. Body: %s", w.Code, http.StatusOK, w.Body.String())
	}

	var card agentcca2a.AgentCard
	if err := json.Unmarshal(w.Body.Bytes(), &card); err != nil {
		t.Fatalf("parsing agent card: %v", err)
	}
	if card.Name != "Agentcc LLM Gateway" {
		t.Fatalf("card.name = %q, want %q", card.Name, "Agentcc LLM Gateway")
	}
	if card.Version != "1.0.0" {
		t.Fatalf("card.version = %q, want %q", card.Version, "1.0.0")
	}
	if w.Header().Get("Cache-Control") != "public, max-age=3600" {
		t.Fatalf("cache-control = %q, want %q", w.Header().Get("Cache-Control"), "public, max-age=3600")
	}
}

func TestA2AMessageEndpointAvailableUnderV1WithAuth(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	srv := createAuthRequiredA2ATestServer(t, mock.URL)

	params, err := json.Marshal(agentcca2a.MessageSendParams{
		Message: agentcca2a.Message{
			Role: "user",
			Parts: []agentcca2a.MessagePart{{
				Type: "text",
				Text: "Hello from A2A",
			}},
		},
		Metadata: json.RawMessage(`{"model":"gpt-4o"}`),
	})
	if err != nil {
		t.Fatalf("marshal params: %v", err)
	}

	body, err := json.Marshal(mcp.Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`1`),
		Method:  agentcca2a.MethodMessageSend,
		Params:  params,
	})
	if err != nil {
		t.Fatalf("marshal body: %v", err)
	}

	req := httptest.NewRequest("POST", "/v1/a2a", bytes.NewReader(body))
	req.Header.Set("Authorization", "Bearer sk-test-key-001")
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()

	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want %d. Body: %s", w.Code, http.StatusOK, w.Body.String())
	}

	var resp mcp.Message
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("parsing a2a response: %v", err)
	}
	if resp.Error != nil {
		t.Fatalf("unexpected JSON-RPC error: %s", resp.Error.Message)
	}

	var task agentcca2a.Task
	if err := json.Unmarshal(resp.Result, &task); err != nil {
		t.Fatalf("parsing task result: %v", err)
	}
	if task.ID == "" {
		t.Fatal("expected task ID")
	}
	if task.Status.State != agentcca2a.TaskStatusCompleted {
		t.Fatalf("task.status.state = %q, want %q", task.Status.State, agentcca2a.TaskStatusCompleted)
	}
}

func TestA2ATasksSendAliasAvailableUnderV1WithAuth(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	srv := createAuthRequiredA2ATestServer(t, mock.URL)

	params, err := json.Marshal(agentcca2a.MessageSendParams{
		Message: agentcca2a.Message{
			Role: "user",
			Parts: []agentcca2a.MessagePart{{
				Type: "text",
				Text: "Hello from tasks/send",
			}},
		},
		Metadata: json.RawMessage(`{"model":"gpt-4o"}`),
	})
	if err != nil {
		t.Fatalf("marshal params: %v", err)
	}

	body, err := json.Marshal(mcp.Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`1`),
		Method:  "tasks/send",
		Params:  params,
	})
	if err != nil {
		t.Fatalf("marshal body: %v", err)
	}

	req := httptest.NewRequest("POST", "/v1/a2a", bytes.NewReader(body))
	req.Header.Set("Authorization", "Bearer sk-test-key-001")
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()

	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want %d. Body: %s", w.Code, http.StatusOK, w.Body.String())
	}

	var resp mcp.Message
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("parsing a2a response: %v", err)
	}
	if resp.Error != nil {
		t.Fatalf("unexpected JSON-RPC error: %s", resp.Error.Message)
	}
}

func TestA2AFrontendModelMetadataExecutesUnderV1(t *testing.T) {
	mock := startValidatedMockOpenAI(t, 0)
	defer mock.Close()

	srv := createAuthRequiredA2ATestServer(t, mock.URL)

	body := `{"jsonrpc":"2.0","id":1,"method":"tasks/send","params":{"message":{"role":"user","parts":[{"type":"text","text":"Use the frontend model"}]},"metadata":{"model":"gpt-4o"}}}`
	req := httptest.NewRequest("POST", "/v1/a2a", bytes.NewBufferString(body))
	req.Header.Set("Authorization", "Bearer sk-test-key-001")
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()

	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want %d. Body: %s", w.Code, http.StatusOK, w.Body.String())
	}

	var resp mcp.Message
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("parsing a2a response: %v", err)
	}
	if resp.Error != nil {
		t.Fatalf("unexpected JSON-RPC error: %s", resp.Error.Message)
	}

	var task agentcca2a.Task
	if err := json.Unmarshal(resp.Result, &task); err != nil {
		t.Fatalf("parsing task result: %v", err)
	}
	if task.Status.State != agentcca2a.TaskStatusCompleted {
		t.Fatalf("task.status.state = %q, want %q", task.Status.State, agentcca2a.TaskStatusCompleted)
	}
	if len(task.Artifacts) == 0 || len(task.Artifacts[0].Parts) == 0 || task.Artifacts[0].Parts[0].Text != "validated response" {
		t.Fatalf("unexpected task artifacts: %#v", task.Artifacts)
	}
}

func TestA2ATasksGetAvailableUnderV1WithAuth(t *testing.T) {
	mock := startValidatedMockOpenAI(t, 0)
	defer mock.Close()

	srv := createAuthRequiredA2ATestServer(t, mock.URL)

	sendBody := `{"jsonrpc":"2.0","id":1,"method":"tasks/send","params":{"message":{"role":"user","parts":[{"type":"text","text":"Fetch me later"}]},"metadata":{"model":"gpt-4o"}}}`
	sendReq := httptest.NewRequest("POST", "/v1/a2a", bytes.NewBufferString(sendBody))
	sendReq.Header.Set("Authorization", "Bearer sk-test-key-001")
	sendReq.Header.Set("Content-Type", "application/json")
	sendW := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(sendW, sendReq)

	var sendResp mcp.Message
	if err := json.Unmarshal(sendW.Body.Bytes(), &sendResp); err != nil {
		t.Fatalf("parsing send response: %v", err)
	}
	var sentTask agentcca2a.Task
	if err := json.Unmarshal(sendResp.Result, &sentTask); err != nil {
		t.Fatalf("parsing sent task: %v", err)
	}

	getBody := fmt.Sprintf(`{"jsonrpc":"2.0","id":2,"method":"tasks/get","params":{"task_id":"%s"}}`, sentTask.ID)
	getReq := httptest.NewRequest("POST", "/v1/a2a", bytes.NewBufferString(getBody))
	getReq.Header.Set("Authorization", "Bearer sk-test-key-001")
	getReq.Header.Set("Content-Type", "application/json")
	getW := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(getW, getReq)

	if getW.Code != http.StatusOK {
		t.Fatalf("status = %d, want %d. Body: %s", getW.Code, http.StatusOK, getW.Body.String())
	}

	var getResp mcp.Message
	if err := json.Unmarshal(getW.Body.Bytes(), &getResp); err != nil {
		t.Fatalf("parsing get response: %v", err)
	}
	if getResp.Error != nil {
		t.Fatalf("unexpected JSON-RPC error: %s", getResp.Error.Message)
	}

	var gotTask agentcca2a.Task
	if err := json.Unmarshal(getResp.Result, &gotTask); err != nil {
		t.Fatalf("parsing retrieved task: %v", err)
	}
	if gotTask.ID != sentTask.ID {
		t.Fatalf("task.id = %q, want %q", gotTask.ID, sentTask.ID)
	}
	if gotTask.Status.State != agentcca2a.TaskStatusCompleted {
		t.Fatalf("task.status.state = %q, want %q", gotTask.Status.State, agentcca2a.TaskStatusCompleted)
	}
}

func TestA2AReturnImmediatelyAndCancelUnderV1WithAuth(t *testing.T) {
	mock := startValidatedMockOpenAI(t, 300*time.Millisecond)
	defer mock.Close()

	srv := createAuthRequiredA2ATestServer(t, mock.URL)

	sendBody := `{"jsonrpc":"2.0","id":1,"method":"tasks/send","params":{"message":{"role":"user","parts":[{"type":"text","text":"Cancel me"}]},"metadata":{"model":"gpt-4o"},"configuration":{"returnImmediately":true}}}`
	sendReq := httptest.NewRequest("POST", "/v1/a2a", bytes.NewBufferString(sendBody))
	sendReq.Header.Set("Authorization", "Bearer sk-test-key-001")
	sendReq.Header.Set("Content-Type", "application/json")
	sendW := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(sendW, sendReq)

	if sendW.Code != http.StatusOK {
		t.Fatalf("status = %d, want %d. Body: %s", sendW.Code, http.StatusOK, sendW.Body.String())
	}

	var sendResp mcp.Message
	if err := json.Unmarshal(sendW.Body.Bytes(), &sendResp); err != nil {
		t.Fatalf("parsing send response: %v", err)
	}
	if sendResp.Error != nil {
		t.Fatalf("unexpected JSON-RPC error: %s", sendResp.Error.Message)
	}

	var sentTask agentcca2a.Task
	if err := json.Unmarshal(sendResp.Result, &sentTask); err != nil {
		t.Fatalf("parsing sent task: %v", err)
	}
	if sentTask.Status.State != agentcca2a.TaskStatusWorking {
		t.Fatalf("initial task.status.state = %q, want %q", sentTask.Status.State, agentcca2a.TaskStatusWorking)
	}

	cancelBody := fmt.Sprintf(`{"jsonrpc":"2.0","id":2,"method":"tasks/cancel","params":{"task_id":"%s"}}`, sentTask.ID)
	cancelReq := httptest.NewRequest("POST", "/v1/a2a", bytes.NewBufferString(cancelBody))
	cancelReq.Header.Set("Authorization", "Bearer sk-test-key-001")
	cancelReq.Header.Set("Content-Type", "application/json")
	cancelW := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(cancelW, cancelReq)

	if cancelW.Code != http.StatusOK {
		t.Fatalf("cancel status = %d, want %d. Body: %s", cancelW.Code, http.StatusOK, cancelW.Body.String())
	}

	var cancelResp mcp.Message
	if err := json.Unmarshal(cancelW.Body.Bytes(), &cancelResp); err != nil {
		t.Fatalf("parsing cancel response: %v", err)
	}
	if cancelResp.Error != nil {
		t.Fatalf("unexpected cancel JSON-RPC error: %s", cancelResp.Error.Message)
	}

	var canceledTask agentcca2a.Task
	if err := json.Unmarshal(cancelResp.Result, &canceledTask); err != nil {
		t.Fatalf("parsing canceled task: %v", err)
	}
	if canceledTask.Status.State != agentcca2a.TaskStatusCanceled {
		t.Fatalf("canceled task.status.state = %q, want %q", canceledTask.Status.State, agentcca2a.TaskStatusCanceled)
	}

	time.Sleep(50 * time.Millisecond)
	getBody := fmt.Sprintf(`{"jsonrpc":"2.0","id":3,"method":"tasks/get","params":{"task_id":"%s"}}`, sentTask.ID)
	getReq := httptest.NewRequest("POST", "/v1/a2a", bytes.NewBufferString(getBody))
	getReq.Header.Set("Authorization", "Bearer sk-test-key-001")
	getReq.Header.Set("Content-Type", "application/json")
	getW := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(getW, getReq)

	var getResp mcp.Message
	if err := json.Unmarshal(getW.Body.Bytes(), &getResp); err != nil {
		t.Fatalf("parsing get response: %v", err)
	}
	var gotTask agentcca2a.Task
	if err := json.Unmarshal(getResp.Result, &gotTask); err != nil {
		t.Fatalf("parsing retrieved task: %v", err)
	}
	if gotTask.Status.State != agentcca2a.TaskStatusCanceled {
		t.Fatalf("retrieved task.status.state = %q, want %q", gotTask.Status.State, agentcca2a.TaskStatusCanceled)
	}
}

func TestChatCompletionByokKeyCannotUseGlobalProvider(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	srv := createByokAuthTestServer(t, mock.URL)

	reqBody := `{"model":"gpt-4o","messages":[{"role":"user","content":"Hello"}]}`
	req := httptest.NewRequest("POST", "/v1/chat/completions", bytes.NewBufferString(reqBody))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer sk-agentcc-byok-test")
	w := httptest.NewRecorder()

	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusForbidden {
		t.Fatalf("status = %d, want %d. Body: %s", w.Code, http.StatusForbidden, w.Body.String())
	}

	var resp models.ErrorResponse
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("parsing error response: %v", err)
	}
	if resp.Error.Type != models.ErrTypePermission {
		t.Fatalf("error.type = %q, want %q", resp.Error.Type, models.ErrTypePermission)
	}
	if resp.Error.Code != "permission_denied" {
		t.Fatalf("error.code = %q, want %q", resp.Error.Code, "permission_denied")
	}
	if strings.Contains(resp.Error.Message, "internal API key") {
		t.Fatalf("error.message should not leak internal wording: %q", resp.Error.Message)
	}
}

// The env-seeded internal key (AGENTCC_INTERNAL_API_KEY) must reach the global,
// FutureAGI-credentialed providers — i.e. loadFromEnv types it "internal", not
// byok. This goes through the real path (config.Load -> keystore -> resolveProvider),
// so a mistyped seed surfaces as a 403 here, not just a config-struct mismatch.
func TestChatCompletionEnvSeededInternalKeyReachesGlobalProvider(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	t.Setenv("AGENTCC_INTERNAL_API_KEY", "sk-agentcc-internal-test")
	cfg, err := config.Load("")
	if err != nil {
		t.Fatalf("config.Load: %v", err)
	}
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL:   mock.URL,
		APIFormat: "openai",
		Models:    []string{"gpt-4o", "gpt-4o-mini"},
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)

	reqBody := `{"model":"gpt-4o","messages":[{"role":"user","content":"Hello"}]}`
	req := httptest.NewRequest("POST", "/v1/chat/completions", bytes.NewBufferString(reqBody))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer sk-agentcc-internal-test")
	w := httptest.NewRecorder()

	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200 — the env-seeded internal key must reach the global provider (a byok-typed seed 403s here). Body: %s", w.Code, w.Body.String())
	}
}

func TestA2AByokKeyDoesNotLeakInternalPermissionMessage(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	srv := createByokA2ATestServer(t, mock.URL)

	body := `{"jsonrpc":"2.0","id":1,"method":"tasks/send","params":{"message":{"role":"user","parts":[{"type":"text","text":"Hello"}]},"metadata":{"model":"gpt-4o"}}}`
	req := httptest.NewRequest("POST", "/v1/a2a", bytes.NewBufferString(body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer sk-agentcc-byok-test")
	w := httptest.NewRecorder()

	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want %d. Body: %s", w.Code, http.StatusOK, w.Body.String())
	}

	var resp mcp.Message
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("parsing a2a response: %v", err)
	}
	if resp.Error != nil {
		t.Fatalf("unexpected JSON-RPC error: %s", resp.Error.Message)
	}

	var task agentcca2a.Task
	if err := json.Unmarshal(resp.Result, &task); err != nil {
		t.Fatalf("parsing task result: %v", err)
	}
	if task.Status.State != agentcca2a.TaskStatusFailed {
		t.Fatalf("task.status.state = %q, want %q", task.Status.State, agentcca2a.TaskStatusFailed)
	}
	if len(task.Status.Message) == 0 {
		t.Fatal("expected task error message")
	}
	if strings.Contains(task.Status.Message[0].Text, "internal API key") {
		t.Fatalf("task error should not leak internal wording: %q", task.Status.Message[0].Text)
	}
}

func TestChatCompletionStreaming(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	srv := createTestServer(t, mock.URL)

	reqBody := `{"model":"gpt-4o","messages":[{"role":"user","content":"Hello"}],"stream":true}`
	req := httptest.NewRequest("POST", "/v1/chat/completions", bytes.NewBufferString(reqBody))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()

	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != 200 {
		t.Fatalf("status = %d, want 200. Body: %s", w.Code, w.Body.String())
	}

	// Verify SSE content type.
	ct := w.Header().Get("Content-Type")
	if !strings.HasPrefix(ct, "text/event-stream") {
		t.Errorf("Content-Type = %q, want text/event-stream", ct)
	}

	// Parse SSE events.
	body := w.Body.String()
	lines := strings.Split(body, "\n")
	var dataLines []string
	for _, line := range lines {
		if strings.HasPrefix(line, "data: ") {
			dataLines = append(dataLines, strings.TrimPrefix(line, "data: "))
		}
	}

	if len(dataLines) < 2 {
		t.Fatalf("expected at least 2 data lines, got %d: %s", len(dataLines), body)
	}

	// Last data line should be [DONE].
	if dataLines[len(dataLines)-1] != "[DONE]" {
		t.Errorf("last data line = %q, want [DONE]", dataLines[len(dataLines)-1])
	}

	// First data line should be valid JSON chunk.
	var chunk models.StreamChunk
	if err := json.Unmarshal([]byte(dataLines[0]), &chunk); err != nil {
		t.Fatalf("parsing first chunk: %v", err)
	}
	if chunk.Object != "chat.completion.chunk" {
		t.Errorf("chunk object = %q, want chat.completion.chunk", chunk.Object)
	}
}

func TestChatCompletionStreaming_WritesFinalMetadataChunkBeforeDone(t *testing.T) {
	mock := startMockOpenAIWithUsageChunk(t)
	defer mock.Close()

	srv := createAuthRequiredTestServerWithPlugins(t, mock.URL, &metadataPostPlugin{})

	reqBody := `{"model":"gpt-4o","messages":[{"role":"user","content":"Hello"}],"stream":true}`
	req := httptest.NewRequest("POST", "/v1/chat/completions", bytes.NewBufferString(reqBody))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer sk-test-key-001")
	req.Header.Set("x-agentcc-include-metadata", "1")
	w := httptest.NewRecorder()

	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != 200 {
		t.Fatalf("status = %d, want 200. Body: %s", w.Code, w.Body.String())
	}
	if trailer := w.Header().Get("Trailer"); trailer != "" {
		t.Fatalf("Trailer header = %q, want empty", trailer)
	}

	body := w.Body.String()
	lines := strings.Split(body, "\n")
	var dataLines []string
	for _, line := range lines {
		if strings.HasPrefix(line, "data: ") {
			dataLines = append(dataLines, strings.TrimPrefix(line, "data: "))
		}
	}

	if len(dataLines) < 3 {
		t.Fatalf("expected at least 3 data lines, got %d: %s", len(dataLines), body)
	}
	if dataLines[len(dataLines)-1] != "[DONE]" {
		t.Fatalf("last data line = %q, want [DONE]", dataLines[len(dataLines)-1])
	}

	var finalChunk models.StreamChunk
	if err := json.Unmarshal([]byte(dataLines[len(dataLines)-2]), &finalChunk); err != nil {
		t.Fatalf("parsing final metadata chunk: %v", err)
	}
	if finalChunk.Object != "chat.completion.chunk" {
		t.Fatalf("final chunk object = %q, want chat.completion.chunk", finalChunk.Object)
	}
	if len(finalChunk.Choices) != 0 {
		t.Fatalf("final chunk choices length = %d, want 0", len(finalChunk.Choices))
	}
	if finalChunk.Usage == nil || finalChunk.Usage.TotalTokens != 30 {
		t.Fatalf("final chunk usage = %+v, want total_tokens=30", finalChunk.Usage)
	}
	if finalChunk.AgentccMetadata == nil {
		t.Fatal("expected agentcc metadata in final chunk")
	}
	if finalChunk.AgentccMetadata.Cost != 0.0045 {
		t.Fatalf("final chunk cost = %v, want 0.0045", finalChunk.AgentccMetadata.Cost)
	}
	if !strings.Contains(dataLines[len(dataLines)-2], `"latency_ms":`) {
		t.Fatalf("final chunk body missing latency_ms: %s", dataLines[len(dataLines)-2])
	}
	if finalChunk.Model != "gpt-4o" {
		t.Fatalf("final chunk model = %q, want gpt-4o", finalChunk.Model)
	}
	if finalChunk.ID != "chatcmpl-test" {
		t.Fatalf("final chunk id = %q, want chatcmpl-test", finalChunk.ID)
	}
}

func TestChatCompletionStreaming_OmitsFinalMetadataByDefault(t *testing.T) {
	mock := startMockOpenAIWithUsageChunk(t)
	defer mock.Close()

	srv := createAuthRequiredTestServerWithPlugins(t, mock.URL, &metadataPostPlugin{})

	reqBody := `{"model":"gpt-4o","messages":[{"role":"user","content":"Hello"}],"stream":true}`
	req := httptest.NewRequest("POST", "/v1/chat/completions", bytes.NewBufferString(reqBody))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer sk-test-key-001")
	w := httptest.NewRecorder()

	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want %d. Body: %s", w.Code, http.StatusOK, w.Body.String())
	}

	body := w.Body.String()
	lines := strings.Split(body, "\n")
	var dataLines []string
	for _, line := range lines {
		if strings.HasPrefix(line, "data: ") {
			dataLines = append(dataLines, strings.TrimPrefix(line, "data: "))
		}
	}

	if len(dataLines) < 3 {
		t.Fatalf("expected at least 3 data lines, got %d: %s", len(dataLines), body)
	}
	if strings.Contains(dataLines[len(dataLines)-2], `"agentcc_metadata"`) {
		t.Fatalf("final chunk unexpectedly included agentcc_metadata: %s", dataLines[len(dataLines)-2])
	}
}

func TestChatCompletionValidation(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	srv := createTestServer(t, mock.URL)

	tests := []struct {
		name       string
		body       string
		wantStatus int
		wantCode   string
	}{
		{
			name:       "missing model",
			body:       `{"messages":[{"role":"user","content":"hi"}]}`,
			wantStatus: 400,
			wantCode:   "missing_model",
		},
		{
			name:       "missing messages",
			body:       `{"model":"gpt-4o"}`,
			wantStatus: 400,
			wantCode:   "missing_messages",
		},
		{
			name:       "empty messages",
			body:       `{"model":"gpt-4o","messages":[]}`,
			wantStatus: 400,
			wantCode:   "missing_messages",
		},
		{
			name:       "invalid json",
			body:       `not json`,
			wantStatus: 400,
			wantCode:   "invalid_json",
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			req := httptest.NewRequest("POST", "/v1/chat/completions", bytes.NewBufferString(tt.body))
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)

			if w.Code != tt.wantStatus {
				t.Errorf("status = %d, want %d. Body: %s", w.Code, tt.wantStatus, w.Body.String())
			}

			var errResp models.ErrorResponse
			json.Unmarshal(w.Body.Bytes(), &errResp)
			if errResp.Error.Code != tt.wantCode {
				t.Errorf("error code = %q, want %q", errResp.Error.Code, tt.wantCode)
			}
		})
	}
}

func TestListModels(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	srv := createTestServer(t, mock.URL)

	req := httptest.NewRequest("GET", "/v1/models", nil)
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != 200 {
		t.Fatalf("status = %d, want 200", w.Code)
	}

	var resp models.ModelListResponse
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("parsing response: %v", err)
	}

	if resp.Object != "list" {
		t.Errorf("object = %q, want list", resp.Object)
	}
	if len(resp.Data) == 0 {
		t.Error("should return at least one model")
	}
}

func TestShouldApplyOrgProviderOverride(t *testing.T) {
	tests := []struct {
		name string
		rc   *models.RequestContext
		want bool
	}{
		{
			name: "applies for normal byok key",
			rc:   &models.RequestContext{Metadata: map[string]string{"key_type": "byok"}},
			want: true,
		},
		{
			name: "skips for internal key",
			rc:   &models.RequestContext{Metadata: map[string]string{"key_type": "internal"}},
			want: false,
		},
		{
			name: "skips for resolved org provider fallback",
			rc:   &models.RequestContext{Metadata: map[string]string{"org_provider": "true"}},
			want: false,
		},
		{
			name: "skips for direct org model match",
			rc:   &models.RequestContext{Metadata: map[string]string{"org_provider_model_match": "gpt-4o"}},
			want: false,
		},
		{
			name: "skips nil rc",
			rc:   nil,
			want: false,
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			if got := shouldApplyOrgProviderOverride(tt.rc); got != tt.want {
				t.Fatalf("shouldApplyOrgProviderOverride() = %v, want %v", got, tt.want)
			}
		})
	}
}

func listModelIDs(t *testing.T, srv *Server, path, key string) (int, map[string]bool) {
	t.Helper()
	req := httptest.NewRequest("GET", path, nil)
	if key != "" {
		req.Header.Set("Authorization", "Bearer "+key)
	}
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	ids := map[string]bool{}
	if w.Code == http.StatusOK && path == "/v1/models" {
		var resp models.ModelListResponse
		if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
			t.Fatalf("parsing response: %v", err)
		}
		for _, m := range resp.Data {
			ids[m.ID] = true
		}
	}
	return w.Code, ids
}

func TestListModels_TenantKeyListsOnlyOrgModels(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()
	srv := createOrgScopedModelsTestServer(t, mock.URL)

	code, ids := listModelIDs(t, srv, "/v1/models", "sk-agentcc-org-test")
	if code != http.StatusOK {
		t.Fatalf("status = %d, want 200", code)
	}
	if len(ids) != 2 || !ids["gpt-4o"] || !ids["claude-sonnet-4-6"] {
		t.Fatalf("ids = %#v, want only the org models gpt-4o and claude-sonnet-4-6", ids)
	}
	if ids["gpt-4o-mini"] {
		t.Fatal("global-only model gpt-4o-mini is listed for a key that cannot call it")
	}
}

func TestListModels_TenantKeyWithoutOrgListsNothing(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()
	srv := createOrgScopedModelsTestServer(t, mock.URL)

	code, ids := listModelIDs(t, srv, "/v1/models", "sk-agentcc-no-org-test")
	if code != http.StatusOK {
		t.Fatalf("status = %d, want 200", code)
	}
	if len(ids) != 0 {
		t.Fatalf("ids = %#v, want none for a tenant key with no org models", ids)
	}
}

func TestListModels_InternalKeyListsGlobalAndOrgModels(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()
	srv := createOrgScopedModelsTestServer(t, mock.URL)

	_, ids := listModelIDs(t, srv, "/v1/models", "sk-agentcc-org-internal-test")
	if len(ids) != 3 || !ids["gpt-4o"] || !ids["gpt-4o-mini"] || !ids["claude-sonnet-4-6"] {
		t.Fatalf("ids = %#v, want gpt-4o, gpt-4o-mini and claude-sonnet-4-6", ids)
	}
}

func TestGetModel_GlobalModelHiddenFromTenantKey(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()
	srv := createOrgScopedModelsTestServer(t, mock.URL)

	if code, _ := listModelIDs(t, srv, "/v1/models/gpt-4o-mini", "sk-agentcc-org-test"); code != http.StatusNotFound {
		t.Fatalf("tenant key status = %d, want 404", code)
	}
	if code, _ := listModelIDs(t, srv, "/v1/models/gpt-4o", "sk-agentcc-org-test"); code != http.StatusOK {
		t.Fatalf("tenant key own-model status = %d, want 200", code)
	}
	if code, _ := listModelIDs(t, srv, "/v1/models/gpt-4o-mini", "sk-agentcc-org-internal-test"); code != http.StatusOK {
		t.Fatalf("internal key status = %d, want 200", code)
	}
}

func TestCreateEmbedding_InternalKeySkipsOrgProviderOverride(t *testing.T) {
	var upstreamAuth string
	mock := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// The provider's async connectivity check (GET /v1/models, no auth) hits
		// this same mock; capture auth only from the embedding call so a late ping
		// can't clobber it to "" and flake the assertion.
		if strings.HasSuffix(r.URL.Path, "/embeddings") {
			upstreamAuth = r.Header.Get("Authorization")
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(models.EmbeddingResponse{
			Object: "list",
			Data: []models.EmbeddingData{{
				Object:    "embedding",
				Index:     0,
				Embedding: json.RawMessage(`[0.1,0.2,0.3]`),
			}},
			Model: "gpt-4o",
			Usage: &models.EmbeddingUsage{PromptTokens: 3, TotalTokens: 3},
		})
	}))
	defer mock.Close()

	srv := createOrgScopedModelsTestServer(t, mock.URL)

	reqBody := `{"model":"gpt-4o","input":"hello"}`
	req := httptest.NewRequest("POST", "/v1/embeddings", bytes.NewBufferString(reqBody))
	req.Header.Set("Authorization", "Bearer sk-agentcc-org-internal-test")
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want %d; body=%s", w.Code, http.StatusOK, w.Body.String())
	}
	if upstreamAuth != "Bearer platform-openai-key" {
		t.Fatalf("upstream authorization = %q, want Bearer platform-openai-key", upstreamAuth)
	}
}

// embeddingLabelObserver runs after the cost plugin and copies what each
// request was recorded with; rc is released when the handler returns.
type embeddingLabelObserver struct {
	mu   sync.Mutex
	seen []embeddingLabel
}

type embeddingLabel struct {
	model, resolvedModel, provider string
	metadata                       map[string]string
}

func (o *embeddingLabelObserver) Name() string  { return "embedding_label_observer" }
func (o *embeddingLabelObserver) Priority() int { return 501 }
func (o *embeddingLabelObserver) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (o *embeddingLabelObserver) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	metadata := make(map[string]string, len(rc.Metadata))
	for k, v := range rc.Metadata {
		metadata[k] = v
	}
	o.mu.Lock()
	defer o.mu.Unlock()
	o.seen = append(o.seen, embeddingLabel{model: rc.Model, resolvedModel: rc.ResolvedModel, provider: rc.Provider, metadata: metadata})
	return pipeline.ResultContinue()
}

// shutdownOnCleanup stops srv when the test ends. New starts the async
// workers whether or not the server ever listens.
func shutdownOnCleanup(t *testing.T, srv *Server) {
	t.Helper()
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = srv.Shutdown(ctx)
	})
}

// An embedding alias with no price, sent upstream as a model the catalogue
// states is free, is labelled catalogue from the name it was sent as, on each
// route that changes that name: a routing target's model_override, a
// conditional route's and a model fallback. Nothing is priced: no cost, no
// x-agentcc-cost or x-agentcc-model-used header, and ResolvedModel stays
// empty, so the request log records the alias. The org's own provider and
// model map send the alias itself, so those requests stay unpriced.
func TestCreateEmbedding_RoutedAliasLabelledFromServedModel(t *testing.T) {
	const alias, servedModel = "team-embed-alias", "doubao-embedding"
	const internalKey, byokKey = "sk-agentcc-embed-internal", "sk-agentcc-embed-byok"
	targetRoute := func(cfg *config.Config) {
		cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{alias: {{Provider: "embedder", ModelOverride: servedModel}}}
	}
	conditionalRoute := func(cfg *config.Config) {
		cfg.Routing.ConditionalRoutes = []config.ConditionalRouteConfig{{
			Name:      "embed-alias",
			Condition: config.ConditionConfig{Field: "model", Op: "$eq", Value: alias},
			Action:    config.RouteActionConfig{Provider: "embedder", ModelOverride: servedModel},
		}}
	}
	fallbackRoute := func(cfg *config.Config) {
		cfg.Routing.ModelFallbacks = map[string][]string{alias: {servedModel}}
	}
	orgModelMap := &tenant.OrgConfig{ModelMap: map[string]string{alias: "embedder"}}
	orgProvider := &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"embedder": {Enabled: true, APIKey: "org-embed-key", Models: []string{alias}},
	}}
	for _, tc := range []struct {
		name   string
		key    string
		org    *tenant.OrgConfig
		route  func(cfg *config.Config)
		marker string // metadata the route under test sets
		sent   string
		source string
	}{
		{"routing target model_override", internalKey, nil, targetRoute, "", servedModel, costplugin.CostSourceCatalogue},
		{"conditional route model_override", internalKey, nil, conditionalRoute, "routing_rule", servedModel, costplugin.CostSourceCatalogue},
		{"model fallback", internalKey, nil, fallbackRoute, "fallback_model", servedModel, costplugin.CostSourceCatalogue},
		{"org model map", internalKey, orgModelMap, nil, "model_map_matched", alias, costplugin.CostSourceUnpriced},
		{"org provider", byokKey, orgProvider, nil, "org_provider", alias, costplugin.CostSourceUnpriced},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var sent atomic.Value
			mock := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				// The provider's async connectivity check hits this mock too.
				if !strings.HasSuffix(r.URL.Path, "/embeddings") {
					_, _ = io.WriteString(w, `{"object":"list","data":[]}`)
					return
				}
				var req models.EmbeddingRequest
				if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
					w.WriteHeader(http.StatusBadRequest)
					return
				}
				sent.Store(req.Model)
				_ = json.NewEncoder(w).Encode(models.EmbeddingResponse{
					Object: "list",
					Data: []models.EmbeddingData{{
						Object:    "embedding",
						Index:     0,
						Embedding: json.RawMessage(`[0.1,0.2,0.3]`),
					}},
					Model: req.Model,
					Usage: &models.EmbeddingUsage{PromptTokens: 3, TotalTokens: 3},
				})
			}))
			defer mock.Close()

			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			cfg.Auth.Keys = []config.AuthKeyConfig{
				{Name: "embed-internal", Key: internalKey, Owner: "test-org", KeyType: "internal", Metadata: map[string]string{"org_id": "org-embed"}},
				{Name: "embed-byok", Key: byokKey, Owner: "user", KeyType: "byok", Metadata: map[string]string{"org_id": "org-embed"}},
			}
			cfg.Providers["embedder"] = config.ProviderConfig{BaseURL: mock.URL, APIKey: "platform-embed-key", APIFormat: "openai", Models: []string{servedModel}}
			// A second provider, so the alias has no only-provider default.
			cfg.Providers["other"] = config.ProviderConfig{BaseURL: mock.URL, APIKey: "platform-other-key", APIFormat: "openai", Models: []string{"other-model"}}
			if tc.route != nil {
				tc.route(cfg)
			}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatalf("creating registry: %v", err)
			}
			tenantStore := tenant.NewStore()
			if tc.org != nil {
				tenantStore.Set("org-embed", tc.org)
			}
			db := testModelDBPtr()
			if !db.Load().StatedFree(servedModel, "embedder", "") || db.Load().StatedFree(alias, "embedder", "") {
				t.Fatalf("fixture: %s must be stated free and %s unknown", servedModel, alias)
			}
			observer := &embeddingLabelObserver{}
			cost := costplugin.New(true, db.Load, tenantStore, nil)
			srv := New(cfg, "", registry, pipeline.NewEngine(cost, observer), nil, nil, nil, nil, db, tenantStore, nil)
			shutdownOnCleanup(t, srv)
			cost.SetPriceTables(srv.ServedPriceTableName)
			srv.ready.Store(true)

			req := httptest.NewRequest("POST", "/v1/embeddings", bytes.NewBufferString(fmt.Sprintf(`{"model":%q,"input":"hello"}`, alias)))
			req.Header.Set("Authorization", "Bearer "+tc.key)
			req.Header.Set("Content-Type", "application/json")
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)

			if w.Code != http.StatusOK {
				t.Fatalf("status = %d, want %d; body=%s", w.Code, http.StatusOK, w.Body.String())
			}
			if got, _ := sent.Load().(string); got != tc.sent {
				t.Fatalf("upstream model = %q, want %q", got, tc.sent)
			}
			if got := w.Header().Get("x-agentcc-provider"); got != "embedder" {
				t.Fatalf("x-agentcc-provider = %q, want embedder", got)
			}
			for _, header := range []string{"x-agentcc-cost", "x-agentcc-model-used"} {
				if got := w.Header().Values(header); len(got) != 0 {
					t.Fatalf("%s = %q, want no header", header, got)
				}
			}

			observer.mu.Lock()
			defer observer.mu.Unlock()
			if len(observer.seen) != 1 {
				t.Fatalf("post plugins ran %d times, want 1", len(observer.seen))
			}
			got := observer.seen[0]
			if tc.marker != "" && got.metadata[tc.marker] == "" {
				t.Fatalf("metadata %q not set; the request did not take the route under test: %v", tc.marker, got.metadata)
			}
			if got.metadata["cost_source"] != tc.source {
				t.Fatalf("cost_source = %q, want %q", got.metadata["cost_source"], tc.source)
			}
			if amount, ok := got.metadata["cost"]; ok {
				t.Fatalf("cost = %q, want none", amount)
			}
			if _, ok := got.metadata[costplugin.MetadataCatalogue]; ok {
				t.Fatalf("%s set, want none", costplugin.MetadataCatalogue)
			}
			if got.resolvedModel != "" || got.model != alias || got.provider != "embedder" {
				t.Fatalf("ResolvedModel=%q Model=%q Provider=%q; want \"\", %q, embedder", got.resolvedModel, got.model, got.provider, alias)
			}
		})
	}
}

func TestCreateEmbedding_CohereRouteLabelledFromModelSent(t *testing.T) {
	const bare = "doubao-embedding"
	base := embeddingRouteCase{
		format: "cohere", provider: "embedder", target: "cohere/" + bare,
		wire: bare, freeKey: bare, source: "catalogue",
	}
	t.Run("bare declaration", func(t *testing.T) {
		checkEmbeddingRouteLabel(t, base)
	})
	t.Run("org prices configured target", func(t *testing.T) {
		tc := base
		tc.orgPricesTarget, tc.source = true, "unpriced"
		checkEmbeddingRouteLabel(t, tc)
	})
	t.Run("qualified declaration on renamed provider", func(t *testing.T) {
		zero := 0.0
		tc := base
		tc.target, tc.wire = "cohere/team-embed", "team-embed"
		tc.freeKey = tc.target
		tc.overrides = map[string]modeldb.ModelOverride{tc.target: {Pricing: &modeldb.PricingOverride{InputPerToken: &zero, OutputPerToken: &zero}}}
		checkEmbeddingRouteLabel(t, tc)
	})
	t.Run("catalogue prices configured target", func(t *testing.T) {
		rate := 1e-7
		tc := base
		tc.provider, tc.target, tc.source = "cohere", "partner/"+bare, "unpriced"
		tc.overrides = map[string]modeldb.ModelOverride{tc.target: {Pricing: &modeldb.PricingOverride{InputPerToken: &rate}}}
		checkEmbeddingRouteLabel(t, tc)
	})
}

func TestCreateEmbedding_AzureRouteLabelledFromDeployment(t *testing.T) {
	zero := 0.0
	const deployment = "team-embed"
	overrides := map[string]modeldb.ModelOverride{deployment: {Pricing: &modeldb.PricingOverride{InputPerToken: &zero, OutputPerToken: &zero}}}
	checkEmbeddingRouteLabel(t, embeddingRouteCase{
		format: "azure", provider: "embedder", target: "azure/" + deployment,
		wire: deployment, freeKey: deployment, source: "catalogue", overrides: overrides,
	})
}

type embeddingRouteCase struct {
	format, provider, target, wire, freeKey, source string
	overrides                                       map[string]modeldb.ModelOverride
	orgPricesTarget                                 bool
}

func checkEmbeddingRouteLabel(t *testing.T, tc embeddingRouteCase) {
	t.Helper()
	const alias, internalKey = "team-embed-alias", "sk-agentcc-embed-internal"
	var sent atomic.Value
	mock := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if tc.format == "azure" && strings.HasSuffix(r.URL.Path, "/embeddings") {
			sent.Store(r.URL.Path)
			_, _ = io.WriteString(w, `{"object":"list","data":[],"usage":{"prompt_tokens":3,"total_tokens":3}}`)
			return
		}
		if r.URL.Path != "/v2/embed" {
			_, _ = io.WriteString(w, `{"object":"list","data":[]}`)
			return
		}
		var req struct {
			Model string `json:"model"`
		}
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		sent.Store(req.Model)
		_, _ = io.WriteString(w, `{"id":"embed-1","embeddings":{"float":[[0.1,0.2,0.3]]},"texts":["hello"],"meta":{"billed_units":{"input_tokens":3}}}`)
	}))
	defer mock.Close()

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "embed-internal", Key: internalKey, Owner: "test-org", KeyType: "internal", Metadata: map[string]string{"org_id": "org-embed"}}}
	cfg.Providers[tc.provider] = config.ProviderConfig{BaseURL: mock.URL, APIKey: "platform-embed-key", APIFormat: tc.format, Models: []string{tc.wire}}
	// A second provider, so the alias has no only-provider default.
	cfg.Providers["other"] = config.ProviderConfig{BaseURL: mock.URL, APIKey: "platform-other-key", APIFormat: "openai", Models: []string{"other-model"}}
	cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{alias: {{Provider: tc.provider, ModelOverride: tc.target}}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	tenantStore := tenant.NewStore()
	if tc.orgPricesTarget {
		tenantStore.Set("org-embed", &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{
			Enabled: true, CustomPricing: map[string]*tenant.CustomPricing{tc.target: {InputPerMTok: 1}},
		}})
	}
	db := new(atomic.Pointer[modeldb.ModelDB])
	db.Store(modeldb.New(modeldb.BundledModels, tc.overrides))
	for _, key := range []string{alias, tc.target, tc.wire} {
		if db.Load().StatedFree(key, "", "") != (key == tc.freeKey) {
			t.Fatalf("fixture: only %q should have an exact free declaration, checked %q", tc.freeKey, key)
		}
	}
	observer := &embeddingLabelObserver{}
	cost := costplugin.New(true, db.Load, tenantStore, nil)
	srv := New(cfg, "", registry, pipeline.NewEngine(cost, observer), nil, nil, nil, nil, db, tenantStore, nil)
	shutdownOnCleanup(t, srv)
	cost.SetPriceTables(srv.ServedPriceTableName)
	srv.ready.Store(true)

	req := httptest.NewRequest("POST", "/v1/embeddings", bytes.NewBufferString(fmt.Sprintf(`{"model":%q,"input":"hello"}`, alias)))
	req.Header.Set("Authorization", "Bearer "+internalKey)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want %d; body=%s", w.Code, http.StatusOK, w.Body.String())
	}
	wantSent := tc.wire
	if tc.format == "azure" {
		wantSent = "/openai/deployments/" + tc.wire + "/embeddings"
	}
	if got, _ := sent.Load().(string); got != wantSent {
		t.Fatalf("upstream target = %q, want %q", got, wantSent)
	}
	for _, header := range []string{"x-agentcc-cost", "x-agentcc-model-used"} {
		if got := w.Header().Values(header); len(got) != 0 {
			t.Fatalf("%s = %q, want no header", header, got)
		}
	}
	observer.mu.Lock()
	defer observer.mu.Unlock()
	if len(observer.seen) != 1 {
		t.Fatalf("post plugins ran %d times, want 1", len(observer.seen))
	}
	got := observer.seen[0]
	if got.metadata["cost_source"] != tc.source {
		t.Fatalf("cost_source = %q, want %q", got.metadata["cost_source"], tc.source)
	}
	if amount, ok := got.metadata["cost"]; ok {
		t.Fatalf("cost = %q, want none", amount)
	}
	if got.resolvedModel != "" || got.model != alias || got.provider != tc.provider {
		t.Fatalf("ResolvedModel=%q Model=%q Provider=%q; want \"\", %q, %q", got.resolvedModel, got.model, got.provider, alias, tc.provider)
	}
}

// An embedding is costed from the price table of the instance that served it,
// even when the org's provider cache is evicted before costing and a lookup by
// provider ID would reach the operator's instance. A model fallback sends the
// unpriced alias to the org's provider as a model declared free only under
// "gemini/": the Gemini table would label it catalogue, and the serving
// instance's table leaves it unpriced.
//
// An org's own base_url cannot reach a loopback test server, so the org's
// instance here is layered on the operator's OpenAI-format config and states
// the same table. Swapping the operator's instance for a Gemini one while the
// request is served gives the two different tables, as an org's own
// OpenAI-compatible upstream and an operator Gemini provider sharing its ID
// would have.
func TestCreateEmbedding_PriceTableSurvivesOrgCacheEviction(t *testing.T) {
	const alias, model, internalKey = "team-embed-alias", "team-free-embed", "sk-agentcc-embed-internal"
	var onDispatch atomic.Value // func(), run while the upstream answers
	var sent, auth atomic.Value
	mock := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		// The providers' async connectivity checks hit this mock too.
		if !strings.HasSuffix(r.URL.Path, "/embeddings") {
			_, _ = io.WriteString(w, `{"object":"list","data":[]}`)
			return
		}
		var req models.EmbeddingRequest
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		sent.Store(req.Model)
		auth.Store(r.Header.Get("Authorization"))
		if f, ok := onDispatch.Load().(func()); ok {
			f()
		}
		_, _ = fmt.Fprintf(w, `{"object":"list","data":[{"object":"embedding","index":0,"embedding":[0.1,0.2,0.3]}],"model":%q,"usage":{"prompt_tokens":3,"total_tokens":3}}`, req.Model)
	}))
	defer mock.Close()

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "embed-internal", Key: internalKey, Owner: "test-org", KeyType: "internal", Metadata: map[string]string{"org_id": "org-embed"}}}
	cfg.Providers["embedder"] = config.ProviderConfig{BaseURL: mock.URL, APIKey: "platform-embed-key", APIFormat: "openai", Models: []string{"other-embed"}}
	// A second provider, so the alias has no only-provider default.
	cfg.Providers["other"] = config.ProviderConfig{BaseURL: mock.URL, APIKey: "platform-other-key", APIFormat: "openai", Models: []string{"other-model"}}
	cfg.Routing.ModelFallbacks = map[string][]string{alias: {model}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	geminiCfg := config.DefaultConfig()
	geminiCfg.Providers["embedder"] = config.ProviderConfig{BaseURL: mock.URL, APIKey: "platform-gemini-key", APIFormat: "gemini"}
	geminiRegistry, err := providers.NewRegistry(geminiCfg)
	if err != nil {
		t.Fatalf("creating gemini registry: %v", err)
	}
	geminiEmbedder, ok := geminiRegistry.GetProvider("embedder")
	if !ok || providers.PriceTableName(geminiEmbedder) != "gemini" {
		t.Fatal("fixture: the replacement instance must state the gemini table")
	}

	tenantStore := tenant.NewStore()
	tenantStore.Set("org-embed", &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"embedder": {Enabled: true, APIKey: "org-embed-key", Models: []string{model}},
	}})
	zero := 0.0
	db := modeldb.New(modeldb.BundledModels, map[string]modeldb.ModelOverride{
		"gemini/" + model: {Pricing: &modeldb.PricingOverride{InputPerToken: &zero, OutputPerToken: &zero}},
	})
	if !db.StatedFree(model, "embedder", "gemini") || db.StatedFree(model, "embedder", "") || db.StatedFree(alias, "embedder", "gemini") {
		t.Fatalf("fixture: %s must be stated free in the gemini table only, and %s nowhere", model, alias)
	}
	var dbPtr atomic.Pointer[modeldb.ModelDB]
	dbPtr.Store(db)
	observer := &embeddingLabelObserver{}
	cost := costplugin.New(true, dbPtr.Load, tenantStore, nil)
	srv := New(cfg, "", registry, pipeline.NewEngine(cost, observer), nil, nil, nil, nil, &dbPtr, tenantStore, nil)
	shutdownOnCleanup(t, srv)
	cost.SetPriceTables(srv.ServedPriceTableName)
	srv.ready.Store(true)
	onDispatch.Store(func() {
		srv.handlers.orgProviderCache.Evict("org-embed")
		registry.RegisterProvider("embedder", geminiEmbedder, nil)
	})

	req := httptest.NewRequest("POST", "/v1/embeddings", bytes.NewBufferString(fmt.Sprintf(`{"model":%q,"input":"hello"}`, alias)))
	req.Header.Set("Authorization", "Bearer "+internalKey)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want %d; body=%s", w.Code, http.StatusOK, w.Body.String())
	}
	if got, _ := sent.Load().(string); got != model {
		t.Fatalf("upstream model = %q, want %q", got, model)
	}
	if got, _ := auth.Load().(string); got != "Bearer org-embed-key" {
		t.Fatalf("upstream authorization = %q; the org's instance did not serve", got)
	}
	if got := srv.handlers.orgProviderCache.Get("org-embed", "embedder"); got != nil {
		t.Fatal("fixture: the org's instance must be evicted before costing")
	}
	if got := srv.ServedPriceTableName(&models.RequestContext{Provider: "embedder", Metadata: map[string]string{"org_id": "org-embed", "org_provider_model_match": model}}); got != "gemini" {
		t.Fatalf("fixture: a lookup by provider ID after the eviction reads %q, want gemini", got)
	}
	observer.mu.Lock()
	defer observer.mu.Unlock()
	if len(observer.seen) != 1 {
		t.Fatalf("post plugins ran %d times, want 1", len(observer.seen))
	}
	got := observer.seen[0]
	if got.metadata["org_provider_model_match"] == "" || got.metadata["fallback_model"] != model {
		t.Fatalf("the request did not take the org's provider by model fallback: %v", got.metadata)
	}
	if got.metadata["cost_source"] != costplugin.CostSourceUnpriced {
		t.Fatalf("cost_source = %q, want %q from the serving instance's table", got.metadata["cost_source"], costplugin.CostSourceUnpriced)
	}
	if amount, ok := got.metadata["cost"]; ok {
		t.Fatalf("cost = %q, want none", amount)
	}
}

func TestCreateResponse_AllowsOrgScopedModel(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	srv := createOrgScopedModelsTestServer(t, mock.URL)

	reqBody := `{"model":"gpt-4o","input":"What is 2+2?"}`
	req := httptest.NewRequest("POST", "/v1/responses", bytes.NewBufferString(reqBody))
	req.Header.Set("Authorization", "Bearer sk-agentcc-org-test")
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want %d; body=%s", w.Code, http.StatusOK, w.Body.String())
	}

	var resp map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("parsing response: %v", err)
	}
	if resp["object"] != "response" {
		t.Fatalf("object = %v, want response", resp["object"])
	}
}

func TestResponsesUpstreamErrorMapping(t *testing.T) {
	const marker = responsesDiagnosticMarker
	for _, tc := range []struct {
		name        string
		status      int
		body        string
		stream      bool
		wantStatus  int
		wantType    string
		wantCode    string
		wantMessage string
	}{
		{"HTTP rejection", 503, `{"error":{"type":"rate_limit_error","message":"` + marker + `"}}`, false,
			503, models.ErrTypeUpstream, "provider_503", "The provider could not complete the request."},
		{"failed response", 200, `{"id":"resp_failure","status":"failed","error":{"code":"rate_limit_exceeded","message":"` + marker + `"}}`, false,
			429, models.ErrTypeRateLimit, "provider_429", "The provider is rate limiting requests. Retry after a short wait."},
		{"failed without detail", 200, `{"id":"resp_failure","status":"failed","message":"` + marker + `"}`, false,
			502, models.ErrTypeUpstream, "provider_502", "The provider could not complete the request."},
		{"error envelope", 200, `{"id":"resp_failure","error":{"code":403,"message":"` + marker + `"}}`, false,
			403, models.ErrTypePermission, "provider_403", "The provider refused permission for this request."},
		{"repeated error field", 200, `{"id":"resp_failure","object":"response","error":{"message":"` + marker + `"},"error":null}`, false,
			502, models.ErrTypeUpstream, "provider_502", "The provider could not complete the request."},
		{"repeated object tag", 200, `{"id":"resp_failure","object":"` + marker + `","object":"response"}`, false,
			502, models.ErrTypeUpstream, "provider_502", "The provider could not complete the request."},
		{"repeated output array", 200, `{"id":"resp_failure","output":"` + marker + `","output":[]}`, false,
			502, models.ErrTypeUpstream, "provider_502", "The provider could not complete the request."},
		{"conflicting error classes", 200, `{"type":"permission_error","code":"rate_limit_exceeded","message":"` + marker + `"}`, false,
			502, models.ErrTypeUpstream, "provider_502", "The provider could not complete the request."},
		{"flat rate limit", 200, responsesRateLimitDiagnostic, false,
			429, models.ErrTypeRateLimit, "provider_429", "The provider is rate limiting requests. Retry after a short wait."},
		{"stream JSON flat rate limit", 200, responsesRateLimitDiagnostic, true,
			429, models.ErrTypeRateLimit, "provider_429", "The provider is rate limiting requests. Retry after a short wait."},
		{"failed envelope", 200, responsesFailedEnvelope, false,
			403, models.ErrTypePermission, "provider_403", "The provider refused permission for this request."},
		{"stream JSON failed envelope", 200, responsesFailedEnvelope, true,
			403, models.ErrTypePermission, "provider_403", "The provider refused permission for this request."},
		{"error object with output", 200, responsesTaggedDiagnostic, false,
			502, models.ErrTypeUpstream, "provider_502", "The provider could not complete the request."},
		{"non-response object with output", 200, `{"object":"other","output":[],"message":"` + marker + `"}`, false,
			502, models.ErrTypeUpstream, "provider_502", "The provider could not complete the request."},
		{"diagnostic with a response object tag", 200, `{"id":"resp_failure","object":"response","code":429,"message":"` + marker + `"}`, false,
			502, models.ErrTypeUpstream, "provider_502", "The provider could not complete the request."},
		{"diagnostic with a response output array", 200, `{"id":"resp_failure","output":[],"code":429,"message":"` + marker + `"}`, false,
			502, models.ErrTypeUpstream, "provider_502", "The provider could not complete the request."},
		{"stream startup", 401, marker, true,
			401, models.ErrTypeAuthentication, "provider_401", "The provider did not accept the credentials configured for it."},
		{"stream JSON error", 200, "\r\n " + `{"error":{"code":"rate_limit_exceeded","message":"` + marker + `"}}`, true,
			429, models.ErrTypeRateLimit, "provider_429", "The provider is rate limiting requests. Retry after a short wait."},
		{"stream JSON without failure fields", 200, `{"code":429,"message":"` + marker + `"}`, true,
			502, models.ErrTypeUpstream, "provider_502", "The provider could not complete the request."},
		{"stream text", 200, marker, true,
			502, models.ErrTypeUpstream, "provider_502", "The provider could not complete the request."},
		{"standalone diagnostic field", 200, "provider: " + marker + "\r\n\r\n", true,
			502, models.ErrTypeUpstream, "provider_502", "The provider could not complete the request."},
		{"stream oversized JSON", 200, `{"error":{"code":429,"message":"` + marker + `"}}` + strings.Repeat(" ", maxResponsesStartupBody), true,
			502, models.ErrTypeUpstream, "provider_502", "The provider could not complete the request."},
	} {
		t.Run(tc.name, func(t *testing.T) {
			mock := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/v1/responses" {
					io.WriteString(w, `{"data":[]}`)
					return
				}
				if json.Valid([]byte(tc.body)) {
					w.Header().Set("Content-Type", "application/json")
				}
				w.WriteHeader(tc.status)
				io.WriteString(w, tc.body)
			}))
			t.Cleanup(mock.Close)
			capture := &capturePlugin{}
			srv := createAuthRequiredTestServerWithPlugins(t, mock.URL, capture)
			shutdownOnCleanup(t, srv)
			body := fmt.Sprintf(`{"model":"gpt-4o","input":"hi","stream":%t}`, tc.stream)
			req := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(body))
			req.Header.Set("Authorization", "Bearer sk-test-key-001")
			req.Header.Set("Content-Type", "application/json")
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)

			var got models.ErrorResponse
			if err := json.Unmarshal(w.Body.Bytes(), &got); err != nil {
				t.Fatalf("decoding error: %v", err)
			}
			if w.Code != tc.wantStatus || got.Error.Type != tc.wantType || got.Error.Code != tc.wantCode || got.Error.Message != tc.wantMessage {
				t.Errorf("got %d %+v, want %d %s %s %q", w.Code, got.Error, tc.wantStatus, tc.wantType, tc.wantCode, tc.wantMessage)
			}
			if got := w.Header().Get("x-agentcc-upstream-status"); got != fmt.Sprint(tc.status) {
				t.Errorf("upstream status = %q, want %d", got, tc.status)
			}
			if strings.Contains(w.Body.String(), marker) {
				t.Error("client body contains the provider diagnostic")
			}
			if capture.runs.Load() != 1 || int(capture.status.Load()) != tc.wantStatus {
				t.Errorf("post-plugins ran %d times with status %d, want once with %d", capture.runs.Load(), capture.status.Load(), tc.wantStatus)
			}
			if tc.body == responsesFailedEnvelope {
				if usage := capture.usage.Load(); usage == nil || usage.PromptTokens != 11 || usage.CompletionTokens != 7 || usage.TotalTokens != 18 {
					t.Errorf("recorded usage = %+v, want 11 input, 7 output and 18 total tokens", usage)
				}
			}
			if srv.handlers.responsesStore.Get("resp_failure", "") != nil {
				t.Error("found a failed response in the response store")
			}
		})
	}
}

func TestResponsesOutputItemFieldsStayOpaque(t *testing.T) {
	const output = `[{"object":"one","object":"two","output":null,"output":[]}]`
	var payload responsesPayload
	if err := json.Unmarshal([]byte(`{"output":`+output+`}`), &payload); err != nil {
		t.Fatalf("decoding response with provider output: %v", err)
	}
	if string(payload.Output.value) != output {
		t.Errorf("output = %s, want %s", payload.Output.value, output)
	}
}

func TestCreateResponse_PreservesResolvedModelWhenProviderOmitsModel(t *testing.T) {
	mock := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/responses" || r.Method != http.MethodPost {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		resp := map[string]any{
			"id":         "resp_test_123",
			"object":     "response",
			"created_at": 1700000000,
			"status":     "completed",
			"model":      "",
			"output": []map[string]any{{
				"id":     "msg_test_123",
				"type":   "message",
				"status": "completed",
				"role":   "assistant",
				"content": []map[string]any{{
					"type": "output_text",
					"text": "2 + 2 equals 4.",
				}},
			}},
			"usage": map[string]any{
				"input_tokens":  10,
				"output_tokens": 5,
				"total_tokens":  15,
			},
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		json.NewEncoder(w).Encode(resp)
	}))
	defer mock.Close()

	srv := createAuthRequiredTestServerWithPlugins(t, mock.URL, &presetResolvedModelPlugin{})

	reqBody := `{"model":"gpt-4o","input":"What is 2+2?"}`
	req := httptest.NewRequest("POST", "/v1/responses", bytes.NewBufferString(reqBody))
	req.Header.Set("Authorization", "Bearer sk-test-key-001")
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want %d; body=%s", w.Code, http.StatusOK, w.Body.String())
	}
	if got := w.Header().Get("x-agentcc-model-used"); got != "gpt-4o" {
		t.Fatalf("x-agentcc-model-used = %q, want gpt-4o", got)
	}
}

func TestCreateResponse_NonStreamObjectTag(t *testing.T) {
	const marker = "synthetic provider text"
	output := `"output":[{"id":"msg_1","type":"message","status":"completed","role":"assistant","content":[{"type":"output_text","text":"` + marker + `"}]}]`
	rejected := models.UpstreamRejection(http.StatusOK)
	for _, tc := range []struct {
		name     string
		upstream string
		accepted bool
	}{
		{"tag absent with output array", `{"id":"resp_1","status":"completed",` + output + `}`, true},
		{"response tag with output array", `{"id":"resp_1","object":"response","status":"completed",` + output + `}`, true},
		{"different tag with output array", `{"id":"resp_1","object":"chat.completion","status":"completed",` + output + `}`, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			mock := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				io.WriteString(w, tc.upstream)
			}))
			defer mock.Close()

			srv := createAuthRequiredTestServer(t, mock.URL)
			req := httptest.NewRequest("POST", "/v1/responses", bytes.NewBufferString(`{"model":"gpt-4o","input":"hi"}`))
			req.Header.Set("Authorization", "Bearer sk-test-key-001")
			req.Header.Set("Content-Type", "application/json")
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)

			if tc.accepted {
				if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), marker) {
					t.Fatalf("want the provider result relayed with 200, got %d %q", w.Code, w.Body.String())
				}
				return
			}
			var got models.ErrorResponse
			if w.Code != rejected.Status || json.Unmarshal(w.Body.Bytes(), &got) != nil {
				t.Fatalf("want HTTP %d with a JSON error, got %d %q", rejected.Status, w.Code, w.Body.String())
			}
			if got.Error.Code != rejected.Code || got.Error.Message != rejected.Message {
				t.Errorf("error = %s %q, want %s %q", got.Error.Code, got.Error.Message, rejected.Code, rejected.Message)
			}
			if strings.Contains(w.Body.String(), marker) {
				t.Errorf("client body carries provider text: %q", w.Body.String())
			}
		})
	}
}

func TestCreateResponse_ComputesCostFromResponsesUsage(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	modelDBPtr := testModelDBPtr()
	srv := createAuthRequiredTestServerWithPlugins(t, mock.URL, costplugin.New(true, func() *modeldb.ModelDB {
		return modelDBPtr.Load()
	}, nil, nil))

	reqBody := `{"model":"gpt-4o","input":"What is 2+2?"}`
	req := httptest.NewRequest("POST", "/v1/responses", bytes.NewBufferString(reqBody))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer sk-test-key-001")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want %d; body=%s", w.Code, http.StatusOK, w.Body.String())
	}
	if got := w.Header().Get("x-agentcc-cost"); got != "0.000075" {
		t.Fatalf("x-agentcc-cost = %q, want %q", got, "0.000075")
	}
}

func TestAnthropicStreamReturnsWhenAllProviderChannelsClose(t *testing.T) {
	mock := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		fmt.Fprint(w, `data: {"candidates":[{"content":{"role":"model","parts":[{"text":"done"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":5,"candidatesTokenCount":1,"totalTokenCount":6}}`+"\n\n")
		w.(http.Flusher).Flush()
		<-r.Context().Done()
	}))
	defer mock.Close()

	cfg := routingFixtureConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name:    "test-service",
		Key:     "test-api-key",
		Owner:   "test-org",
		KeyType: "internal",
	}}
	cfg.Providers["vertex"] = config.ProviderConfig{
		BaseURL:        mock.URL,
		APIKey:         "unused",
		APIFormat:      "gemini",
		DefaultTimeout: time.Second,
		Models:         []string{"gemini-3.7-flash"},
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	srv := New(
		cfg,
		"",
		registry,
		pipeline.NewEngine(),
		nil,
		nil,
		nil,
		nil,
		testModelDBPtr(),
		nil,
		nil,
	)
	srv.ready.Store(true)

	ctx, cancel := context.WithTimeout(context.Background(), 500*time.Millisecond)
	defer cancel()
	reqBody := `{"model":"gemini-3.7-flash","max_tokens":32,"stream":true,"messages":[{"role":"user","content":"Say done"}]}`
	req := httptest.NewRequest("POST", "/v1/messages", bytes.NewBufferString(reqBody)).WithContext(ctx)
	req.Header.Set("x-api-key", "test-api-key")
	req.Header.Set("anthropic-version", "2023-06-01")
	req.Header.Set("Content-Type", "application/json")
	recorder := httptest.NewRecorder()
	started := time.Now()

	srv.httpServer.Handler.ServeHTTP(recorder, req)

	if elapsed := time.Since(started); elapsed > 200*time.Millisecond {
		t.Fatalf("stream handler waited %v after all provider channels closed", elapsed)
	}
	if !strings.Contains(recorder.Body.String(), "message_stop") {
		t.Fatalf("body = %s, want message_stop event", recorder.Body.String())
	}
}

func TestAnthropicMessages_AcceptsXAPIKeyAuth(t *testing.T) {
	mock := startMockAnthropicNative(t)
	defer mock.Close()

	srv := createAnthropicAuthTestServer(t, mock.URL)

	reqBody := `{"model":"claude-haiku-4-5","max_tokens":32,"messages":[{"role":"user","content":"Say exactly: ANTHROPIC_OK"}]}`
	req := httptest.NewRequest("POST", "/v1/messages", bytes.NewBufferString(reqBody))
	req.Header.Set("x-api-key", "test-api-key")
	req.Header.Set("anthropic-version", "2023-06-01")
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want %d; body=%s", w.Code, http.StatusOK, w.Body.String())
	}
	if !strings.Contains(w.Body.String(), "ANTHROPIC_OK") {
		t.Fatalf("body = %s, want Anthropic response", w.Body.String())
	}
}

func TestAnthropicMessages_AllowsOrgScopedModel(t *testing.T) {
	mock := startMockAnthropicNative(t)
	defer mock.Close()

	srv := createOrgScopedAnthropicTestServer(t, mock.URL)

	reqBody := `{"model":"claude-haiku-4-5","max_tokens":32,"messages":[{"role":"user","content":"Say exactly: ANTHROPIC_OK"}]}`
	req := httptest.NewRequest("POST", "/v1/messages", bytes.NewBufferString(reqBody))
	req.Header.Set("x-api-key", "sk-agentcc-org-anthropic")
	req.Header.Set("anthropic-version", "2023-06-01")
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want %d; body=%s", w.Code, http.StatusOK, w.Body.String())
	}
}

func TestAnthropicCountTokens_AcceptsNativeRequest(t *testing.T) {
	mock := startMockAnthropicNative(t)
	defer mock.Close()

	srv := createAnthropicAuthTestServer(t, mock.URL)

	reqBody := `{"model":"claude-haiku-4-5","messages":[{"role":"user","content":"hi"}]}`
	req := httptest.NewRequest("POST", "/v1/messages/count_tokens", bytes.NewBufferString(reqBody))
	req.Header.Set("x-api-key", "test-api-key")
	req.Header.Set("anthropic-version", "2023-06-01")
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want %d; body=%s", w.Code, http.StatusOK, w.Body.String())
	}
	if !strings.Contains(w.Body.String(), "input_tokens") {
		t.Fatalf("body=%s, want count_tokens response", w.Body.String())
	}
}

func TestCreateEmbedding_AcceptsXAPIKeyAuth(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	srv := createAuthRequiredTestServer(t, mock.URL)

	reqBody := `{"model":"gpt-4o","input":"hello"}`
	req := httptest.NewRequest("POST", "/v1/embeddings", bytes.NewBufferString(reqBody))
	req.Header.Set("x-api-key", "sk-test-key-001")
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want %d; body=%s", w.Code, http.StatusOK, w.Body.String())
	}
}

func TestChatCompletion_AcceptsXAPIKeyAuth(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	srv := createAuthRequiredTestServer(t, mock.URL)

	reqBody := `{"model":"gpt-4o","messages":[{"role":"user","content":"Hello"}]}`
	req := httptest.NewRequest("POST", "/v1/chat/completions", bytes.NewBufferString(reqBody))
	req.Header.Set("x-api-key", "sk-test-key-001")
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want %d; body=%s", w.Code, http.StatusOK, w.Body.String())
	}
}

func TestNotFoundEndpoint(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	srv := createTestServer(t, mock.URL)

	req := httptest.NewRequest("GET", "/v1/nonexistent", nil)
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != 404 {
		t.Errorf("status = %d, want 404", w.Code)
	}

	var errResp models.ErrorResponse
	json.Unmarshal(w.Body.Bytes(), &errResp)
	if errResp.Error.Type != models.ErrTypeNotFound {
		t.Errorf("error type = %q, want %q", errResp.Error.Type, models.ErrTypeNotFound)
	}
}

func TestMultimodalEndpoints_MissingModel(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	srv := createTestServer(t, mock.URL)

	// All JSON-body multimodal endpoints should return 400 for empty body (missing model).
	endpoints := []string{
		"/v1/embeddings",
		"/v1/images/generations",
		"/v1/audio/speech",
		"/v1/rerank",
	}

	for _, ep := range endpoints {
		t.Run(ep, func(t *testing.T) {
			req := httptest.NewRequest("POST", ep, bytes.NewBufferString("{}"))
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)

			if w.Code != 400 {
				t.Errorf("status = %d, want 400", w.Code)
			}
		})
	}
}

func TestUnknownModel(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	// Create config with explicit model map (no default provider).
	cfg := routingFixtureConfig()
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL:   mock.URL,
		APIFormat: "openai",
	}
	cfg.Providers["anthropic"] = config.ProviderConfig{
		BaseURL:   mock.URL,
		APIFormat: "openai", // Use openai format for testing.
	}
	cfg.ModelMap["gpt-4o"] = "openai"

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}

	engine := pipeline.NewEngine()
	srv := New(cfg, "", registry, engine, nil, nil, nil, nil, testModelDBPtr(), nil, nil)

	reqBody := `{"model":"unknown-model-xyz","messages":[{"role":"user","content":"hi"}]}`
	req := httptest.NewRequest("POST", "/v1/chat/completions", bytes.NewBufferString(reqBody))
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != 404 {
		t.Errorf("status = %d, want 404. Body: %s", w.Code, w.Body.String())
	}
}

func TestPanicRecovery(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	srv := createTestServer(t, mock.URL)

	// Use a specially crafted request that we know won't panic,
	// but we test the recovery middleware is in place by checking headers.
	req := httptest.NewRequest("GET", "/healthz", nil)
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	// Verify request ID middleware is active.
	if w.Header().Get("x-agentcc-request-id") == "" {
		t.Error("x-agentcc-request-id should be set (middleware active)")
	}
}

// ---------------------------------------------------------------------------
// Request Timeout Tests (Feature 2.9)
// ---------------------------------------------------------------------------

func TestResolveTimeout_HeaderOverride(t *testing.T) {
	h := &Handlers{defaultTimeout: 60 * time.Second}
	mt := map[string]time.Duration{"gpt-4o": 120 * time.Second}
	h.modelTimeouts.Store(&mt)

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "gpt-4o"

	r := httptest.NewRequest("GET", "/", nil)
	r.Header.Set("x-agentcc-timeout", "30s")

	got := h.resolveTimeout(rc, r)
	if got != 30*time.Second {
		t.Errorf("resolveTimeout = %v, want 30s (header should win over model)", got)
	}
}

func TestResolveTimeout_ModelTimeout(t *testing.T) {
	h := &Handlers{defaultTimeout: 60 * time.Second}
	mt := map[string]time.Duration{
		"o1":     300 * time.Second,
		"gpt-4o": 90 * time.Second,
	}
	h.modelTimeouts.Store(&mt)

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "o1"

	r := httptest.NewRequest("GET", "/", nil)

	got := h.resolveTimeout(rc, r)
	if got != 300*time.Second {
		t.Errorf("resolveTimeout = %v, want 300s (model timeout)", got)
	}
}

func TestResolveTimeout_DefaultFallback(t *testing.T) {
	h := &Handlers{defaultTimeout: 60 * time.Second}

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "gpt-4o"

	r := httptest.NewRequest("GET", "/", nil)

	got := h.resolveTimeout(rc, r)
	if got != 60*time.Second {
		t.Errorf("resolveTimeout = %v, want 60s (default)", got)
	}
}

func TestResolveTimeout_ModelNotInMap(t *testing.T) {
	h := &Handlers{defaultTimeout: 60 * time.Second}
	mt := map[string]time.Duration{"o1": 300 * time.Second}
	h.modelTimeouts.Store(&mt)

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "gpt-4o-mini"

	r := httptest.NewRequest("GET", "/", nil)

	got := h.resolveTimeout(rc, r)
	if got != 60*time.Second {
		t.Errorf("resolveTimeout = %v, want 60s (model not in map, falls to default)", got)
	}
}

func TestResolveTimeout_InvalidHeaderFallsThrough(t *testing.T) {
	h := &Handlers{defaultTimeout: 60 * time.Second}
	mt := map[string]time.Duration{"gpt-4o": 90 * time.Second}
	h.modelTimeouts.Store(&mt)

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "gpt-4o"

	r := httptest.NewRequest("GET", "/", nil)
	r.Header.Set("x-agentcc-timeout", "not-a-duration")

	got := h.resolveTimeout(rc, r)
	if got != 90*time.Second {
		t.Errorf("resolveTimeout = %v, want 90s (invalid header should fall through to model)", got)
	}
}

func TestResolveTimeout_ZeroHeaderFallsThrough(t *testing.T) {
	h := &Handlers{defaultTimeout: 60 * time.Second}

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "gpt-4o"

	r := httptest.NewRequest("GET", "/", nil)
	r.Header.Set("x-agentcc-timeout", "0s")

	got := h.resolveTimeout(rc, r)
	if got != 60*time.Second {
		t.Errorf("resolveTimeout = %v, want 60s (zero header should fall through to default)", got)
	}
}

func TestResolveTimeout_NegativeHeaderFallsThrough(t *testing.T) {
	h := &Handlers{defaultTimeout: 60 * time.Second}

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "gpt-4o"

	r := httptest.NewRequest("GET", "/", nil)
	r.Header.Set("x-agentcc-timeout", "-5s")

	got := h.resolveTimeout(rc, r)
	if got != 60*time.Second {
		t.Errorf("resolveTimeout = %v, want 60s (negative header should fall through)", got)
	}
}

func TestResolveTimeout_NilModelTimeouts(t *testing.T) {
	h := &Handlers{defaultTimeout: 45 * time.Second}
	// modelTimeouts not set (nil pointer)

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "gpt-4o"

	r := httptest.NewRequest("GET", "/", nil)

	got := h.resolveTimeout(rc, r)
	if got != 45*time.Second {
		t.Errorf("resolveTimeout = %v, want 45s (nil model timeouts)", got)
	}
}

func TestResolveTimeout_HeaderDurationFormats(t *testing.T) {
	h := &Handlers{defaultTimeout: 60 * time.Second}

	tests := []struct {
		header string
		want   time.Duration
	}{
		{"30s", 30 * time.Second},
		{"2m", 2 * time.Minute},
		{"500ms", 500 * time.Millisecond},
		{"1m30s", 90 * time.Second},
	}

	for _, tt := range tests {
		t.Run(tt.header, func(t *testing.T) {
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Model = "gpt-4o"

			r := httptest.NewRequest("GET", "/", nil)
			r.Header.Set("x-agentcc-timeout", tt.header)

			got := h.resolveTimeout(rc, r)
			if got != tt.want {
				t.Errorf("resolveTimeout(%q) = %v, want %v", tt.header, got, tt.want)
			}
		})
	}
}

func TestResolveTimeout_ZeroModelTimeoutFallsThrough(t *testing.T) {
	h := &Handlers{defaultTimeout: 60 * time.Second}
	mt := map[string]time.Duration{"gpt-4o": 0}
	h.modelTimeouts.Store(&mt)

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "gpt-4o"

	r := httptest.NewRequest("GET", "/", nil)

	got := h.resolveTimeout(rc, r)
	if got != 60*time.Second {
		t.Errorf("resolveTimeout = %v, want 60s (zero model timeout falls through)", got)
	}
}

func TestChatCompletion_TimeoutMetadataHeader(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	cfg := routingFixtureConfig()
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL:   mock.URL,
		APIFormat: "openai",
		Models:    []string{"gpt-4o"},
	}
	cfg.Routing.ModelTimeouts = map[string]time.Duration{
		"gpt-4o": 90 * time.Second,
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}

	engine := pipeline.NewEngine()
	srv := New(cfg, "", registry, engine, nil, nil, nil, nil, testModelDBPtr(), nil, nil)

	reqBody := `{"model":"gpt-4o","messages":[{"role":"user","content":"Hello"}]}`
	req := httptest.NewRequest("POST", "/v1/chat/completions", bytes.NewBufferString(reqBody))
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != 200 {
		t.Fatalf("status = %d, want 200. Body: %s", w.Code, w.Body.String())
	}

	// Verify x-agentcc-timeout-ms header is set to 90000 (90s = 90000ms).
	timeoutHeader := w.Header().Get("x-agentcc-timeout-ms")
	if timeoutHeader != "90000" {
		t.Errorf("x-agentcc-timeout-ms = %q, want %q", timeoutHeader, "90000")
	}
}

func TestProviderPrefixRouting(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	srv := createTestServer(t, mock.URL)

	// Use "openai/gpt-4o" format -- should route to openai provider.
	reqBody := `{"model":"openai/gpt-4o","messages":[{"role":"user","content":"Hello"}]}`
	req := httptest.NewRequest("POST", "/v1/chat/completions", bytes.NewBufferString(reqBody))
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code != 200 {
		body, _ := io.ReadAll(w.Result().Body)
		t.Fatalf("status = %d, want 200. Body: %s", w.Code, string(body))
	}
}

// A routing target's model_override is the model the provider receives. An
// alias has one target, and is often listed as a model too so that
// /v1/models shows it; neither may drop the override.
func TestChatCompletionSendsTargetModelOverrideUpstream(t *testing.T) {
	const alias, upstreamModel = "openrouter/deepseek/deepseek-v4.1-flash", "deepseek/deepseek-v4.1-flash"

	for _, tc := range []struct {
		name      string
		listAlias bool
		stream    bool
	}{
		{name: "alias listed as a model", listAlias: true},
		{name: "alias not listed", listAlias: false},
		{name: "alias listed, streamed", listAlias: true, stream: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var sent atomic.Value
			mock := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var req models.ChatCompletionRequest
				if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
					w.WriteHeader(http.StatusBadRequest)
					return
				}
				sent.Store(req.Model)
				if req.Stream {
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprintf(w, "data: {\"id\":\"c\",\"object\":\"chat.completion.chunk\",\"model\":%q,\"choices\":[{\"index\":0,\"delta\":{\"content\":\"ok\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n", req.Model)
					return
				}
				w.Header().Set("Content-Type", "application/json")
				fmt.Fprintf(w, `{"id":"c","object":"chat.completion","model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`, req.Model)
			}))
			defer mock.Close()

			cfg := routingFixtureConfig()
			providerModels := []string{upstreamModel}
			if tc.listAlias {
				providerModels = append(providerModels, alias)
			}
			cfg.Providers["openrouter"] = config.ProviderConfig{BaseURL: mock.URL, APIFormat: "openai", Models: providerModels}
			cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
				alias: {{Provider: "openrouter", ModelOverride: upstreamModel}},
			}
			cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 5}

			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatalf("creating registry: %v", err)
			}
			srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
			srv.ready.Store(true)

			reqBody := fmt.Sprintf(`{"model":%q,"stream":%t,"messages":[{"role":"user","content":"Hello"}]}`, alias, tc.stream)
			req := httptest.NewRequest("POST", "/v1/chat/completions", bytes.NewBufferString(reqBody))
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)

			if w.Code != http.StatusOK {
				t.Fatalf("status = %d, want 200. Body: %s", w.Code, w.Body.String())
			}
			if got, _ := sent.Load().(string); got != upstreamModel {
				t.Fatalf("upstream model = %q, want the target's model_override %q", got, upstreamModel)
			}
		})
	}
}

// A model_fallbacks chain is configured under the name the caller asks for.
// Applying a target's model_override rewrites the request model before the
// failover path reads it, so the chain was looked up by the upstream name and
// never found — the request failed instead of falling back.
func TestChatCompletionFallbackChainIsKeyedByTheRequestedAlias(t *testing.T) {
	const alias, upstreamModel, fallbackModel = "alias/primary-v1", "vendor/primary-v1", "vendor/fallback-v1"

	for _, tc := range []struct {
		name    string
		targets int
		stream  bool
	}{
		{name: "single target", targets: 1},
		{name: "single target, streamed", targets: 1, stream: true},
		{name: "multiple targets", targets: 2},
		{name: "multiple targets, streamed", targets: 2, stream: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			// The primary always refuses, so only the fallback can answer.
			primary := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.WriteHeader(http.StatusServiceUnavailable)
				w.Write([]byte(`{"error":{"message":"unavailable"}}`))
			}))
			defer primary.Close()

			var served atomic.Value
			fallback := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var req models.ChatCompletionRequest
				if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
					w.WriteHeader(http.StatusBadRequest)
					return
				}
				served.Store(req.Model)
				if req.Stream {
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprintf(w, "data: {\"id\":\"c\",\"object\":\"chat.completion.chunk\",\"model\":%q,\"choices\":[{\"index\":0,\"delta\":{\"content\":\"ok\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n", req.Model)
					return
				}
				w.Header().Set("Content-Type", "application/json")
				fmt.Fprintf(w, `{"id":"c","object":"chat.completion","model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`, req.Model)
			}))
			defer fallback.Close()

			cfg := routingFixtureConfig()
			cfg.Providers["primary"] = config.ProviderConfig{BaseURL: primary.URL, APIFormat: "openai", Models: []string{upstreamModel}}
			cfg.Providers["spare"] = config.ProviderConfig{BaseURL: fallback.URL, APIFormat: "openai", Models: []string{fallbackModel}}

			targets := []config.RoutingTargetConfig{{Provider: "primary", ModelOverride: upstreamModel}}
			if tc.targets == 2 {
				targets = append(targets, config.RoutingTargetConfig{Provider: "primary", ModelOverride: upstreamModel})
			}
			cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{alias: targets}
			cfg.Routing.ModelFallbacks = map[string][]string{alias: {fallbackModel}}
			cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 3}

			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatalf("creating registry: %v", err)
			}
			srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
			srv.ready.Store(true)

			reqBody := fmt.Sprintf(`{"model":%q,"stream":%t,"messages":[{"role":"user","content":"Hello"}]}`, alias, tc.stream)
			req := httptest.NewRequest("POST", "/v1/chat/completions", bytes.NewBufferString(reqBody))
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)

			if w.Code != http.StatusOK {
				t.Fatalf("status = %d, want 200 via the fallback chain. Body: %s", w.Code, w.Body.String())
			}
			if got, _ := served.Load().(string); got != fallbackModel {
				t.Errorf("the fallback provider received %q, want %q", got, fallbackModel)
			}
		})
	}
}

// A single-target alias whose only provider is unhealthy has nowhere to go.
// Routing a single target is what this change enables, so the unhealthy case
// needs pinning: it must refuse rather than send the alias upstream as if it
// were a model the provider knows.
func TestChatCompletionSingleTargetAliasWithNoHealthyProviderRefuses(t *testing.T) {
	const alias, upstreamModel = "alias/only-v1", "vendor/only-v1"

	var completions atomic.Int32
	var sentModel atomic.Value
	mock := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// Only a completion counts; the stack may probe other paths.
		if strings.Contains(r.URL.Path, "/chat/completions") {
			completions.Add(1)
			var req models.ChatCompletionRequest
			json.NewDecoder(r.Body).Decode(&req)
			sentModel.Store(req.Model)
		}
		w.WriteHeader(http.StatusServiceUnavailable)
	}))
	defer mock.Close()

	cfg := routingFixtureConfig()
	cfg.Providers["only"] = config.ProviderConfig{BaseURL: mock.URL, APIFormat: "openai", Models: []string{upstreamModel}}
	cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
		alias: {{Provider: "only", ModelOverride: upstreamModel}},
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	// The only target is down.
	if router := registry.Router(); router != nil {
		router.SetHealthy("only", false)
	}

	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)

	reqBody := fmt.Sprintf(`{"model":%q,"messages":[{"role":"user","content":"Hello"}]}`, alias)
	req := httptest.NewRequest("POST", "/v1/chat/completions", bytes.NewBufferString(reqBody))
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	if w.Code == http.StatusOK {
		t.Fatalf("status = 200 with no healthy provider. Body: %s", w.Body.String())
	}
	if w.Code != http.StatusServiceUnavailable {
		t.Logf("status = %d (not 503, but a refusal): %s", w.Code, w.Body.String())
	}
	if n := completions.Load(); n != 0 {
		got, _ := sentModel.Load().(string)
		t.Errorf("the upstream was called %d times with no healthy target, sending model %q", n, got)
	}
}
