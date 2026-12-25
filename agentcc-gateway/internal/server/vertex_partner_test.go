package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// A Claude on Vertex AI does not speak Google's GenAI form. Each client's request
// for one is translated, and none goes to the address of the Gemini models.
func TestVertexClaudeForEveryClient(t *testing.T) {
	var mu sync.Mutex
	var paths, bodies []string
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.Method != http.MethodPost { // Startup connectivity probe.
			_, _ = w.Write([]byte(`{}`))
			return
		}
		body, _ := io.ReadAll(r.Body)
		mu.Lock()
		paths, bodies = append(paths, r.URL.Path), append(bodies, string(body))
		mu.Unlock()
		_, _ = w.Write([]byte(`{"id":"msg_vrtx_1","type":"message","role":"assistant","model":"claude-sonnet-5-6","content":[{"type":"text","text":"Sunny in Oslo"}],"stop_reason":"end_turn","usage":{"input_tokens":3,"output_tokens":4}}`))
	}))
	defer upstream.Close()

	const caller = "sk-agentcc-vertex-caller-fixture"
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "vertex-caller", Key: caller, Owner: "test-org", KeyType: "internal"}}
	cfg.Providers["vertex_ai"] = config.ProviderConfig{
		// A host of Vertex AI is known by its name anywhere in base_url.
		BaseURL: upstream.URL + "/aiplatform.googleapis.com", APIKey: "ya29.fixture", APIFormat: "gemini",
		Headers: map[string]string{"x-gcp-project": "p-1", "x-gcp-location": "global"},
		Models:  []string{"claude-sonnet-5-6"},
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)

	const answer = "Sunny in Oslo"
	for _, tc := range []struct{ name, path, body, says string }{
		{"chat completions", "/v1/chat/completions", `{"model":"claude-sonnet-5-6","messages":[{"role":"user","content":"Weather in Oslo?"}]}`, answer},
		{"messages", "/v1/messages", `{"model":"claude-sonnet-5-6","max_tokens":50,"messages":[{"role":"user","content":"Weather in Oslo?"}]}`, answer},
		{"genai", "/v1beta/models/claude-sonnet-5-6:generateContent", `{"contents":[{"role":"user","parts":[{"text":"Weather in Oslo?"}]}]}`, answer},
	} {
		t.Run(tc.name, func(t *testing.T) {
			mu.Lock()
			paths, bodies = nil, nil
			mu.Unlock()
			req := httptest.NewRequest(http.MethodPost, tc.path, strings.NewReader(tc.body))
			req.Header.Set("Authorization", "Bearer "+caller)
			req.Header.Set("Content-Type", "application/json")
			rec := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(rec, req)
			if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), tc.says) {
				t.Fatalf("answer %d: %.400s", rec.Code, rec.Body.String())
			}
			mu.Lock()
			defer mu.Unlock()
			if len(paths) != 1 || !strings.HasSuffix(paths[0], "/v1/projects/p-1/locations/global/publishers/anthropic/models/claude-sonnet-5-6:rawPredict") {
				t.Fatalf("asked at %v", paths)
			}
			if !strings.Contains(bodies[0], `"anthropic_version":"vertex-2023-10-16"`) || !strings.Contains(bodies[0], "Weather in Oslo?") || strings.Contains(bodies[0], `"model"`) {
				t.Errorf("body %s", bodies[0])
			}
		})
	}
}
