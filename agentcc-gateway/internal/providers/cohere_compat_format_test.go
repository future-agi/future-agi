package providers

import (
	"context"
	"encoding/json"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestEffectiveAPIFormat_CohereCompatibilityURLs(t *testing.T) {
	cases := []struct {
		name       string
		providerID string
		apiFormat  string
		baseURL    string
		want       string
	}{
		{"blank format on cohere com compat", "cohere", "", "https://api.cohere.com/compatibility/v1", "openai"},
		{"blank format on cohere com compat trailing slash", "cohere", "", "https://api.cohere.com/compatibility/v1/", "openai"},
		{"blank format on cohere ai compat", "cohere", "", "https://api.cohere.ai/compatibility/v1", "openai"},
		{"blank format on proxy compat path", "cohere", "", "https://proxy.example.com/cohere/compatibility/v1", "openai"},
		{"mismatched cohere format on com compat", "cohere", "cohere", "https://api.cohere.com/compatibility/v1", "openai"},
		{"mismatched cohere format on ai compat", "cohere", "cohere", "https://api.cohere.ai/compatibility/v1/", "openai"},
		{"blank format on native cohere root", "cohere", "", "https://api.cohere.com", "cohere"},
		{"blank format on native cohere v2", "cohere", "", "https://api.cohere.com/v2", "cohere"},
		{"explicit cohere format on native cohere", "cohere", "cohere", "https://api.cohere.com", "cohere"},
		{"non-compat version suffix stays cohere", "cohere", "", "https://api.cohere.com/compatibility/v10", "cohere"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := EffectiveAPIFormat(tc.providerID, tc.apiFormat, tc.baseURL); got != tc.want {
				t.Fatalf("EffectiveAPIFormat(%q, %q, %q) = %q, want %q",
					tc.providerID, tc.apiFormat, tc.baseURL, got, tc.want)
			}
		})
	}
}

func TestOrgProviderCache_CohereCompatRoutesToOpenAIChatCompletions(t *testing.T) {
	var (
		mu       sync.Mutex
		lastPath string
	)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			w.WriteHeader(http.StatusOK)
			return
		}
		mu.Lock()
		lastPath = r.URL.Path
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(models.ChatCompletionResponse{
			ID:      "chatcmpl-cohere-compat",
			Object:  "chat.completion",
			Model:   "command-a-03-2025",
			Choices: []models.Choice{{Index: 0, Message: models.Message{Role: "assistant", Content: json.RawMessage(`"ok"`)}, FinishReason: "stop"}},
		})
	}))
	t.Cleanup(srv.Close)

	_, port, _ := net.SplitHostPort(strings.TrimPrefix(srv.URL, "http://"))
	stubLookupIP(t, map[string][]string{"cohere.example": {"203.0.113.9"}})
	allowLoopbackDial(t)

	for _, apiFormat := range []string{"", "cohere"} {
		t.Run("api_format="+apiFormat, func(t *testing.T) {
			mu.Lock()
			lastPath = ""
			mu.Unlock()
			cache := NewOrgProviderCache(nil, true)
			baseURL := "http://localhost:" + port + "/compatibility/v1"
			tenantCfg := &tenant.ProviderConfig{
				APIKey:    "cohere-key",
				BaseURL:   baseURL,
				APIFormat: apiFormat,
				Enabled:   true,
			}
			if got, ok := cache.APIFormat("cohere", &tenant.ProviderConfig{
				BaseURL:   "https://cohere.example/compatibility/v1",
				APIFormat: apiFormat,
				Enabled:   true,
			}); !ok || got != "openai" {
				t.Fatalf("APIFormat = (%q, %v), want (openai, true)", got, ok)
			}

			// Use a stubbed public host + localhost dial override to execute the real adapter.
			origDial := orgDialContext
			orgDialContext = func(bool) func(context.Context, string, string) (net.Conn, error) {
				return func(ctx context.Context, network, _ string) (net.Conn, error) {
					return (&net.Dialer{}).DialContext(ctx, network, "127.0.0.1:"+port)
				}
			}
			t.Cleanup(func() { orgDialContext = origDial })

			tenantCfg.BaseURL = "http://cohere.example:" + port + "/compatibility/v1"
			p, err := cache.GetOrCreateWithTenantConfig("org-cohere", "cohere", "cohere-key", tenantCfg)
			if err != nil {
				t.Fatalf("GetOrCreateWithTenantConfig: %v", err)
			}
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			if _, err := p.ChatCompletion(ctx, &models.ChatCompletionRequest{
				Model:    "command-a-03-2025",
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
			}); err != nil {
				t.Fatalf("ChatCompletion: %v", err)
			}
			mu.Lock()
			got := lastPath
			mu.Unlock()
			if got != "/compatibility/v1/chat/completions" {
				t.Fatalf("upstream path = %q, want /compatibility/v1/chat/completions", got)
			}
		})
	}
}

func TestNewRegistry_NormalizesCohereFormatOnCompatibilityURL(t *testing.T) {
	var (
		mu       sync.Mutex
		lastPath string
	)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// Ignore background GET /compatibility/v1/models connectivity probes from NewRegistry.
		if r.Method != http.MethodPost {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"data":[]}`))
			return
		}
		mu.Lock()
		lastPath = r.URL.Path
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(models.ChatCompletionResponse{
			ID:      "chatcmpl-cohere-reg",
			Object:  "chat.completion",
			Model:   "command-a-03-2025",
			Choices: []models.Choice{{Index: 0, Message: models.Message{Role: "assistant", Content: json.RawMessage(`"ok"`)}, FinishReason: "stop"}},
		})
	}))
	t.Cleanup(srv.Close)

	cfg := config.DefaultConfig()
	cfg.Providers["cohere"] = config.ProviderConfig{
		BaseURL:   srv.URL + "/compatibility/v1",
		APIKey:    "cohere-key",
		APIFormat: "cohere",
		Models:    []string{"command-a-03-2025"},
	}
	reg, err := NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	t.Cleanup(func() { _ = reg.Close() })

	p, ok := reg.GetProvider("cohere")
	if !ok {
		t.Fatal("cohere provider not registered")
	}
	if _, err := p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model:    "command-a-03-2025",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
	}); err != nil {
		t.Fatalf("ChatCompletion: %v", err)
	}
	mu.Lock()
	got := lastPath
	mu.Unlock()
	if got != "/compatibility/v1/chat/completions" {
		t.Fatalf("upstream path = %q, want /compatibility/v1/chat/completions", got)
	}
}
