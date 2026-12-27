package providers

// Ainestra Cloud (https://docs.ainestracloud.com/en/getting-started/overview/)
// is an opt-in name on the existing OpenAI-compatible provider:
// https://api.ainestracloud.com with the /v1 prefix, bearer-authenticated
// model listing, and chat completions (including <route_slug>/<model> aliases).

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"gopkg.in/yaml.v3"
)

func TestAinestraExampleConfiguration(t *testing.T) {
	content, err := os.ReadFile("../../config.example.yaml")
	if err != nil {
		t.Fatal(err)
	}
	_, after, ok := strings.Cut(string(content), "  # ainestra:\n")
	if !ok {
		t.Fatal("Ainestra example configuration is missing")
	}
	block, _, _ := strings.Cut(after, "\n\n")
	lines := strings.Split(block, "\n")
	for i := range lines {
		lines[i] = strings.TrimPrefix(lines[i], "  # ")
	}
	example := "ainestra:\n" + strings.Join(lines, "\n")
	var providers map[string]config.ProviderConfig
	if err := yaml.Unmarshal([]byte(example), &providers); err != nil {
		t.Fatalf("uncommented Ainestra example is invalid YAML: %v", err)
	}
	loaded := config.DefaultConfig()
	loaded.Providers = providers
	if err := loaded.Validate(); err != nil {
		t.Fatalf("Ainestra example fails config validation: %v", err)
	}
	cfg := providers["ainestra"]
	if cfg.Type != "ainestra" || cfg.AutoDiscover == nil || !*cfg.AutoDiscover || len(cfg.Models) != 0 {
		t.Fatal("Ainestra example must enable discovery without an active model allow-list")
	}
}

func TestAinestraRegistryDiscoveryAndInference(t *testing.T) {
	var discovered atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer synthetic-ainestra-key" {
			http.Error(w, "authentication required", http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		switch r.Method + " " + r.URL.Path {
		case "GET /v1/models":
			discovered.Add(1)
			io.WriteString(w, `{"data":[{"id":"deepseek-v4-pro"},{"id":"glm/glm-5.2"}]}`)
		case "POST /v1/chat/completions":
			var request models.ChatCompletionRequest
			if err := json.NewDecoder(r.Body).Decode(&request); err != nil {
				t.Error(err)
				w.WriteHeader(http.StatusBadRequest)
				return
			}
			if request.Model != "deepseek-v4-pro" && request.Model != "glm/glm-5.2" {
				t.Errorf("unexpected chat model = %q", request.Model)
			}
			io.WriteString(w, `{"id":"synthetic-chat-id","model":"`+request.Model+`","choices":[{"index":0,"message":{"role":"assistant","content":"synthetic answer"},"finish_reason":"stop"}]}`)
		default:
			http.NotFound(w, r)
		}
	}))
	defer server.Close()

	hosted := false
	registry, err := NewRegistry(&config.Config{Providers: map[string]config.ProviderConfig{
		"ainestra": {Type: "ainestra", BaseURL: server.URL, APIKey: "synthetic-ainestra-key", Local: &hosted},
	}})
	if err != nil {
		t.Fatal(err)
	}
	defer registry.Close()
	if discovered.Load() != 1 {
		t.Fatalf("authenticated discovery calls = %d, want 1", discovered.Load())
	}
	for _, modelID := range []string{"deepseek-v4-pro", "glm/glm-5.2"} {
		provider, err := registry.Resolve(modelID)
		if err != nil {
			t.Fatalf("Resolve(%q): %v", modelID, err)
		}
		chat, err := provider.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
			Model:    modelID,
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"synthetic input"`)}},
		})
		if err != nil {
			t.Fatalf("ChatCompletion(%q): %v", modelID, err)
		}
		if len(chat.Choices) != 1 || string(chat.Choices[0].Message.Content) != `"synthetic answer"` {
			t.Fatalf("chat response for %q = %+v", modelID, chat)
		}
	}
}

func TestAinestraAuthenticatedDiscoveryPathPrefixes(t *testing.T) {
	for _, prefix := range []string{"/v1", "", "/custom/v2"} {
		t.Run("prefix="+prefix, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodGet || r.URL.Path != prefix+"/models" {
					http.NotFound(w, r)
					return
				}
				if r.Header.Get("Authorization") != "Bearer synthetic-key" {
					http.Error(w, "authentication required", http.StatusUnauthorized)
					return
				}
				io.WriteString(w, `{"data":[{"id":"deepseek-v4-pro"}]}`)
			}))
			defer server.Close()
			for _, base := range []string{server.URL, server.URL + prefix + "/"} {
				cfg := config.ProviderConfig{Type: "ainestra", BaseURL: base, APIKey: "synthetic-key", APIPathPrefix: &prefix}
				applyProviderPreset(&cfg)
				got := autoDiscoverModels("ainestra", &cfg)
				if !reflect.DeepEqual(got, []string{"deepseek-v4-pro"}) {
					t.Errorf("models = %v, want [deepseek-v4-pro]", got)
				}
			}
		})
	}
}
